"""Action dispatcher connecting `ExportEngine` `WEB_*` steps to `WebUseSession` (Layer 1)."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from core.skills.error_handler import handle_action_error
from core.skills.exceptions import SkillActionError
from core.utils import is_sensitive_credential_text
from core.web_use.locators import parse_locator
from core.web_use.models import (
    DEFAULT_FORBIDDEN_SUBMIT_TERMS,
    WebDependencyError,
    WebLocatorSpec,
    WebSecurityError,
    WebSessionConfig,
    WebUseError,
)
from core.web_use.security import (
    check_draft_only_guard,
    sanitize_url_for_log,
    validate_loopback_cdp_url,
    validate_profile_name,
    validate_upload_files,
    validate_url,
)
from core.web_use.session import WebUseSession, save_web_failure_screenshot

logger = logging.getLogger(__name__)

_EXACT_PLACEHOLDER_RE = re.compile(r"^\{([A-Za-z0-9_]+)\}$")


class WebSessionHolder:
    """Shared mutable session holder so `CALL_SKILL` sub-engines reuse the parent's browser session."""

    def __init__(self, session: WebUseSession | None = None) -> None:
        self.session: WebUseSession | None = session
        self.scope_depth: int = 0
        self.dry_run_config: WebSessionConfig | None = None

    def get_or_create(self) -> WebUseSession:
        if self.session is None:
            self.session = WebUseSession()
        return self.session

    def close(self) -> None:
        self.dry_run_config = None
        if self.session is not None:
            try:
                self.session.close()
            finally:
                self.session = None


def _parse_timeout_ms(step: Mapping[str, Any], default_s: float = 15.0) -> int:
    raw = step.get("timeout_s")
    if raw is None or isinstance(raw, bool):
        return max(100, min(120_000, int(default_s * 1000)))
    try:
        secs = float(raw)
        if not math.isfinite(secs):
            secs = default_s
    except (TypeError, ValueError):
        secs = default_s
    return max(100, min(120_000, int(secs * 1000)))


def _build_session_config(step: Mapping[str, Any], substitute_fn: Callable[[str, Mapping[str, Any]], str], context: Mapping[str, Any]) -> WebSessionConfig:
    raw_mode = str(step.get("mode") or "persistent").strip().lower()
    raw_channel = step.get("channel")
    channel = str(raw_channel).strip() if isinstance(raw_channel, str) and raw_channel.strip() else None
    raw_hosts = step.get("allowed_hosts")
    if isinstance(raw_hosts, str):
        hosts = tuple(h.strip() for h in raw_hosts.split(",") if h.strip())
    elif isinstance(raw_hosts, (list, tuple)):
        hosts = tuple(str(h).strip() for h in raw_hosts if isinstance(h, str) and h.strip())
    else:
        hosts = ()

    extra_terms = step.get("forbidden_submit_terms")
    terms = DEFAULT_FORBIDDEN_SUBMIT_TERMS
    if isinstance(extra_terms, (list, tuple)):
        merged = list(DEFAULT_FORBIDDEN_SUBMIT_TERMS)
        for item in extra_terms:
            clean = str(item or "").strip()
            if clean and clean not in merged:
                merged.append(clean)
        terms = tuple(merged)

    timeout_ms = _parse_timeout_ms(step, default_s=15.0)
    raw_draft = step.get("draft_only")
    draft_only = True if raw_draft is None else bool(raw_draft)
    return WebSessionConfig(
        mode=raw_mode,
        channel=channel,
        cdp_url=str(step.get("cdp_url") or "").strip(),
        profile_name=str(step.get("profile_name") or "default").strip(),
        headless=bool(step.get("headless", False)),
        allowed_hosts=hosts,
        draft_only=draft_only,
        forbidden_submit_terms=terms,
        url_contains=substitute_fn(str(step.get("url_contains") or ""), context).strip(),
        timeout_ms=timeout_ms,
        create_tab_if_missing=bool(step.get("create_tab_if_missing", False)),
    )


def _substitute_web_locator(
    step: Mapping[str, Any],
    context: Mapping[str, Any],
    substitute_fn: Callable[[str, Mapping[str, Any]], str],
) -> WebLocatorSpec:
    raw_loc = step.get("locator")
    if not isinstance(raw_loc, Mapping):
        raise ValueError("Web action requires a 'locator' mapping.")
    loc_dict = dict(raw_loc)
    if "frame" not in loc_dict and "frames" not in loc_dict and step.get("frame") is not None:
        loc_dict["frame"] = step.get("frame")
    for key in ("value", "name", "role", "label", "placeholder", "text", "test_id", "testid", "data-testid", "css", "selector"):
        if isinstance(loc_dict.get(key), str):
            loc_dict[key] = substitute_fn(loc_dict[key], context)
    return parse_locator(loc_dict)


