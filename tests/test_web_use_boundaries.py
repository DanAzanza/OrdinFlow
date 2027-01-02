"""Boundary, security, lifecycle, and manager-gate tests for `core/web_use/`."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from core.skills.engines.export_engine import ExportEngine
from core.skills.exceptions import SkillActionError
from core.skills.manager import SkillManager
from core.web_use.models import WebDependencyError, WebSecurityError, WebSessionConfig, WebUseError
from core.web_use.security import validate_upload_files
from core.web_use.session import WebUseSession
from tests.test_web_use import _FakeContext, _FakeLocator, _FakePage, _FakePlaywright


# ---------------------------------------------------------------------------
# 1. Upload File Confinement, Symlinks & Sidecar Rejection
# ---------------------------------------------------------------------------


def test_validate_upload_files_blocks_traversal_outside_sidecars_and_symlinks(tmp_path: Path) -> None:
    allowed = tmp_path / "Cases"
    outside = tmp_path / "Outside"
    allowed.mkdir()
    outside.mkdir()
    valid_pdf = allowed / "report.pdf"
    valid_pdf.write_bytes(b"%PDF-1.4")
    case_json = allowed / ".case.json"
    case_json.write_text("{}", encoding="utf-8")
    meta_file = allowed / "report.pdf.meta"
    meta_file.write_text("{}", encoding="utf-8")
    outside_pdf = outside / "secret.pdf"
    outside_pdf.write_bytes(b"%PDF-1.4")

    # Happy path with deduplication
    assert validate_upload_files([valid_pdf, str(valid_pdf)], allowed_roots=[allowed]) == [str(valid_pdf.resolve())]

    # Negative cases
    for bad_list in (
        [],
        [allowed / "missing.pdf"],
        [allowed / ".." / "Outside" / "secret.pdf"],
        [outside_pdf],
        [case_json],
        [meta_file],
        [allowed / "CON.txt"],
    ):
        with pytest.raises(WebSecurityError):
            validate_upload_files(bad_list, allowed_roots=[allowed])

    # Symlink rejection (when OS allows creating symlinks)
    sym_pdf = allowed / "link.pdf"
    try:
        sym_pdf.symlink_to(outside_pdf)
    except OSError:
        return
    with pytest.raises(WebSecurityError):
        validate_upload_files([sym_pdf], allowed_roots=[allowed])


# ---------------------------------------------------------------------------
# 2. ExportEngine Lifecycle, `CALL_SKILL` Reuse, `dry_run`, Missing Playwright
# ---------------------------------------------------------------------------


def test_export_engine_web_dry_run_makes_zero_playwright_calls(tmp_path: Path) -> None:
    case_dir = tmp_path / "Case1"
    case_dir.mkdir()
    pdf = case_dir / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    skill_def = {
        "id": "web_dry",
        "name": "Web Dry",
        "type": "export",
        "steps": [
            {
                "id": "w1",
                "action_type": "WEB_CONNECT",
                "mode": "persistent",
                "profile_name": "portal",
                "allowed_hosts": ["portal.example.de"],
                "draft_only": True,
            },
            {"id": "w2", "action_type": "WEB_NAVIGATE", "url": "https://portal.example.de/new"},
            {"id": "w3", "action_type": "WEB_FILL", "locator": {"strategy": "label", "value": "Name"}, "text": "{Nachname}"},
            {"id": "w4", "action_type": "WEB_UPLOAD_FILE", "locator": {"strategy": "css", "value": "input[type=file]"}, "file_paths": "matching_files"},
            {"id": "w5", "action_type": "WEB_CLICK", "locator": {"strategy": "role", "value": "button", "name": "Entwurf speichern"}},
        ],
    }
    engine = ExportEngine(skill_def)
    with patch("core.web_use.session._load_sync_playwright", side_effect=AssertionError("Playwright must not be loaded in dry_run")):
        assert engine.execute_actions({"Nachname": "Muster", "matching_files": [str(pdf)]}, dry_run=True) is True


def test_export_engine_web_missing_playwright_raises_actionable_error() -> None:
    skill_def = {
        "id": "web_missing_pw",
        "name": "Web Missing PW",
        "type": "export",
        "steps": [{"id": "w1", "action_type": "WEB_CONNECT", "mode": "persistent", "on_error": "CONTINUE"}],
    }
    engine = ExportEngine(skill_def)
    with patch("core.web_use.session._load_sync_playwright", side_effect=WebDependencyError('Install with: pip install -e ".[web]"')):
        with pytest.raises(SkillActionError, match=r'pip install -e "\.\[web\]"'):
            engine.execute_actions({})


def test_export_engine_web_security_error_cannot_be_suppressed_and_closes_on_failure(tmp_path: Path) -> None:
    btn_loc = _FakeLocator(
        "submit_btn",
        eval_info={"tag": "button", "inputType": "submit", "hasFormAction": False, "parts": ["Verbindlich absenden"]},
    )
    page = _FakePage("https://portal.example.de/form", locator=btn_loc)
    pw = _FakePlaywright(context=_FakeContext([page]))

    skill_def = {
        "id": "web_sec",
        "name": "Web Sec",
        "type": "export",
        "steps": [
            {
                "id": "w1",
                "action_type": "WEB_CONNECT",
                "mode": "persistent",
                "profile_name": "sec_test",
                "allowed_hosts": ["portal.example.de"],
                "draft_only": True,
            },
            {
                "id": "w2",
                "action_type": "WEB_CLICK",
                "locator": {"strategy": "css", "value": "button"},
                "on_error": "CONTINUE",  # MUST NOT suppress WebSecurityError
            },
        ],
    }
    engine = ExportEngine(skill_def)
    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw):
        with pytest.raises(SkillActionError, match="draft_only"):
            engine.execute_actions({})
    assert pw.context.closed is True
    assert pw.stopped is True


def test_export_engine_call_skill_shares_web_session_without_premature_close(tmp_path: Path) -> None:
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    file_loc = _FakeLocator("file_input")
    page = _FakePage("https://portal.example.de/form", locator=file_loc)
    pw = _FakePlaywright(context=_FakeContext([page]))

    skills = {
        "portal_login": {
            "id": "portal_login",
            "name": "portal_login",
            "type": "export",
            "steps": [
                {
                    "id": "l1",
                    "action_type": "WEB_CONNECT",
                    "mode": "persistent",
                    "profile_name": "shared_prof",
                    "allowed_hosts": ["portal.example.de"],
                }
            ],
        },
        "parent_flow": {
            "id": "parent_flow",
            "name": "parent_flow",
            "type": "export",
            "steps": [
                {"id": "p1", "action_type": "CALL_SKILL", "skill_id": "portal_login"},
                {
                    "id": "p2",
                    "action_type": "WEB_UPLOAD_FILE",
                    "locator": {"strategy": "css", "value": "input[type=file]"},
                    "file_paths": "{matching_files}",
                },
            ],
        },
    }

    class _FakeSkillMgr:
        def get_skill(self, sid: str):
            return skills.get(sid)

    engine = ExportEngine(skills["parent_flow"], skill_manager=_FakeSkillMgr())
    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw):
        assert engine.execute_actions({"matching_files": [str(pdf)]}) is True

    # Upload succeeded on the session created inside CALL_SKILL, and parent closed it at the end.
    assert ("set_input_files", [str(pdf.resolve())]) in file_loc.calls
    assert pw.context.closed is True
    assert pw.stopped is True


def test_web_session_profile_lock_and_cross_thread_rejection(tmp_path: Path) -> None:
    pw1 = _FakePlaywright()
    pw2 = _FakePlaywright()
    s1 = WebUseSession(profile_base_dir=tmp_path)
    s2 = WebUseSession(profile_base_dir=tmp_path)
    cfg = WebSessionConfig(mode="persistent", profile_name="contended_profile")

    with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw1):
        s1.connect(cfg)
        try:
            # Second session on same profile fails fast
            with patch("core.web_use.session._load_sync_playwright", return_value=lambda: pw2):
                with pytest.raises(WebUseError, match="already in use"):
                    s2.connect(cfg)

            # Accessing s1 from a different thread fails fast
            errors: list[Exception] = []

            def _other_thread() -> None:
                try:
                    s1.navigate("https://portal.example.de")
                except Exception as exc:
                    errors.append(exc)

            t = threading.Thread(target=_other_thread)
            t.start()
            t.join(timeout=2.0)
            assert errors and isinstance(errors[0], WebUseError)
        finally:
            s1.close()


# ---------------------------------------------------------------------------
# 3. SkillManager.save_skill Recursive Web Security Gate
# ---------------------------------------------------------------------------


def test_skill_manager_save_skill_rejects_unsafe_nested_web_actions(tmp_path: Path) -> None:
    mgr = SkillManager(skills_dir=str(tmp_path / "skills"))

    # Nested traversal in WEB_UPLOAD_FILE inside BRANCH
    bad_upload = {
        "name": "BadWebUpload",
        "type": "export",
        "tasks": [
            {
                "id": "t1",
                "title": "Main",
                "actions": [
                    {
                        "id": "b1",
                        "action_type": "BRANCH",
                        "condition": "True",
                        "then_actions": [
                            {"id": "u1", "action_type": "WEB_UPLOAD_FILE", "file_path": "../../Windows/win.ini"}
                        ],
                    }
                ],
            }
        ],
    }
    with pytest.raises(ValueError, match="traversal"):
        mgr.save_skill(bad_upload)

    # Non-loopback CDP URL inside FOR_EACH_DOCUMENT
    bad_cdp = {
        "name": "BadCdp",
        "type": "export",
        "steps": [
            {
                "id": "f1",
                "action_type": "FOR_EACH_DOCUMENT",
                "actions": [
                    {"id": "c1", "action_type": "WEB_CONNECT", "mode": "cdp", "cdp_url": "http://10.0.0.5:9222"}
                ],
            }
        ],
    }
    with pytest.raises(ValueError, match="cdp_url"):
        mgr.save_skill(bad_cdp)

    # Placeholder inside security-boundary allowed_hosts
    bad_hosts = {
        "name": "BadHosts",
        "type": "export",
        "steps": [
            {
                "id": "c1",
                "action_type": "WEB_CONNECT",
                "mode": "persistent",
                "allowed_hosts": ["{UntrustedHost}"],
            }
        ],
    }
    with pytest.raises(ValueError, match="Placeholders"):
        mgr.save_skill(bad_hosts)

    # Safe web skill with placeholder file_path and matching_files saves cleanly
    good = {
        "name": "GoodWebSkill",
        "type": "export",
        "steps": [
            {
                "id": "c1",
                "action_type": "WEB_CONNECT",
                "mode": "persistent",
                "profile_name": "portal_1",
                "allowed_hosts": ["portal.example.de"],
                "draft_only": True,
            },
            {
                "id": "u1",
                "action_type": "WEB_UPLOAD_FILE",
                "file_paths": "{matching_files}",
            },
        ],
    }
    assert mgr.save_skill(good) == "GoodWebSkill"

    # Wildcard allowed_hosts rejected by save_skill
    bad_wildcard = {
        "name": "BadWildcard",
        "type": "export",
        "steps": [
            {"id": "c1", "action_type": "WEB_CONNECT", "mode": "persistent", "allowed_hosts": ["*"]},
        ],
    }
    with pytest.raises(ValueError, match="allowed_hosts"):
        mgr.save_skill(bad_wildcard)

    # Unsafe WEB_CONNECT inside on_error.fallback_action rejected recursively
    bad_fallback = {
        "name": "BadFallback",
        "type": "export",
        "steps": [
            {
                "id": "s1",
                "action_type": "SLEEP",
                "duration_s": 0.01,
                "on_error": {
                    "action": "FALLBACK",
                    "fallback_action": {"id": "fb1", "action_type": "WEB_CONNECT", "mode": "cdp", "cdp_url": "http://192.168.0.5:9222"},
                },
            }
        ],
    }
    with pytest.raises(ValueError, match="cdp_url"):
        mgr.save_skill(bad_fallback)


def test_web_connect_draft_only_none_fails_closed_and_dry_run_requires_allowed_hosts() -> None:
    from core.web_use.dispatcher import _build_session_config

    cfg = _build_session_config({"mode": "persistent", "draft_only": None}, lambda s, _: s, {})
    assert cfg.draft_only is True

    engine = ExportEngine(
        {
            "id": "web_no_hosts",
            "name": "Web No Hosts",
            "type": "export",
            "steps": [
                {"id": "w1", "action_type": "WEB_CONNECT", "mode": "persistent", "profile_name": "p1"},
                {"id": "w2", "action_type": "WEB_NAVIGATE", "url": "https://portal.example.de/form"},
            ],
        }
    )
    with pytest.raises(SkillActionError, match="allowed_hosts"):
        engine.execute_actions({}, dry_run=True)
