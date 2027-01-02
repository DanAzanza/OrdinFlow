"""Clean-slate desktop macro recorder using UIA `ElementFromPoint`, `rel_pos`, and cursor OCR."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

import numpy as np
from PIL import Image

from core.computer_use.capture import capture_rect
from core.computer_use.models import Rect
from core.computer_use.uia import UIALocator
from core.computer_use.window import get_active_window_title, get_foreground_hwnd, get_window_rect
from core.image_processing import run_rapid_ocr

try:
    from pynput import keyboard, mouse  # type: ignore[import-untyped]

    PYNPUT_AVAILABLE = True
except Exception:
    PYNPUT_AVAILABLE = False
    keyboard = None  # type: ignore[assignment]
    mouse = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_INTERACTIVE_UIA_TYPES: frozenset[str] = frozenset(
    {"button", "checkbox", "combobox", "edit", "hyperlink", "listitem", "menuitem", "radiobutton", "tabitem", "treeitem"}
)


def ocr_snippet(image: Image.Image) -> str:
    """Runs fast RapidOCR on a small cropped snippet to extract the element label."""
    try:
        res = run_rapid_ocr(np.asarray(image.convert("RGB"), dtype=np.uint8))
        if res:
            texts = [str(item[1]).strip() for item in res if item[1] and len(str(item[1]).strip()) > 1]
            if texts:
                return max(texts, key=len)
    except (ValueError, TypeError, AttributeError, OSError):
        logger.debug("[Recorder] OCR snippet failed", exc_info=True)
    return ""


def _compute_rel_pos(x: int, y: int) -> list[float] | None:
    fg = get_foreground_hwnd()
    if not fg:
        return None
    wrect = get_window_rect(fg)
    if wrect is None or wrect.width <= 0 or wrect.height <= 0:
        return None
    rx = max(0.0, min(1.0, (x - wrect.left) / wrect.width))
    ry = max(0.0, min(1.0, (y - wrect.top) / wrect.height))
    return [round(rx, 4), round(ry, 4)]


def build_recorded_locator(
    x: int,
    y: int,
    *,
    uia_elem: dict[str, Any] | None = None,
    ocr_text: str = "",
    rel_pos: list[float] | None = None,
) -> tuple[dict[str, Any], str]:
    """Builds a layered locator dict and human-readable description for a recorded click."""
    if isinstance(uia_elem, dict):
        auto_id = str(uia_elem.get("automation_id") or "").strip()
        name = str(uia_elem.get("name") or "").strip()
        ctrl_type = str(uia_elem.get("control_type_name") or "").strip().lower()
        if auto_id or (name and ctrl_type in _INTERACTIVE_UIA_TYPES):
            loc: dict[str, Any] = {"type": "auto"}
            if auto_id:
                loc["automation_id"] = auto_id
            if name:
                loc["name"] = name
                loc["prompt"] = name
            elif ocr_text:
                loc["prompt"] = ocr_text
            if ctrl_type:
                loc["control_type"] = ctrl_type
            if rel_pos is not None:
                loc["rel_pos"] = rel_pos
            label = name or auto_id or ocr_text or "UI Element"
            return loc, f"Click on '{label}'"

    if ocr_text:
        loc = {"type": "ocr_contains", "prompt": ocr_text}
        if rel_pos is not None:
            loc["rel_pos"] = rel_pos
        return loc, f"Click on '{ocr_text}'"

    loc = {"type": "vlm", "prompt": f"Element at relative position {rel_pos}" if rel_pos else f"Element at ({x}, {y})"}
    if rel_pos is not None:
        loc["rel_pos"] = rel_pos
    desc = f"Click relative ({rel_pos[0]:.2f}, {rel_pos[1]:.2f})" if rel_pos else f"Click at ({x}, {y})"
    return loc, desc


def _get_modifier_name(key: Any) -> str | None:
    if PYNPUT_AVAILABLE and keyboard is not None:
        mapping = {
            keyboard.Key.ctrl: "ctrl",
            keyboard.Key.ctrl_l: "ctrl",
            keyboard.Key.ctrl_r: "ctrl",
            keyboard.Key.alt: "alt",
            keyboard.Key.alt_l: "alt",
            keyboard.Key.alt_r: "alt",
            keyboard.Key.shift: "shift",
            keyboard.Key.shift_l: "shift",
            keyboard.Key.shift_r: "shift",
            keyboard.Key.cmd: "win",
            keyboard.Key.cmd_l: "win",
            keyboard.Key.cmd_r: "win",
        }
        if key in mapping:
            return mapping[key]
    raw = str(getattr(key, "name", "") or (key if isinstance(key, str) else "")).lower()
    if "alt_gr" in raw:
        return None
    if "ctrl" in raw or "control" in raw:
        return "ctrl"
    if "alt" in raw or "menu" in raw:
        return "alt"
    if "shift" in raw:
        return "shift"
    if "cmd" in raw or "win" in raw or "super" in raw:
        return "win"
    return None


class SkillRecorder:
    """Captures mouse/keyboard interactions into structured OrdinFlow export skills."""

    _instance: SkillRecorder | None = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self.is_recording = False
        self.skill_name = "New Recorded Skill"
        self.skill_id = ""
        self.target_window = "Remote Desktop*"
        self.rdp_path_prefix = "\\\\tsclient\\C"
        self.document_types: list[str] = ["*"]

        self.steps: list[dict[str, Any]] = []
        self.current_window = ""
        self.start_time = 0.0
        self.last_event_time = 0.0
        self.last_click_time = 0.0
        self.last_action_desc = "Ready"
        self.last_click_coords: tuple[int, int] = (0, 0)

        self._keyboard_buffer: list[str] = []
        self._active_modifiers: set[str] = set()
        self._active_hotkey_keys: set[str] = set()
        self._mouse_listener: Any = None
        self._keyboard_listener: Any = None

    @classmethod
    def get_instance(cls) -> SkillRecorder:
        with cls._lock:
            if cls._instance is None:
                cls._instance = SkillRecorder()
            return cls._instance

    def start_recording(self, skill_name: str = "New Recorded Skill") -> dict[str, Any]:
        with self._lock:
            if self.is_recording:
                return {"status": "already_recording", "step_count": len(self.steps)}
            if not PYNPUT_AVAILABLE or keyboard is None or mouse is None:
                raise RuntimeError("The module 'pynput' is not installed.")

            self.is_recording = True
            self.skill_name = skill_name or "New Recorded Skill"
            self.skill_id = f"rec_{re.sub(r'\W+', '_', self.skill_name.lower()).strip('_')}_{int(time.time())}"
            self.steps = []
            self.current_window = ""
            self.start_time = time.time()
            self.last_event_time = 0.0
            self.last_click_time = 0.0
            self.last_click_coords = (0, 0)
            self.last_action_desc = "Recording started..."
            self._keyboard_buffer = []
            self._active_modifiers.clear()
            self._active_hotkey_keys.clear()

            win = get_active_window_title()
            if win:
                self.current_window = win
                self.target_window = win
                self._add_step({"description": f"Focus window: {win}", "action_type": "FOCUS_WINDOW", "window_title": win})

            self._mouse_listener = mouse.Listener(on_click=self._on_mouse_click)
            self._keyboard_listener = keyboard.Listener(on_press=self._on_key_press, on_release=self._on_key_release)
            self._mouse_listener.start()
            self._keyboard_listener.start()
            return {"status": "recording_started", "skill_id": self.skill_id, "skill_name": self.skill_name}

    def stop_recording(self) -> dict[str, Any]:
        with self._lock:
            if not self.is_recording:
                return self._synthesize_skill()
            self.is_recording = False
            self.last_action_desc = "Recording stopped."
            for listener in (self._mouse_listener, self._keyboard_listener):
                if listener is not None:
                    try:
                        listener.stop()
                    except (AttributeError, OSError, RuntimeError):
                        logger.debug("[Recorder] Listener stop failed", exc_info=True)
            self._mouse_listener = None
            self._keyboard_listener = None
            self._flush_keyboard_buffer()
            self._active_modifiers.clear()
            self._active_hotkey_keys.clear()
            return self._synthesize_skill()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "is_recording": self.is_recording,
                "skill_id": self.skill_id,
                "skill_name": self.skill_name,
                "step_count": len(self.steps) + (1 if self._keyboard_buffer else 0),
                "elapsed_seconds": round(time.time() - self.start_time, 1) if self.is_recording else 0.0,
                "last_action": self.last_action_desc,
            }

    def _flush_keyboard_buffer(self, press_enter: bool = False) -> None:
        if not self._keyboard_buffer:
            return
        typed_text = "".join(self._keyboard_buffer).strip()
        self._keyboard_buffer = []
        if typed_text:
            self._add_step(
                {
                    "description": f"Type text: '{typed_text}'",
                    "action_type": "TYPE_TEXT",
                    "text": typed_text,
                    "press_enter": press_enter,
                }
            )
            self.last_action_desc = f"Captured text ({len(typed_text)} chars)"

    def _add_step(self, step: dict[str, Any]) -> None:
        step["id"] = f"step_{len(self.steps) + 1}"
        self.steps.append(step)

    def _on_mouse_click(self, x: int, y: int, button: Any, pressed: bool) -> None:
        if not self.is_recording or not pressed:
            return
        is_left = (button == mouse.Button.left) if mouse is not None else (button == "left")
        if not is_left:
            return

        with self._lock:
            try:
                now = time.time()
                self._flush_keyboard_buffer()
                active_win = get_active_window_title()
                if active_win and active_win != self.current_window:
                    self.current_window = active_win
                    self._add_step(
                        {"description": f"Focus window: {active_win}", "action_type": "FOCUS_WINDOW", "window_title": active_win}
                    )

                is_double = (
                    (now - self.last_click_time < 0.45)
                    and abs(x - self.last_click_coords[0]) < 10
                    and abs(y - self.last_click_coords[1]) < 10
                )
                self.last_click_time = now
                self.last_click_coords = (x, y)
                if is_double and self.steps and self.steps[-1].get("action_type") == "CLICK":
                    self.steps[-1]["action_type"] = "DOUBLE_CLICK"
                    self.steps[-1]["description"] = self.steps[-1]["description"].replace("Click", "Double click")
                    self.last_action_desc = "Double click captured"
                    return

                uia_elem = UIALocator.element_from_point(int(x), int(y))
                rel_pos = _compute_rel_pos(int(x), int(y))
                ocr_text = ""
                snippet = capture_rect(Rect(int(x) - 120, int(y) - 40, int(x) + 120, int(y) + 40))
                if snippet is not None:
                    ocr_text = ocr_snippet(snippet)

                locator, desc = build_recorded_locator(
                    int(x), int(y), uia_elem=uia_elem, ocr_text=ocr_text, rel_pos=rel_pos
                )
                time_diff = now - (self.last_event_time or now)
                self.last_event_time = now
                delay_ms = max(500, min(10000, int(time_diff * 1000))) if time_diff > 0.8 else 500
                self._add_step({"description": desc, "action_type": "CLICK", "locator": locator, "delay_ms": delay_ms})
                self.last_action_desc = desc
            except Exception as e:
                logger.error("[Recorder] Error handling mouse click: %s", e, exc_info=True)

    def _on_key_release(self, key: Any) -> None:
        if not self.is_recording:
            return
        with self._lock:
            mod_name = _get_modifier_name(key)
            if mod_name:
                self._active_modifiers.discard(mod_name)
            char_val = getattr(key, "char", None)
            if char_val:
                if 1 <= ord(char_val) <= 26:
                    char_val = chr(ord(char_val) + ord("a") - 1)
                self._active_hotkey_keys.discard(char_val.lower())
            elif getattr(key, "name", None):
                self._active_hotkey_keys.discard(str(key.name).lower())
            elif isinstance(key, str):
                self._active_hotkey_keys.discard(key.lower())

    def _on_key_press(self, key: Any) -> None:
        if not self.is_recording:
            return
        with self._lock:
            try:
                mod_name = _get_modifier_name(key)
                if mod_name:
                    self._active_modifiers.add(mod_name)
                    return
                if getattr(key, "name", None) == "alt_gr":
                    return

                char_val = ""
                key_name = ""
                raw_char = getattr(key, "char", None)
                if raw_char is not None:
                    char_val = chr(ord(raw_char) + ord("a") - 1) if 1 <= ord(raw_char) <= 26 else raw_char
                elif getattr(key, "name", None):
                    key_name = str(key.name).lower()

                ctrl_or_alt = bool(self._active_modifiers & {"ctrl", "alt", "win"})
                is_altgr_printable = (
                    ctrl_or_alt and bool(char_val) and ord(char_val) >= 32 and char_val not in "abcdefghijklmnopqrstuvwxyz"
                )
                if ctrl_or_alt and not is_altgr_printable:
                    target_key = char_val.lower() if char_val else key_name
                    if not target_key or target_key in self._active_hotkey_keys:
                        return
                    self._active_hotkey_keys.add(target_key)
                    self._flush_keyboard_buffer()
                    keys_list = [m for m in ("ctrl", "alt", "shift", "win") if m in self._active_modifiers]
                    if target_key not in keys_list:
                        keys_list.append(target_key)
                    desc = f"Press hotkey: {' + '.join(k.upper() for k in keys_list)}"
                    self._add_step({"description": desc, "action_type": "HOTKEY", "keys": keys_list, "delay_ms": 500})
                    self.last_action_desc = desc
                    return

                if char_val:
                    self._keyboard_buffer.append(char_val)
                elif keyboard is not None and key == keyboard.Key.space:
                    self._keyboard_buffer.append(" ")
                elif keyboard is not None and key == keyboard.Key.backspace:
                    if self._keyboard_buffer:
                        self._keyboard_buffer.pop()
                elif keyboard is not None and key in (keyboard.Key.enter, keyboard.Key.tab):
                    self._flush_keyboard_buffer(press_enter=(key == keyboard.Key.enter))
            except Exception as e:
                logger.debug("[Recorder] Keyboard event failed: %s", e, exc_info=True)

    def _synthesize_skill(self) -> dict[str, Any]:
        self._flush_keyboard_buffer()
        if self.steps:
            last = self.steps[-1]
            last_text = f"{last.get('description', '')} {(last.get('locator') or {}).get('prompt', '')}".lower()
            if any(k in last_text for k in ("stop", "aufnahme", "recorder")):
                self.steps.pop()

        cleaned_steps = [{**s, "id": f"step_{idx}"} for idx, s in enumerate(self.steps, start=1)]
        if not cleaned_steps:
            cleaned_steps = [
                {
                    "id": "step_1",
                    "description": "Focus window",
                    "action_type": "FOCUS_WINDOW",
                    "window_title": self.target_window or "Remote Desktop*",
                }
            ]
        return {
            "id": self.skill_id or f"rec_{int(time.time())}",
            "name": self.skill_name or "New Recorded Skill",
            "description": f"Automatically recorded skill ({len(cleaned_steps)} actions).",
            "target_window": self.target_window or "Remote Desktop*",
            "rdp_path_prefix": self.rdp_path_prefix,
            "document_types": self.document_types,
            "enabled": True,
            "steps": cleaned_steps,
        }