def _resolve_upload_paths(
    step: Mapping[str, Any],
    context: Mapping[str, Any],
    substitute_fn: Callable[[str, Mapping[str, Any]], str],
) -> list[str]:
    """Expands `file_paths` (including list vars like `matching_files`) or `file_path`."""
    collected: list[str] = []
    raw_multi = step.get("file_paths")
    raw_single = step.get("file_path")

    if raw_multi is not None:
        if isinstance(raw_multi, str):
            token = raw_multi.strip()
            match = _EXACT_PLACEHOLDER_RE.fullmatch(token)
            key = match.group(1) if match else token
            ctx_val = context.get(key)
            if isinstance(ctx_val, list):
                collected.extend(str(item) for item in ctx_val if item)
            else:
                resolved = substitute_fn(token, context).strip()
                if resolved:
                    collected.append(resolved)
        elif isinstance(raw_multi, (list, tuple)):
            for entry in raw_multi:
                if not isinstance(entry, str):
                    continue
                match = _EXACT_PLACEHOLDER_RE.fullmatch(entry.strip())
                if match and isinstance(context.get(match.group(1)), list):
                    collected.extend(str(item) for item in context[match.group(1)] if item)
                else:
                    resolved = substitute_fn(entry, context).strip()
                    if resolved:
                        collected.append(resolved)
    elif raw_single is not None:
        resolved = substitute_fn(str(raw_single), context).strip()
        if resolved:
            collected.append(resolved)

    return collected


def _handle_dry_run(
    action_type: str,
    step: Mapping[str, Any],
    holder: WebSessionHolder,
    context: dict[str, Any],
    substitute_fn: Callable[[str, Mapping[str, Any]], str],
    allowed_roots: list[str] | None,
) -> None:
    """Runs Layer-0 pure validation during `dry_run=True` with zero Playwright/browser calls."""
    if action_type == "WEB_CONNECT":
        cfg = _build_session_config(step, substitute_fn, context)
        if cfg.mode not in ("persistent", "cdp"):
            raise WebSecurityError(f"Unsupported WEB_CONNECT mode {cfg.mode!r}.")
        if cfg.mode == "cdp":
            validate_loopback_cdp_url(cfg.cdp_url)
        else:
            validate_profile_name(cfg.profile_name)
        holder.dry_run_config = cfg
        logger.info("  [DRY RUN] WEB_CONNECT validated (mode=%s).", cfg.mode)
        return

    cfg = holder.dry_run_config or (holder.session.config if holder.session is not None else None) or WebSessionConfig()
    if action_type == "WEB_NAVIGATE":
        raw_url = substitute_fn(str(step.get("url") or ""), context).strip()
        validate_url(raw_url, cfg.allowed_hosts)
        logger.info("  [DRY RUN] WEB_NAVIGATE validated: %s", sanitize_url_for_log(raw_url))
        return

    if action_type == "WEB_FILL":
        _substitute_web_locator(step, context, substitute_fn)
        if bool(step.get("press_enter", False)) and cfg.draft_only:
            raise WebSecurityError("Blocked press_enter=True in WEB_FILL while draft_only=True.")
        return

    if action_type == "WEB_SELECT":
        _substitute_web_locator(step, context, substitute_fn)
        return

    if action_type == "WEB_CLICK":
        spec = _substitute_web_locator(step, context, substitute_fn)
        if cfg.draft_only:
            spec_parts = [p for p in (spec.name, spec.value if spec.strategy in ("text", "label", "role") else None) if p]
            blocked, term = check_draft_only_guard(spec_parts, cfg.forbidden_submit_terms)
            if blocked:
                raise WebSecurityError(f"draft_only guard blocked WEB_CLICK (term={term!r}).")
        return

    if action_type == "WEB_UPLOAD_FILE":
        _substitute_web_locator(step, context, substitute_fn)
        paths = _resolve_upload_paths(step, context, substitute_fn)
        validate_upload_files(paths, allowed_roots=allowed_roots)
        return

    if action_type == "WEB_WAIT_FOR":
        if step.get("locator"):
            _substitute_web_locator(step, context, substitute_fn)
        elif not step.get("url_contains") and not step.get("load_state"):
            raise WebUseError("WEB_WAIT_FOR requires 'locator', 'url_contains', or 'load_state'.")
        return

    if action_type == "WEB_EXTRACT_TEXT":
        _substitute_web_locator(step, context, substitute_fn)
        var_name = str(step.get("extract_to_var") or step.get("variable") or "extracted_web_text").strip().strip("{}")
        context.setdefault(var_name, "")
        return

    raise WebUseError(f"Unknown web action type: {action_type!r}")


