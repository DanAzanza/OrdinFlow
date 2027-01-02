"""Unit tests for GUI automation, locators, screen verification, and waiting in RPA skills."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from core.computer_use.input import paste_text_via_clipboard
from core.computer_use.models import GroundingMatch
from core.computer_use.session import ComputerUseSession
from core.skills.engines.export_engine import ExportEngine
from core.skills.manager import SkillManager
from core.skills.text_helpers import substitute_placeholders


def test_verify_screen_fallback_routine(tmp_path, monkeypatch):
    mgr = SkillManager(skills_dir=str(tmp_path))
    routine_executed = []
    mgr.save_skill(
        {
            "name": "Create Patient Routine",
            "enabled": True,
            "steps": [{"id": "routine_step_1", "action_type": "FOCUS_WINDOW", "window_title": "Remote Desktop*"}],
        }
    )
    main_skill = {
        "name": "Main Export Skill",
        "enabled": True,
        "steps": [
            {
                "id": "check_patient",
                "action_type": "VERIFY_SCREEN",
                "locator": {"type": "auto", "prompt": "{Nachname}"},
                "on_failure_action": "run_skill",
                "on_failure_skill": "Create Patient Routine",
                "max_retries": 1,
                "retry_delay_s": 0.01,
            },
            {"id": "final_upload_step", "action_type": "FOCUS_WINDOW", "window_title": "Remote Desktop*"},
        ],
    }
    mgr.save_skill(main_skill)

    engine = ExportEngine(main_skill, skill_manager=mgr)
    orig_execute = engine.execute_skill

    def mock_execute_skill(skill_id, context=None, depth=0, dry_run=False):
        if skill_id == "Create Patient Routine":
            routine_executed.append(skill_id)
            return True
        return orig_execute(skill_id, context, depth=depth, dry_run=dry_run)

    monkeypatch.setattr(engine, "execute_skill", mock_execute_skill)
    with patch("core.computer_use.grounding.UnifiedGrounder.locate", return_value=None):
        res = engine.execute_actions(context={"Nachname": "Mustermann"})
    assert res is True
    assert "Create Patient Routine" in routine_executed


def test_export_engine_clipboard_paste(monkeypatch):
    typed: list[str] = []
    monkeypatch.setattr("core.computer_use.input.type_unicode_text", lambda t, press_enter=False: typed.append(t))

    monkeypatch.setattr("core.computer_use.input.sys.platform", "linux")
    assert paste_text_via_clipboard("C:\\Test\\Output.pdf", press_enter=False) is True
    assert typed == ["C:\\Test\\Output.pdf"]

    mock_user32 = MagicMock()
    mock_kernel32 = MagicMock()
    mock_windll = MagicMock(user32=mock_user32, kernel32=mock_kernel32)
    monkeypatch.setattr("core.computer_use.input.sys.platform", "win32")
    monkeypatch.setattr("core.computer_use.input._open_clipboard_with_retry", lambda u: True)
    monkeypatch.setattr("core.computer_use.input._get_clipboard_unicode", lambda u, k: None)
    monkeypatch.setattr("core.computer_use.input._set_clipboard_unicode", lambda u, k, t, mark_private=False: True)
    monkeypatch.setattr("core.computer_use.input.send_hotkey", MagicMock())
    monkeypatch.setattr("core.computer_use.input.ctypes.windll", mock_windll, raising=False)
    monkeypatch.setattr("core.computer_use.input.time.sleep", lambda s: None)

    assert paste_text_via_clipboard("C:\\Test\\Output.pdf", press_enter=False) is True


def test_export_engine_wait_for_element():
    skill_def = {
        "name": "Wait Element Skill",
        "tasks": [
            {
                "id": "task_1",
                "title": "Wait Task",
                "actions": [
                    {
                        "id": "act_wait",
                        "action_type": "WAIT_FOR_ELEMENT",
                        "locator": {"type": "ocr_contains", "prompt": "NonExistentElement"},
                        "timeout_s": 0.02,
                        "poll_interval_s": 0.01,
                        "on_failure": "continue",
                    }
                ],
            }
        ],
    }
    engine = ExportEngine(skill_def)
    with (
        patch("core.computer_use.grounding.UnifiedGrounder.locate", return_value=None),
        patch("core.computer_use.session.capture_window", return_value=None),
    ):
        assert engine.execute_actions(context={}) is True


def test_export_engine_app_launch_and_login_skill():
    launch_called = []

    class MockSkillManager:
        def get_skill(self, skill_id):
            launch_called.append(skill_id)
            return {"id": skill_id, "name": skill_id, "enabled": True, "actions": []}

    engine = ExportEngine(
        {"id": "main_export", "name": "Main Export", "type": "export", "launch_skill_id": "rdp_login"},
        skill_manager=MockSkillManager(),
    )

    attempts = {"n": 0}

    def mock_find_hwnd(pattern, require_visible=True):
        attempts["n"] += 1
        return None if attempts["n"] == 1 else 12345

    with (
        patch("core.computer_use.window.find_window_hwnd", side_effect=mock_find_hwnd),
        patch("core.computer_use.window.activate_window", return_value=True),
        patch("core.computer_use.window.time.sleep", return_value=None),
    ):
        ready = engine._cu_session.focus_window(
            step={"window_title": "TargetApp*"},
            context={"patient": "Max"},
            default_target_window="TargetApp*",
            launch_skill_id="rdp_login",
            executable_path="",
            default_maximize=False,
            substitute_fn=substitute_placeholders,
            execute_skill_fn=engine.execute_skill,
            is_cancelled_fn=lambda: False,
        )
    assert ready is True
    assert "rdp_login" in launch_called


def test_export_engine_extract_ui_text_and_set_variable():
    skill_def = {
        "name": "Extraction Test",
        "tasks": [
            {
                "id": "t1",
                "actions": [
                    {
                        "id": "ext1",
                        "action_type": "EXTRACT_UI_TEXT",
                        "locator": {"automation_id": "txt_patient_id"},
                        "extract_to_var": "live_patient_id",
                    },
                    {
                        "id": "val1",
                        "action_type": "VALIDATE_UI_STATE",
                        "condition": {
                            "type": "VARIABLE_MATCHES",
                            "variable": "live_patient_id",
                            "expected": "P-98765",
                        },
                    },
                ],
            }
        ],
    }
    engine = ExportEngine(skill_def)
    context: dict = {}
    with (
        patch("core.computer_use.uia.UIALocator.is_available", return_value=True),
        patch("core.computer_use.uia.UIALocator.get_element_text", return_value="P-98765"),
    ):
        assert engine.execute_actions(context=context) is True
        assert context.get("live_patient_id") == "P-98765"


def test_export_engine_validate_ui_state_on_error_continue():
    skill_def = {
        "name": "Validation Error Test",
        "tasks": [
            {
                "id": "t1",
                "actions": [
                    {
                        "id": "val_fail",
                        "action_type": "VALIDATE_UI_STATE",
                        "condition": {"type": "VARIABLE_MATCHES", "variable": "category", "expected": "Arztbrief"},
                        "on_error": "CONTINUE",
                    }
                ],
            }
        ],
    }
    engine = ExportEngine(skill_def)
    assert engine.execute_actions(context={"category": "Fußscan"}) is True


def test_mouse_click_uia_fast_path():
    click_coords: list[tuple[int, int]] = []
    cu = ComputerUseSession()
    step = {
        "id": "uia_btn_click",
        "action_type": "CLICK",
        "locator": {"automation_id": "btn_confirm", "control_type": "Button"},
    }
    with (
        patch("core.computer_use.grounding.UnifiedGrounder.locate", return_value=GroundingMatch(350, 450, None, "uia", 1.0)),
        patch("core.computer_use.session.send_click", side_effect=lambda x, y, button="left", double=False: click_coords.append((x, y)) or True),
        patch("core.computer_use.session.verify_and_ensure_focus", return_value=(True, "")),
    ):
        out = cu.click(
            step=step,
            step_id="uia_btn_click",
            action_type="CLICK",
            context={},
            target_window="TestApp",
            substitute_fn=substitute_placeholders,
            wait_for_queue_fn=lambda: True,
            sleep_fn=lambda s: True,
        )
    assert out.success is True
    assert click_coords == [(350, 450)]
