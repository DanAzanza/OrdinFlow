"""Unit and contract tests for `core/web_use/` (Layer 0 + fake Playwright session)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from core.web_use.locators import MAX_FRAME_DEPTH, parse_locator, resolve_playwright_locator
from core.web_use.models import WebLocatorSpec, WebSecurityError, WebSessionConfig
from core.web_use.security import (
    check_draft_only_guard,
    host_matches_allowlist,
    resolve_browser_profile_dir,
    sanitize_url_for_log,
    validate_loopback_cdp_url,
    validate_url,
)
from core.web_use.session import WebUseSession


# ---------------------------------------------------------------------------
# Fake Playwright primitives for 100% offline/browserless contract tests
# ---------------------------------------------------------------------------


class _FakeDialog:
    def __init__(self, dialog_type: str = "confirm") -> None:
        self.type = dialog_type
        self.dismissed = False
        self.accepted = False

    def dismiss(self) -> None:
        self.dismissed = True

    def accept(self) -> None:
        self.accepted = True


class _FakeLocator:
    def __init__(self, desc: str, *, eval_info: dict[str, Any] | None = None, text: str = "") -> None:
        self.desc = desc
        self.eval_info = eval_info or {"tag": "button", "inputType": "", "hasFormAction": False, "parts": []}
        self.text = text
        self.calls: list[tuple[str, Any]] = []

    def nth(self, idx: int) -> _FakeLocator:
        self.calls.append(("nth", idx))
        return self

    def fill(self, value: str, timeout: int | None = None) -> None:
        self.calls.append(("fill", value))

    def click(self, timeout: int | None = None) -> None:
        self.calls.append(("click", timeout))

    def type(self, value: str, timeout: int | None = None) -> None:
        self.calls.append(("type", value))

    def press(self, key: str, timeout: int | None = None) -> None:
        self.calls.append(("press", key))

    def select_option(self, *, value: str | None = None, label: str | None = None, timeout: int | None = None) -> None:
        self.calls.append(("select_option", (value, label)))

    def set_input_files(self, files: list[str], timeout: int | None = None) -> None:
        self.calls.append(("set_input_files", list(files)))

    def wait_for(self, *, state: str = "visible", timeout: int | None = None) -> None:
        self.calls.append(("wait_for", state))

    def evaluate(self, js: str) -> dict[str, Any]:
        self.calls.append(("evaluate", "js"))
        return self.eval_info

    def get_attribute(self, attr: str, timeout: int | None = None) -> str:
        return f"attr:{attr}"

    def input_value(self, timeout: int | None = None) -> str:
        return self.text

    def inner_text(self, timeout: int | None = None) -> str:
        return self.text


class _FakePage:
    def __init__(self, url: str = "https://portal.example.de/form", *, locator: _FakeLocator | None = None) -> None:
        self.url = url
        self.redirect_url: str | None = None
        self.events: dict[str, list[Any]] = {}
        self.default_locator = locator or _FakeLocator("default")
        self.locator_log: list[tuple[str, Any]] = []
        self.goto_urls: list[str] = []
        self.load_states: list[str] = []

    def on(self, event: str, handler: Any) -> None:
        self.events.setdefault(event, []).append(handler)

    def goto(self, url: str, timeout: int | None = None) -> None:
        self.goto_urls.append(url)
        self.url = self.redirect_url if self.redirect_url is not None else url

    def frame_locator(self, selector: str) -> _FakePage:
        self.locator_log.append(("frame_locator", selector))
        return self

    def get_by_role(self, role: str, **kwargs: Any) -> _FakeLocator:
        self.locator_log.append(("get_by_role", (role, kwargs)))
        return self.default_locator

    def get_by_label(self, label: str, **kwargs: Any) -> _FakeLocator:
        self.locator_log.append(("get_by_label", (label, kwargs)))
        return self.default_locator

    def get_by_placeholder(self, placeholder: str, **kwargs: Any) -> _FakeLocator:
        self.locator_log.append(("get_by_placeholder", (placeholder, kwargs)))
        return self.default_locator

    def get_by_text(self, text: str, **kwargs: Any) -> _FakeLocator:
        self.locator_log.append(("get_by_text", (text, kwargs)))
        return self.default_locator

    def get_by_test_id(self, test_id: str) -> _FakeLocator:
        self.locator_log.append(("get_by_test_id", test_id))
        return self.default_locator

    def locator(self, selector: str) -> _FakeLocator:
        self.locator_log.append(("locator", selector))
        return self.default_locator

    def wait_for_load_state(self, state: str, timeout: int | None = None) -> None:
        self.load_states.append(state)


class _FakeContext:
    def __init__(self, pages: list[_FakePage] | None = None) -> None:
        self.pages = pages if pages is not None else []
        self.events: dict[str, list[Any]] = {}
        self.closed = False

    def on(self, event: str, handler: Any) -> None:
        self.events.setdefault(event, []).append(handler)

    def new_page(self) -> _FakePage:
        p = _FakePage("about:blank")
        self.pages.append(p)
        for cb in self.events.get("page", []):
            cb(p)
        return p

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, contexts: list[_FakeContext]) -> None:
        self.contexts = contexts
        self.closed = False

    def new_context(self, **kwargs: Any) -> _FakeContext:
        ctx = _FakeContext([])
        self.contexts.append(ctx)
        return ctx

    def close(self) -> None:
        self.closed = True


class _FakePlaywright:
    def __init__(self, *, context: _FakeContext | None = None, browser: _FakeBrowser | None = None, fail_channels: set[str] | None = None) -> None:
        self.context = context or _FakeContext([_FakePage("https://portal.example.de/start")])
        self.browser = browser or _FakeBrowser([self.context])
        self.fail_channels = fail_channels or set()
        self.stopped = False
        self.launched_channels: list[str | None] = []
        self.chromium = self

    def start(self) -> _FakePlaywright:
        return self

    def stop(self) -> None:
        self.stopped = True

    def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
        chan = kwargs.get("channel")
        self.launched_channels.append(chan)
        if chan in self.fail_channels:
            raise RuntimeError(f"Browser channel '{chan}' executable doesn't exist")
        return self.context

    def connect_over_cdp(self, url: str) -> _FakeBrowser:
        return self.browser


# ---------------------------------------------------------------------------
# 1. URL / Host Allowlist, Redaction & CDP Loopback Guard
# ---------------------------------------------------------------------------


def test_validate_url_allows_https_loopback_and_wildcards() -> None:
    assert validate_url("https://portal.example.de/inbox?x=1", ["portal.example.de"]) == "https://portal.example.de/inbox?x=1"
    assert validate_url("https://sub.example.de/path", ["*.example.de"]) == "https://sub.example.de/path"
    assert validate_url("http://127.0.0.1:8080/api", ["127.0.0.1"]) == "http://127.0.0.1:8080/api"
    assert validate_url("http://localhost:3000", ["localhost"]) == "http://localhost:3000"
    assert validate_url("http://[::1]:9222/status", ["::1"]) == "http://[::1]:9222/status"
    assert host_matches_allowlist("a.b.example.de", ["*.example.de"]) is True
    # Wildcard must NOT match apex or lookalike suffix
    assert host_matches_allowlist("example.de", ["*.example.de"]) is False
    assert host_matches_allowlist("evil-example.de", ["*.example.de"]) is False


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "blob:https://portal.example.de/123",
        "http://portal.example.de/insecure",
        "https://user:pass@portal.example.de/",
        "https://evil.com\\@portal.example.de/",
        "https://evil.example.org/phish",
        "https://portal.example.de\n/bad",
    ],
)
def test_validate_url_rejects_unsafe_or_disallowed_urls(bad_url: str) -> None:
    with pytest.raises(WebSecurityError):
        validate_url(bad_url, ["portal.example.de"])


def test_validate_url_rejects_overly_broad_wildcards() -> None:
    with pytest.raises(WebSecurityError):
        validate_url("https://portal.example.de", ["*"])
    with pytest.raises(WebSecurityError):
        validate_url("https://portal.example.de", [])


def test_sanitize_url_for_log_strips_userinfo_query_and_fragment() -> None:
    raw = "https://alice:secret@portal.example.de:8443/patients/123?token=abc&pnr=999#section"
    sanitized = sanitize_url_for_log(raw)
    assert sanitized == "https://portal.example.de:8443/patients/123"
    assert "alice" not in sanitized
    assert "secret" not in sanitized
    assert "token" not in sanitized
    assert "999" not in sanitized


@pytest.mark.parametrize(
    "good_cdp",
    [
        "http://127.0.0.1:9222",
        "http://localhost:9222",
        "http://[::1]:9222",
        "ws://127.0.0.1:9222/devtools/browser/abc",
    ],
)
def test_validate_loopback_cdp_url_accepts_loopback(good_cdp: str) -> None:
    assert validate_loopback_cdp_url(good_cdp) == good_cdp


@pytest.mark.parametrize(
    "bad_cdp",
    [
        "",
        "http://0.0.0.0:9222",
        "http://192.168.1.10:9222",
        "http://127.0.0.1.evil.com:9222",
        "http://127.0.0.1",
        "http://user:pass@127.0.0.1:9222",
        "http://127.0.0.1:9222?foo=bar",
        "ftp://127.0.0.1:9222",
    ],
)
def test_validate_loopback_cdp_url_rejects_non_loopback_or_malformed(bad_cdp: str) -> None:
    with pytest.raises(WebSecurityError):
        validate_loopback_cdp_url(bad_cdp)


def test_resolve_browser_profile_dir_rejects_bad_names(tmp_path: Path) -> None:
    ok = resolve_browser_profile_dir("portal_main-1", base_dir=tmp_path)
    assert ok == (tmp_path / "portal_main-1").resolve()
    for bad in ("../escape", "bad/name", "CON", "nul", "has space", ""):
        with pytest.raises(WebSecurityError):
            resolve_browser_profile_dir(bad, base_dir=tmp_path)


# ---------------------------------------------------------------------------
# 2. Draft-Only Guard & Semantic / Nested iFrame Locators
# ---------------------------------------------------------------------------


def test_check_draft_only_guard() -> None:
    assert check_draft_only_guard(["Verbindlich einreichen"]) == (True, "einreichen")
    assert check_draft_only_guard(["Absenden"]) == (True, "absenden")
    assert check_draft_only_guard(["", "Submit Form"]) == (True, "submit")
    assert check_draft_only_guard(["Kostenpflichtig bestellen"]) == (True, "kostenpflichtig")
    assert check_draft_only_guard(["Entwurf speichern"]) == (False, "")
    assert check_draft_only_guard(["Zwischenspeichern"]) == (False, "")


def test_parse_and_resolve_locators_with_nested_frames() -> None:
    spec = parse_locator(
        {"strategy": "role", "role": "button", "name": "Entwurf speichern", "exact": True, "nth": 1, "frame": ["#outer", "iframe.inner"]}
    )
    assert spec == WebLocatorSpec(
        strategy="role",
        value="button",
        name="Entwurf speichern",
        exact=True,
        nth=1,
        frames=("#outer", "iframe.inner"),
    )

    page = _FakePage()
    loc = resolve_playwright_locator(page, spec)
    assert page.locator_log[:2] == [("frame_locator", "#outer"), ("frame_locator", "iframe.inner")]
    assert page.locator_log[2] == ("get_by_role", ("button", {"exact": True, "name": "Entwurf speichern"}))
    assert ("nth", 1) in loc.calls

    # Desktop locators and overly deep frame chains are rejected
    with pytest.raises(ValueError):
        parse_locator({"type": "auto", "prompt": "Save"})
    with pytest.raises(ValueError):
        parse_locator({"strategy": "css", "value": "#btn", "frame": [f"#f{i}" for i in range(MAX_FRAME_DEPTH + 1)]})
    with pytest.raises(ValueError):
        parse_locator({"strategy": "css", "value": "#btn", "nth": -1})


# ---------------------------------------------------------------------------
# 3. WebUseSession Contract Tests (Fake Playwright)
# ---------------------------------------------------------------------------


def test_session_persistent_channel_fallback_and_dialog_dismiss(tmp_path: Path) -> None:
    pw = _FakePlaywright(fail_channels={"msedge"})
    session = WebUseSession(profile_base_dir=tmp_path)
    cfg = WebSessionConfig(mode="persistent", profile_name="portal", allowed_hosts=("portal.example.de",))

    with (
        patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw),
        patch("core.web_use.session.sys.platform", "win32"),
    ):
        res = session.connect(cfg)
        assert res.success is True
        assert pw.launched_channels == ["msedge", "chrome"]

        # Existing page receives fail-closed dialog.dismiss() handler
        existing_page = pw.context.pages[0]
        dlg1 = _FakeDialog("confirm")
        existing_page.events["dialog"][0](dlg1)
        assert dlg1.dismissed is True and dlg1.accepted is False

        # Newly created tab also inherits fail-closed dialog guard
        new_page = pw.context.new_page()
        dlg2 = _FakeDialog("alert")
        new_page.events["dialog"][0](dlg2)
        assert dlg2.dismissed is True and dlg2.accepted is False

        session.close()
        assert pw.context.closed is True
        assert pw.stopped is True


def test_session_cdp_tab_matching_fail_closed_and_disconnect_only() -> None:
    other_page = _FakePage("https://mail.private.example/")
    portal_page = _FakePage("https://portal.example.de/dashboard")
    ctx = _FakeContext([other_page, portal_page])
    browser = _FakeBrowser([ctx])
    pw = _FakePlaywright(context=ctx, browser=browser)
    session = WebUseSession()

    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw):
        # Fails closed when no tab matches url_contains and create_tab_if_missing=False
        with pytest.raises(WebSecurityError):
            session.connect(
                WebSessionConfig(
                    mode="cdp",
                    cdp_url="http://127.0.0.1:9222",
                    allowed_hosts=("portal.example.de",),
                    url_contains="/missing-tab",
                    create_tab_if_missing=False,
                )
            )
        assert browser.closed is True
        assert pw.stopped is True

        # Attaches strictly to matching portal tab (never mail.private.example)
        pw2 = _FakePlaywright(context=ctx, browser=browser)
        with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw2):
            res = session.connect(
                WebSessionConfig(
                    mode="cdp",
                    cdp_url="http://127.0.0.1:9222",
                    allowed_hosts=("portal.example.de",),
                    url_contains="/dashboard",
                )
            )
            assert res.success is True
            assert session.page is portal_page
            session.close()
            # CDP close calls browser.close() (disconnect) and leaves user context open
            assert browser.closed is True
            assert ctx.closed is False
            assert pw2.stopped is True


def test_session_redirect_host_guard_and_draft_only_click_and_fill(tmp_path: Path) -> None:
    btn_loc = _FakeLocator(
        "submit_span",
        eval_info={
            "tag": "button",
            "inputType": "submit",
            "hasFormAction": False,
            "parts": ["Verbindlich einreichen"],
        },
    )
    safe_loc = _FakeLocator(
        "draft_btn",
        eval_info={
            "tag": "button",
            "inputType": "button",
            "hasFormAction": False,
            "parts": ["Entwurf speichern"],
        },
    )
    page = _FakePage("https://portal.example.de/form", locator=btn_loc)
    pw = _FakePlaywright(context=_FakeContext([page]))
    session = WebUseSession(profile_base_dir=tmp_path)

    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw):
        session.connect(WebSessionConfig(mode="persistent", allowed_hosts=("portal.example.de",), draft_only=True))

        # 1. Nested submit button blocked by DOM inspection even with generic CSS locator
        with pytest.raises(WebSecurityError):
            session.click(parse_locator({"strategy": "css", "value": "span.icon"}))
        assert not any(name == "click" for name, _ in btn_loc.calls)

        # 2. Safe draft button allowed
        page.default_locator = safe_loc
        assert session.click(parse_locator({"strategy": "css", "value": "#save-draft"})).success is True
        assert any(name == "click" for name, _ in safe_loc.calls)

        # 3. press_enter in WEB_FILL blocked under draft_only
        with pytest.raises(WebSecurityError):
            session.fill(parse_locator({"strategy": "label", "value": "Name"}), "Muster", press_enter=True)

        # 4. Post-navigation redirect to disallowed host raises WebSecurityError
        page.redirect_url = "https://evil.example.org/steal"
        with pytest.raises(WebSecurityError):
            session.navigate("https://portal.example.de/bounce")

        # 5. Subsequent mutating action also blocked while on disallowed host
        with pytest.raises(WebSecurityError):
            session.fill(parse_locator({"strategy": "label", "value": "Name"}), "Muster")

        session.close()


def test_session_extract_text_handles_text_input_and_attribute(tmp_path: Path) -> None:
    inp_loc = _FakeLocator("inp", eval_info={"isControl": True}, text="P-42")
    div_loc = _FakeLocator("div", eval_info={"isControl": False}, text="Entwurf")
    page = _FakePage("https://portal.example.de/form", locator=inp_loc)
    pw = _FakePlaywright(context=_FakeContext([page]))
    session = WebUseSession(profile_base_dir=tmp_path)

    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw):
        session.connect(WebSessionConfig(mode="persistent", allowed_hosts=("portal.example.de",)))
        assert session.extract_text(parse_locator({"strategy": "css", "value": "#pat"})).value == "P-42"
        page.default_locator = div_loc
        assert session.extract_text(parse_locator({"strategy": "css", "value": "#status"})).value == "Entwurf"
        assert (
            session.extract_text(parse_locator({"strategy": "css", "value": "#status"}), attribute="data-id").value
            == "attr:data-id"
        )
        session.close()


def test_session_partial_persistent_failure_closes_context_and_stops_pw(tmp_path: Path) -> None:
    empty_ctx = _FakeContext([])

    def _boom_new_page() -> Any:
        raise RuntimeError("new_page exploded")

    empty_ctx.new_page = _boom_new_page  # type: ignore[method-assign]
    pw = _FakePlaywright(context=empty_ctx)
    session = WebUseSession(profile_base_dir=tmp_path)

    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw):
        with pytest.raises(RuntimeError, match="new_page exploded"):
            session.connect(WebSessionConfig(mode="persistent", profile_name="partial_fail", allowed_hosts=("portal.example.de",)))

    assert empty_ctx.closed is True
    assert pw.stopped is True


def test_session_fail_closed_allowed_hosts_and_non_dict_eval_and_secret_debug_log(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad_eval_loc = _FakeLocator("bad", eval_info=None)
    bad_eval_loc.evaluate = lambda _js: None  # type: ignore[assignment,return-value]
    page = _FakePage("https://portal.example.de/form", locator=bad_eval_loc)
    pw = _FakePlaywright(context=_FakeContext([page]))
    session = WebUseSession(profile_base_dir=tmp_path)

    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw):
        # Empty allowed_hosts fails closed on navigate
        session.connect(WebSessionConfig(mode="persistent", profile_name="empty_hosts", allowed_hosts=()))
        with pytest.raises(WebSecurityError, match="allowed_hosts"):
            session.navigate("https://portal.example.de/form")

        # Non-dict evaluate() payload fails closed under draft_only=True
        session.connect(WebSessionConfig(mode="persistent", profile_name="empty_hosts", allowed_hosts=("portal.example.de",), draft_only=True))
        with pytest.raises(WebSecurityError, match="unexpected payload"):
            session.click(parse_locator({"strategy": "css", "value": "#mystery"}))

        # Secret value must NOT appear even at DEBUG log level
        secret_val = "UltraSecretPortalPwd!2027"
        with caplog.at_level("DEBUG"):
            session.fill(parse_locator({"strategy": "label", "value": "Passwort"}), secret_val, is_secret=True)
        assert secret_val not in caplog.text

        session.close()