def _execute_live_web_action(
    action_type: str,
    step: Mapping[str, Any],
    step_id: str,
    holder: WebSessionHolder,
    context: dict[str, Any],
    substitute_fn: Callable[[str, Mapping[str, Any]], str],
    wait_for_queue_fn: Callable[[], bool],
    allowed_roots: list[str] | None,
) -> bool:
    timeout_ms = _parse_timeout_ms(step, default_s=15.0)

    if action_type == "WEB_CONNECT":
        cfg = _build_session_config(step, substitute_fn, context)
        session = holder.get_or_create()
        return session.connect(cfg).success

    session = holder.session
    if session is None or not session.is_connected:
        raise WebUseError("No active browser session. Run WEB_CONNECT before browser actions.")

    if action_type == "WEB_NAVIGATE":
        url = substitute_fn(str(step.get("url") or ""), context).strip()
        return session.navigate(url, timeout_ms=timeout_ms).success

    if action_type == "WEB_FILL":
        spec = _substitute_web_locator(step, context, substitute_fn)
        raw_text = str(step.get("text") if step.get("text") is not None else (step.get("value") or ""))
        text = substitute_fn(raw_text, context)
        is_secret = bool(step.get("is_secret", False)) or is_sensitive_credential_text(
            raw_text, str(step.get("description") or "")
        )
        return session.fill(
            spec,
            text,
            clear=bool(step.get("clear", True)),
            is_secret=is_secret,
            press_enter=bool(step.get("press_enter", False)),
            timeout_ms=timeout_ms,
        ).success

    if action_type == "WEB_SELECT":
        spec = _substitute_web_locator(step, context, substitute_fn)
        select_by = str(step.get("select_by") or ("label" if step.get("label") is not None else "value")).lower()
        raw_val = step.get("label") if select_by == "label" else step.get("value")
        resolved = substitute_fn(str(raw_val or ""), context)
        if select_by == "label":
            return session.select(spec, label=resolved, timeout_ms=timeout_ms).success
        return session.select(spec, value=resolved, timeout_ms=timeout_ms).success

    if action_type == "WEB_CLICK":
        spec = _substitute_web_locator(step, context, substitute_fn)
        return session.click(spec, timeout_ms=timeout_ms).success

    if action_type == "WEB_UPLOAD_FILE":
        spec = _substitute_web_locator(step, context, substitute_fn)
        paths = _resolve_upload_paths(step, context, substitute_fn)
        return session.upload_files(
            spec,
            paths,
            allowed_roots=allowed_roots,
            via_file_chooser=bool(step.get("via_file_chooser", False)),
            timeout_ms=timeout_ms,
        ).success

    if action_type == "WEB_WAIT_FOR":
        spec = _substitute_web_locator(step, context, substitute_fn) if step.get("locator") else None
        url_contains = substitute_fn(str(step.get("url_contains") or ""), context).strip()
        load_state = str(step.get("load_state") or "").strip()
        state = str(step.get("state") or "visible").strip()
        res = session.wait_for(
            spec=spec,
            state=state,
            url_contains=url_contains,
            load_state=load_state,
            timeout_ms=timeout_ms,
            is_cancelled_fn=lambda: not wait_for_queue_fn(),
        )
        if not res.success:
            raise WebUseError(res.error or f"WEB_WAIT_FOR failed in step {step_id}")
        return True

    if action_type == "WEB_EXTRACT_TEXT":
        spec = _substitute_web_locator(step, context, substitute_fn)
        raw_attr = step.get("attribute")
        attr = str(raw_attr).strip() if isinstance(raw_attr, str) and raw_attr.strip() else None
        var_name = str(step.get("extract_to_var") or step.get("variable") or "extracted_web_text").strip().strip("{}")
        res = session.extract_text(spec, attribute=attr, timeout_ms=timeout_ms)
        if not res.value and bool(step.get("required", False)):
            raise WebUseError(f"WEB_EXTRACT_TEXT returned empty value for required step {step_id}.")
        context[var_name] = res.value
        return True

    raise WebUseError(f"Unknown web action type: {action_type!r}")


def dispatch_web_action(
    *,
    action_type: str,
    step: Mapping[str, Any],
    step_id: str,
    act_idx: int,
    holder: WebSessionHolder,
    context: dict[str, Any],
    substitute_fn: Callable[[str, Mapping[str, Any]], str],
    wait_for_queue_fn: Callable[[], bool],
    dry_run: bool = False,
    allowed_roots: list[str] | None = None,
) -> int | None:
    """Executes one `WEB_*` action step. Returns `act_idx + 1` on success, `None` on failure, or raises `SkillActionError`."""
    try:
        if dry_run:
            _handle_dry_run(action_type, step, holder, context, substitute_fn, allowed_roots)
            return act_idx + 1
        _execute_live_web_action(action_type, step, step_id, holder, context, substitute_fn, wait_for_queue_fn, allowed_roots)
        return act_idx + 1
    except (WebSecurityError, WebDependencyError) as sec_err:
        # Security and missing-dependency errors are ALWAYS fail-closed (never suppressible via on_error: CONTINUE).
        logger.error("[WebUse] Blocking error in step '%s' (%s): %s", step_id, action_type, sec_err)
        raise SkillActionError(step_id, str(sec_err), action_type) from sec_err
    except (WebUseError, ValueError, RuntimeError, TimeoutError, OSError) as err:
        err_msg = f"{action_type} failed in step '{step_id}': {err}"
        page = holder.session.page if holder.session is not None else None
        ok = handle_action_error(
            step,
            step_id,
            err_msg,
            context,
            save_screenshot_fn=lambda sid, msg: save_web_failure_screenshot(page, sid, msg),
        )
        if ok:
            return act_idx + 1
        raise SkillActionError(step_id, err_msg, action_type) from err
