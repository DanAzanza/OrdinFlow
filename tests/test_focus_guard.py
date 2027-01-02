"""Automated negative and invariance tests for Focus Guard & PII clipboard sanitization."""

from __future__ import annotations

from unittest.mock import patch

from core.computer_use.input import paste_text_via_clipboard
from core.computer_use.session import ComputerUseSession
from core.computer_use.window import (
    is_desktop_locked_or_minimized,
    is_target_or_child_active,
    verify_and_ensure_focus,
)


def test_focus_guard_allows_matching_window():
    with (
        patch("core.computer_use.window.sys.platform", "win32"),
        patch("core.computer_use.window.is_desktop_locked_or_minimized", return_value=(False, "")),
        patch("core.computer_use.window.get_active_window_title", return_value="Medistar Praxissoftware - Patient"),
        patch("core.computer_use.window.get_foreground_hwnd", return_value=12345),
        patch("core.computer_use.window.find_window_hwnd", return_value=12345),
    ):
        ok, err = verify_and_ensure_focus("Medistar")
        assert ok is True
        assert err == ""


def test_focus_guard_allows_owned_child_dialog():
    with (
        patch("core.computer_use.window.sys.platform", "win32"),
        patch("core.computer_use.window.is_desktop_locked_or_minimized", return_value=(False, "")),
        patch("core.computer_use.window.get_active_window_title", return_value="Speichern unter"),
        patch("core.computer_use.window.get_foreground_hwnd", return_value=99999),
        patch("core.computer_use.window.find_window_hwnd", return_value=12345),
        patch("core.computer_use.window.get_window_pid", side_effect=lambda hwnd: 4040 if hwnd in (99999, 12345) else None),
    ):
        assert is_target_or_child_active("TurboMed") is True
        ok, err = verify_and_ensure_focus("TurboMed")
        assert ok is True
        assert err == ""


def test_focus_guard_aborts_on_unrelated_foreground():
    cu = ComputerUseSession()
    with (
        patch("core.computer_use.window.sys.platform", "win32"),
        patch("core.computer_use.window.is_desktop_locked_or_minimized", return_value=(False, "")),
        patch("core.computer_use.window.get_active_window_title", return_value="Slack - #general"),
        patch("core.computer_use.window.get_foreground_hwnd", return_value=88888),
        patch("core.computer_use.window.find_window_hwnd", return_value=None),
        patch("core.computer_use.session.save_failure_screenshot"),
    ):
        ok, err = verify_and_ensure_focus("Medistar", auto_activate=False)
        assert ok is False
        assert "not active" in err
        assert "Slack" in err

        outcome = cu.type_text(
            step={"id": "step_1", "action_type": "TYPE_TEXT", "text": "Geheimdaten Patient", "window_title": "Medistar"},
            step_id="step_1",
            action_type="TYPE_TEXT",
            context={},
            target_window="Medistar",
            substitute_fn=lambda t, c: t,
        )
        assert outcome.success is False
        assert "Focus Guard" in outcome.error


def test_focus_guard_desktop_locked_fails_safe():
    with (
        patch("core.computer_use.window.sys.platform", "win32"),
        patch("ctypes.windll.user32.GetForegroundWindow", return_value=0),
    ):
        locked, reason = is_desktop_locked_or_minimized()
        assert locked is True
        assert "detached" in reason or "minimized" in reason

        ok, err = verify_and_ensure_focus("Medistar")
        assert ok is False
        assert "Desktop locked" in err


def test_clipboard_sanitizes_pii_on_restore():
    with (
        patch("sys.platform", "win32"),
        patch("core.computer_use.input._open_clipboard_with_retry", return_value=True),
        patch("core.computer_use.input._get_clipboard_unicode", return_value=None),
        patch("core.computer_use.input._set_clipboard_unicode", return_value=True) as mock_set,
        patch("core.computer_use.input.send_hotkey"),
        patch("core.computer_use.input.time.sleep", return_value=None),
        patch("ctypes.windll.user32.EmptyClipboard") as mock_empty,
        patch("ctypes.windll.user32.CloseClipboard"),
    ):
        result = paste_text_via_clipboard("Patient Diagnosedaten")
        assert result is True
        assert mock_set.call_args.kwargs.get("mark_private") is True
        assert mock_empty.called
