"""Lazy Playwright-backed `WebUseSession` with persistent/CDP modes and fail-closed guards (Layer 1)."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.computer_use.window import MAX_FAILURE_SCREENSHOTS, prune_failure_screenshots
from core.web_use.locators import resolve_playwright_locator
from core.web_use.models import (
    WebActionResult,
    WebDependencyError,
    WebLocatorSpec,
    WebSecurityError,
    WebSessionConfig,
    WebUseError,
)
from core.web_use.security import (
    check_draft_only_guard,
    host_matches_allowlist,
    resolve_browser_profile_dir,
    sanitize_url_for_log,
    validate_loopback_cdp_url,
    validate_upload_files,
    validate_url,
)

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright  # type: ignore[import-not-found]

logger = logging.getLogger(__name__)

_MIN_TIMEOUT_MS = 100
_MAX_TIMEOUT_MS = 120_000
_PROFILE_LOCKS: dict[str, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()

# Single JS evaluation climbing to the enclosing interactive control to prevent nested-span bypasses.
_INSPECT_CLICK_TARGET_JS = """(el) => {
  const interactive = el.closest('button, a, input, [role="button"], [role="link"], [role="menuitem"]') || el;
  const parts = [];
  const push = (v) => { if (typeof v === 'string' && v.trim()) parts.push(v.trim()); };
  push(interactive.innerText);
  push(interactive.textContent);
  push(el.innerText);
  push(interactive.value);
  push(interactive.getAttribute('aria-label'));
  push(el.getAttribute('aria-label'));
  const labelledBy = interactive.getAttribute('aria-labelledby');
  if (labelledBy) {
    for (const id of labelledBy.split(/\\s+/)) {
      const ref = document.getElementById(id);
      if (ref) push(ref.textContent);
    }
  }
  push(interactive.getAttribute('title'));
  push(el.getAttribute('title'));
  push(interactive.getAttribute('alt'));
  push(interactive.getAttribute('name'));
  push(interactive.getAttribute('formaction'));
  push(interactive.getAttribute('data-testid'));
  return {
    tag: (interactive.tagName || '').toLowerCase(),
    inputType: (interactive.getAttribute('type') || '').toLowerCase(),
    hasFormAction: interactive.hasAttribute('formaction'),
    inForm: Boolean(interactive.closest && interactive.closest('form')),
    parts,
  };
}"""

_READ_ELEMENT_VALUE_JS = """(el) => {
  const tag = (el.tagName || '').toLowerCase();
  return { isControl: tag === 'input' || tag === 'textarea' || tag === 'select' };
}"""


def _load_sync_playwright() -> Any:
    """Lazily imports `playwright.sync_api.sync_playwright`; raises `WebDependencyError` if absent."""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

        return sync_playwright
    except ImportError as e:
        raise WebDependencyError(
            'Optional Playwright dependency is not installed. Install it with: pip install -e ".[web]"'
        ) from e


def _acquire_profile_lock(profile_key: str) -> threading.Lock:
    with _PROFILE_LOCKS_GUARD:
        lock = _PROFILE_LOCKS.get(profile_key)
        if lock is None:
            lock = threading.Lock()
            _PROFILE_LOCKS[profile_key] = lock
    if not lock.acquire(blocking=False):
        raise WebUseError(f"Browser profile {profile_key!r} is already in use by another running task.")
    return lock


def _clamp_timeout_ms(timeout_ms: int | None, default_ms: int) -> int:
    raw = default_ms if timeout_ms is None else int(timeout_ms)
    return max(_MIN_TIMEOUT_MS, min(_MAX_TIMEOUT_MS, raw))


def _is_missing_channel_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    markers = ("channel", "executable doesn't exist", "not found", "cannot find", "no such file")
    return any(m in msg for m in markers)


def _page_matches_cdp_target(page: Any, config: WebSessionConfig) -> bool:
    url = str(getattr(page, "url", "") or "").strip()
    if not url or url == "about:blank":
        return False
    if config.url_contains and config.url_contains.lower() not in url.lower():
        return False
    if not config.allowed_hosts:
        return False
    try:
        validate_url(url, config.allowed_hosts)
        return True
    except WebSecurityError:
        return False


def save_web_failure_screenshot(page: Any, step_id: str, desc: str = "") -> str | None:
    """Captures a bounded diagnostic failure screenshot for a Playwright page."""
    if page is None or not hasattr(page, "screenshot"):
        return None
    try:
        base_dir = str(Path(__file__).resolve().parents[2])
        fail_dir = os.path.join(base_dir, "scratch", "web_failures")
        os.makedirs(fail_dir, exist_ok=True)
        sanitized_step = re.sub(r"[^\w\-_\.]", "_", step_id)
        target_path = os.path.join(fail_dir, f"failure_{int(time.time())}_{sanitized_step}.png")
        page.screenshot(path=target_path, full_page=False)
        logger.info("[WebUse] Saved failure screenshot to: %s", target_path)
        prune_failure_screenshots(fail_dir, max_count=MAX_FAILURE_SCREENSHOTS)
        return target_path
    except Exception as e:
        logger.debug("[WebUse] Could not save failure screenshot: %s", e)
        return None


class WebUseSession:
    """Stateful Playwright session supporting user-isolated persistent profiles and loopback CDP."""

    def __init__(self, *, profile_base_dir: str | Path | None = None) -> None:
        self._profile_base_dir = profile_base_dir
        self._playwright: Playwright | Any = None
        self._browser: Browser | Any = None
        self._context: BrowserContext | Any = None
        self._page: Page | Any = None
        self._config: WebSessionConfig | None = None
        self._is_cdp: bool = False
        self._owner_thread_id: int | None = None
        self._profile_lock: threading.Lock | None = None
        self._profile_lock_key: str | None = None

    @property
    def config(self) -> WebSessionConfig | None:
        return self._config

    @property
    def page(self) -> Any:
        return self._page

    @property
    def is_connected(self) -> bool:
        return self._page is not None and self._config is not None

    def _check_thread(self) -> None:
        if self._owner_thread_id is not None and threading.get_ident() != self._owner_thread_id:
            raise WebUseError("WebUseSession must only be accessed from the thread that opened it.")

    def _require_page(self) -> tuple[Any, WebSessionConfig]:
        self._check_thread()
        if self._page is None or self._config is None:
            raise WebUseError("No active browser session. Run WEB_CONNECT before browser actions.")
        return self._page, self._config

    def _attach_dialog_guard(self, page: Any) -> None:
        if page is None or not hasattr(page, "on"):
            return

        def _on_dialog(dialog: Any) -> None:
            dialog_type = str(getattr(dialog, "type", "unknown"))
            logger.warning("[WebUse] Auto-dismissing unexpected browser dialog (type=%s).", dialog_type)
            try:
                dialog.dismiss()
            except Exception as e:
                logger.debug("[WebUse] Dialog dismiss error: %s", e)

        try:
            page.on("dialog", _on_dialog)
        except Exception as e:
            logger.debug("[WebUse] Could not register dialog guard: %s", e)

    def _same_transport(self, config: WebSessionConfig) -> bool:
        cur = self._config
        if cur is None or self._page is None:
            return False
        return (
            cur.mode == config.mode
            and cur.channel == config.channel
            and cur.cdp_url == config.cdp_url
            and cur.profile_name == config.profile_name
            and cur.headless == config.headless
        )

    def _start_playwright(self) -> Any:
        sync_playwright_fn = _load_sync_playwright()
        try:
            return sync_playwright_fn().start()
        except Exception as e:
            if "asyncio loop" in str(e).lower():
                raise WebUseError("Playwright Sync API cannot run inside an active asyncio event loop.") from e
            raise

    def _launch_persistent(self, pw: Any, config: WebSessionConfig) -> tuple[Any, Any]:
        profile_dir = resolve_browser_profile_dir(config.profile_name, base_dir=self._profile_base_dir)
        profile_key = str(profile_dir)
        lock = _acquire_profile_lock(profile_key)
        self._profile_lock = lock
        self._profile_lock_key = profile_key
        profile_dir.mkdir(parents=True, exist_ok=True)

        if config.channel:
            channels: tuple[str | None, ...] = (config.channel,)
        elif sys.platform == "win32":
            channels = ("msedge", "chrome")
        else:
            channels = (None,)

        last_err: Exception | None = None
        for idx, chan in enumerate(channels):
            kwargs: dict[str, Any] = {
                "user_data_dir": str(profile_dir),
                "headless": config.headless,
                "accept_downloads": False,
            }
            if chan is not None:
                kwargs["channel"] = chan
            try:
                ctx = pw.chromium.launch_persistent_context(**kwargs)
                logger.info("[WebUse] Launched persistent browser context (channel=%s).", chan or "default")
                return None, ctx
            except Exception as e:
                last_err = e
                has_fallback = idx + 1 < len(channels)
                if has_fallback and _is_missing_channel_error(e):
                    logger.warning("[WebUse] Browser channel %r unavailable; trying fallback.", chan)
                    continue
                raise
        raise WebUseError(f"Could not launch persistent browser context: {last_err}")

    def _connect_cdp(self, pw: Any, config: WebSessionConfig) -> tuple[Any, Any, Any]:
        safe_cdp = validate_loopback_cdp_url(config.cdp_url)
        logger.warning(
            "[WebUse] Connecting via unauthenticated loopback CDP (%s). "
            "Prefer mode='persistent' on multi-user Terminal Server / Citrix hosts.",
            sanitize_url_for_log(safe_cdp),
        )
        browser = pw.chromium.connect_over_cdp(safe_cdp)
        # Register immediately so any subsequent error in connect() disconnects cleanly.
        self._browser = browser
        self._is_cdp = True
        contexts = list(getattr(browser, "contexts", None) or [])
        for ctx in contexts:
            for existing_page in list(getattr(ctx, "pages", None) or []):
                if _page_matches_cdp_target(existing_page, config):
                    self._context = ctx
                    return browser, ctx, existing_page

        if not config.create_tab_if_missing:
            raise WebSecurityError(
                "No existing CDP tab matches allowed_hosts/url_contains. "
                "Open the target portal first or set create_tab_if_missing=true."
            )
        target_ctx = contexts[0] if contexts else browser.new_context(accept_downloads=False)
        self._context = target_ctx
        return browser, target_ctx, target_ctx.new_page()

    def connect(self, config: WebSessionConfig) -> WebActionResult:
        """Opens (or idempotently reuses) a Playwright browser session."""
        if self._owner_thread_id is not None:
            self._check_thread()
        if self.is_connected and self._same_transport(config):
            self._config = config
            return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(self._page, "url", ""))))

        if self._playwright is not None or self._profile_lock is not None:
            self.close()

        mode = config.mode.strip().lower()
        if mode not in ("persistent", "cdp"):
            raise WebSecurityError(f"Unsupported WEB_CONNECT mode {config.mode!r} (expected 'persistent' or 'cdp').")
        if mode == "cdp":
            validate_loopback_cdp_url(config.cdp_url)

        pw = self._start_playwright()
        self._owner_thread_id = threading.get_ident()
        self._playwright = pw
        try:
            if mode == "cdp":
                browser, ctx, page = self._connect_cdp(pw, config)
            else:
                browser, ctx = self._launch_persistent(pw, config)
                # Register immediately so a failure in ctx.new_page() still closes ctx in self.close().
                self._browser = browser
                self._context = ctx
                self._is_cdp = False
                pages = list(getattr(ctx, "pages", None) or [])
                page = pages[0] if pages else ctx.new_page()

            self._browser = browser
            self._context = ctx
            self._page = page
            self._config = config

            if hasattr(ctx, "on"):
                ctx.on("page", self._attach_dialog_guard)
            for existing_page in list(getattr(ctx, "pages", None) or []):
                self._attach_dialog_guard(existing_page)
            if page not in list(getattr(ctx, "pages", None) or []):
                self._attach_dialog_guard(page)

            return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(page, "url", ""))))
        except Exception:
            self.close()
            raise

    def _ensure_current_url_allowed(self, page: Any, config: WebSessionConfig) -> None:
        current_url = str(getattr(page, "url", "") or "").strip()
        if not current_url or current_url == "about:blank":
            return
        validate_url(current_url, config.allowed_hosts)

    def navigate(self, url: str, *, timeout_ms: int | None = None) -> WebActionResult:
        page, config = self._require_page()
        safe_url = validate_url(url, config.allowed_hosts)
        timeout = _clamp_timeout_ms(timeout_ms, config.timeout_ms)
        logger.info("[WebUse] Navigating to %s", sanitize_url_for_log(safe_url))
        page.goto(safe_url, timeout=timeout)
        self._ensure_current_url_allowed(page, config)
        return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(page, "url", ""))))

    def fill(
        self,
        spec: WebLocatorSpec,
        text: str,
        *,
        clear: bool = True,
        is_secret: bool = False,
        press_enter: bool = False,
        timeout_ms: int | None = None,
    ) -> WebActionResult:
        page, config = self._require_page()
        self._ensure_current_url_allowed(page, config)
        if press_enter and config.draft_only:
            raise WebSecurityError(
                "Blocked press_enter=True in WEB_FILL while draft_only=True (prevents implicit form submission)."
            )
        timeout = _clamp_timeout_ms(timeout_ms, config.timeout_ms)
        locator = resolve_playwright_locator(page, spec)
        if clear:
            locator.fill(text, timeout=timeout)
        else:
            locator.click(timeout=timeout)
            locator.type(text, timeout=timeout)
        if press_enter:
            locator.press("Enter", timeout=timeout)

        if is_secret:
            logger.info("[WebUse] WEB_FILL completed (secret value masked, %d chars).", len(text))
        else:
            logger.info("[WebUse] WEB_FILL completed (%d chars).", len(text))
        return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(page, "url", ""))))

    def select(
        self,
        spec: WebLocatorSpec,
        *,
        value: str | None = None,
        label: str | None = None,
        timeout_ms: int | None = None,
    ) -> WebActionResult:
        page, config = self._require_page()
        self._ensure_current_url_allowed(page, config)
        timeout = _clamp_timeout_ms(timeout_ms, config.timeout_ms)
        locator = resolve_playwright_locator(page, spec)
        if label is not None:
            locator.select_option(label=label, timeout=timeout)
        else:
            locator.select_option(value=value or "", timeout=timeout)
        return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(page, "url", ""))))

    def _enforce_click_draft_guard(self, locator: Any, spec: WebLocatorSpec, config: WebSessionConfig) -> None:
        spec_parts = [p for p in (spec.name, spec.value if spec.strategy in ("text", "label", "role") else None) if p]
        blocked, matched = check_draft_only_guard(spec_parts, config.forbidden_submit_terms)
        if blocked:
            raise WebSecurityError(f"draft_only guard blocked WEB_CLICK (locator matched forbidden term {matched!r}).")

        info = locator.evaluate(_INSPECT_CLICK_TARGET_JS)
        if not isinstance(info, dict):
            raise WebSecurityError("draft_only guard blocked WEB_CLICK (DOM inspection returned unexpected payload).")
        parts = [str(p) for p in (info.get("parts") or []) if isinstance(p, str)]
        blocked, matched = check_draft_only_guard(parts, config.forbidden_submit_terms)
        if blocked:
            raise WebSecurityError(f"draft_only guard blocked WEB_CLICK (element matched forbidden term {matched!r}).")

        input_type = str(info.get("inputType") or "")
        is_default_form_button = info.get("tag") == "button" and not input_type and bool(info.get("inForm"))
        is_submit_control = input_type in ("submit", "image") or bool(info.get("hasFormAction")) or is_default_form_button
        has_safe_label = any(p.strip() for p in parts)
        if is_submit_control and not has_safe_label:
            raise WebSecurityError("draft_only guard blocked unlabeled submit/formaction control.")

    def click(
        self,
        spec: WebLocatorSpec,
        *,
        timeout_ms: int | None = None,
        check_post_nav_host: bool = True,
    ) -> WebActionResult:
        page, config = self._require_page()
        self._ensure_current_url_allowed(page, config)
        if config.draft_only:
            locator = resolve_playwright_locator(page, spec)
            self._enforce_click_draft_guard(locator, spec, config)
        else:
            locator = resolve_playwright_locator(page, spec)

        timeout = _clamp_timeout_ms(timeout_ms, config.timeout_ms)
        locator.click(timeout=timeout)
        if check_post_nav_host:
            self._ensure_current_url_allowed(page, config)
        return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(page, "url", ""))))

    def upload_files(
        self,
        spec: WebLocatorSpec,
        paths: Sequence[str | Path],
        *,
        allowed_roots: Sequence[str | Path] | None = None,
        via_file_chooser: bool = False,
        timeout_ms: int | None = None,
    ) -> WebActionResult:
        page, config = self._require_page()
        self._ensure_current_url_allowed(page, config)
        valid_paths = validate_upload_files(paths, allowed_roots=allowed_roots)
        timeout = _clamp_timeout_ms(timeout_ms, config.timeout_ms)
        locator = resolve_playwright_locator(page, spec)
        if via_file_chooser:
            with page.expect_file_chooser(timeout=timeout) as fc_info:
                locator.click(timeout=timeout)
            fc_info.value.set_files(valid_paths)
        else:
            locator.set_input_files(valid_paths, timeout=timeout)
        logger.info("[WebUse] WEB_UPLOAD_FILE attached %d file(s).", len(valid_paths))
        return WebActionResult(success=True, value=str(len(valid_paths)), url=sanitize_url_for_log(str(getattr(page, "url", ""))))

    def wait_for(
        self,
        *,
        spec: WebLocatorSpec | None = None,
        state: str = "visible",
        url_contains: str = "",
        load_state: str = "",
        timeout_ms: int | None = None,
        is_cancelled_fn: Callable[[], bool] | None = None,
    ) -> WebActionResult:
        page, config = self._require_page()
        timeout = _clamp_timeout_ms(timeout_ms, config.timeout_ms)

        if spec is not None:
            locator = resolve_playwright_locator(page, spec)
            locator.wait_for(state=state or "visible", timeout=timeout)
            self._ensure_current_url_allowed(page, config)
            return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(page, "url", ""))))

        if url_contains:
            deadline = time.monotonic() + (timeout / 1000.0)
            needle = url_contains.lower()
            while time.monotonic() <= deadline:
                if is_cancelled_fn and is_cancelled_fn():
                    return WebActionResult(success=False, error="Cancelled by queue")
                cur_url = str(getattr(page, "url", "") or "")
                if needle in cur_url.lower():
                    self._ensure_current_url_allowed(page, config)
                    return WebActionResult(success=True, url=sanitize_url_for_log(cur_url))
                time.sleep(0.15)
            return WebActionResult(success=False, error=f"Timed out waiting for URL containing {url_contains!r}.")

        if load_state:
            page.wait_for_load_state(load_state, timeout=timeout)
            self._ensure_current_url_allowed(page, config)
            return WebActionResult(success=True, url=sanitize_url_for_log(str(getattr(page, "url", ""))))

        raise WebUseError("WEB_WAIT_FOR requires at least one of 'locator', 'url_contains', or 'load_state'.")

    def extract_text(
        self,
        spec: WebLocatorSpec,
        *,
        attribute: str | None = None,
        timeout_ms: int | None = None,
    ) -> WebActionResult:
        page, config = self._require_page()
        self._ensure_current_url_allowed(page, config)
        timeout = _clamp_timeout_ms(timeout_ms, config.timeout_ms)
        locator = resolve_playwright_locator(page, spec)
        if attribute:
            raw_val = locator.get_attribute(attribute, timeout=timeout)
            text = str(raw_val or "")
        else:
            meta = locator.evaluate(_READ_ELEMENT_VALUE_JS)
            if isinstance(meta, dict) and meta.get("isControl"):
                text = str(locator.input_value(timeout=timeout) or "")
            else:
                text = str(locator.inner_text(timeout=timeout) or "")
        logger.info("[WebUse] WEB_EXTRACT_TEXT read %d char(s).", len(text))
        return WebActionResult(success=True, value=text.strip(), url=sanitize_url_for_log(str(getattr(page, "url", ""))))

    def close(self) -> None:
        """Idempotently closes/disconnects Playwright resources and releases any profile lock."""
        if self._owner_thread_id is not None and threading.get_ident() != self._owner_thread_id:
            logger.warning("[WebUse] Skipping cross-thread close(); Playwright Sync API is thread-bound.")
            return

        browser = self._browser
        ctx = self._context
        pw = self._playwright
        is_cdp = self._is_cdp
        lock = self._profile_lock

        self._browser = None
        self._context = None
        self._page = None
        self._playwright = None
        self._config = None
        self._is_cdp = False
        self._profile_lock = None
        self._profile_lock_key = None
        self._owner_thread_id = None

        try:
            if is_cdp and browser is not None:
                # Disconnects CDP client without killing the user's running browser window.
                browser.close()
            elif not is_cdp and ctx is not None:
                ctx.close()
        except Exception as e:
            logger.debug("[WebUse] Error closing browser/context: %s", e)
        finally:
            if pw is not None:
                try:
                    pw.stop()
                except Exception as e:
                    logger.debug("[WebUse] Error stopping Playwright driver: %s", e)
            if lock is not None:
                try:
                    lock.release()
                except RuntimeError:
                    pass


def url_matches_hosts(url: str, allowed_hosts: Sequence[str]) -> bool:
    """Convenience helper matching a URL's host against `allowed_hosts` without throwing."""
    try:
        validate_url(url, allowed_hosts)
        return True
    except WebSecurityError:
        return False


__all__ = [
    "WebUseSession",
    "host_matches_allowlist",
    "save_web_failure_screenshot",
    "url_matches_hosts",
]
