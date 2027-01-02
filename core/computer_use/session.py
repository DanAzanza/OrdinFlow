"""Stateful desktop automation session unifying focus, diffing, grounding, input, and waiting."""

from __future__ import annotations

import logging
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any

from core.computer_use.capture import ScreenSession, capture_window
from core.computer_use.diff import compute_frame_diff
from core.computer_use.grounding import UnifiedGrounder
from core.computer_use.input import (
    input_shield,
    paste_text_via_clipboard,
    send_click,
    send_double_click,
    send_hotkey,
    send_scroll,
    type_unicode_text,
)
from core.computer_use.models import ActionOutcome, DiffResult, Rect
from core.computer_use.uia import UIALocator
from core.computer_use.vlm_grounding import evaluate_diff_with_vlm
from core.computer_use.window import (
    ensure_window_ready,
    save_failure_screenshot,
    verify_and_ensure_focus,
)
from core.utils import (
    RESERVED_WIN_NAMES,
    is_sensitive_credential_text,
    resolve_confined_path,
    sanitize_safe_path,
)

logger = logging.getLogger(__name__)


def resolve_failure_policy(step: Mapping[str, Any]) -> str:
    """Normalizes `on_error` (string or dict) and legacy `on_failure` to lowercase policy."""
    raw = step.get("on_error")
    if isinstance(raw, Mapping):
        val = str(raw.get("action") or "ABORT").strip().lower()
    elif isinstance(raw, str) and raw.strip():
        val = raw.strip().lower()
    else:
        val = str(step.get("on_failure") or "stop").strip().lower()
    if val in ("abort", "stop"):
        return "stop"
    if val in ("continue", "ignore"):
        return "continue"
    if val == "retry":
        return "retry"
    if val == "run_skill":
        return "run_skill"
    return val


def validate_target_file_path(
    file_path: str,
    must_exist: bool = True,
    allow_desktop: bool = True,
) -> tuple[bool, str, str | None]:
    """Validates file path for OPEN (must exist) or SAVE (parent in allowed roots)."""
    is_safe, clean_path = sanitize_safe_path(file_path)
    if not is_safe or not clean_path.strip():
        return False, "", f"Path failed security sanitization: {file_path!r}"

    if must_exist:
        resolved = resolve_confined_path(clean_path, allow_desktop=allow_desktop)
        if resolved is None:
            return False, "", f"Target file is outside allowed roots: {clean_path}"
        if resolved.stem.upper() in RESERVED_WIN_NAMES:
            return False, "", f"Target filename {resolved.name!r} is a reserved Windows device name."
        if not resolved.is_file():
            return False, "", f"Target file does not exist on disk: {resolved}"
        return True, str(resolved), None

    abs_clean = os.path.normpath(os.path.abspath(clean_path))
    fname = os.path.basename(abs_clean)
    if not fname or fname in (".", "..") or os.path.splitext(fname)[0].upper() in RESERVED_WIN_NAMES:
        return False, "", f"Target filename {fname!r} is invalid or a reserved Windows device name."
    parent = resolve_confined_path(os.path.dirname(abs_clean), allow_desktop=allow_desktop)
    if parent is None:
        return False, "", f"Target directory is outside allowed roots: {os.path.dirname(abs_clean)}"
    parent_str = str(parent)
    prefix = parent_str if parent_str.endswith(os.sep) else parent_str + os.sep
    target_str = os.path.normpath(os.path.join(parent_str, fname))
    if not target_str.startswith(prefix):
        return False, "", f"Target file escaped allowed directory: {fname!r}"
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return False, "", f"Could not create target directory {parent}: {e}"
    return True, target_str, None


def substitute_locator(
    locator: Mapping[str, Any] | None,
    context: Mapping[str, Any],
    substitute_fn: Callable[[str, Mapping[str, Any]], str],
) -> dict[str, Any]:
    """Substitutes `{placeholders}` inside locator text fields without mutating the input."""
    if not isinstance(locator, Mapping):
        return {}
    out = dict(locator)
    for key in ("prompt", "value", "target", "name", "question", "automation_id"):
        if isinstance(out.get(key), str):
            out[key] = substitute_fn(out[key], context)
    return out


class ComputerUseSession:
    """Owns one `ScreenSession` + `UnifiedGrounder` for a top-level skill run."""

    def __init__(self, vision_extractor: Any = None) -> None:
        self.screen = ScreenSession()
        self.grounder = UnifiedGrounder(session=self.screen, vision_extractor=vision_extractor)

    @property
    def vision_extractor(self) -> Any:
        return self.grounder.vision_extractor

    @vision_extractor.setter
    def vision_extractor(self, value: Any) -> None:
        self.grounder.vision_extractor = value

    def focus_window(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        default_target_window: str | None,
        launch_skill_id: str,
        executable_path: str,
        default_maximize: bool,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
        execute_skill_fn: Callable[..., bool],
        is_cancelled_fn: Callable[[], bool],
    ) -> bool:
        win_pattern = substitute_fn(str(step.get("window_title") or default_target_window or ""), context)
        ready = ensure_window_ready(
            win_pattern=win_pattern,
            context=context,
            launch_skill_id=str(step.get("launch_skill_id") or launch_skill_id or ""),
            exe_path=str(step.get("executable_path") or executable_path or ""),
            maximize=bool(step.get("maximize_window", default_maximize)),
            execute_skill_fn=execute_skill_fn,
            is_cancelled_fn=is_cancelled_fn,
        )
        if ready and win_pattern:
            self.screen.observe(win_pattern, diff_against_previous=False)
        return ready

    def click(
        self,
        step: Mapping[str, Any],
        step_id: str,
        action_type: str,
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
        wait_for_queue_fn: Callable[..., bool],
        sleep_fn: Callable[[float], bool],
    ) -> ActionOutcome:
        locator = substitute_locator(step.get("locator"), context, substitute_fn)
        win = substitute_fn(str(step.get("window_title") or target_window or ""), context)
        max_retries = max(int(step.get("max_retries", 3)), 1)
        retry_delay_s = float(step.get("retry_delay_s", 0.35))
        prefer_diff = bool(step.get("prefer_diff", False))
        verify_change = bool(step.get("verify_change", False))

        if win:
            ok, focus_err = verify_and_ensure_focus(win)
            if not ok:
                msg = f"Mouse click aborted by Focus Guard: {focus_err}"
                save_failure_screenshot(step_id, msg, win)
                return ActionOutcome(success=False, error=msg)

        last_diff: DiffResult | None = None
        last_match = None
        for attempt in range(1, max_retries + 1):
            if not wait_for_queue_fn():
                return ActionOutcome(success=False, error="Cancelled by queue")

            before_frame = capture_window(win) if verify_change else None
            match = self.grounder.locate(locator, window_title=win, prefer_diff=prefer_diff, reuse_frame=before_frame)
            if match is None:
                if attempt < max_retries and not sleep_fn(retry_delay_s):
                    return ActionOutcome(success=False, error="Cancelled by queue")
                continue

            last_match = match
            with input_shield():
                if action_type == "DOUBLE_CLICK":
                    send_double_click(match.x, match.y)
                elif action_type == "RIGHT_CLICK":
                    send_click(match.x, match.y, button="right")
                else:
                    send_click(match.x, match.y)

            if not verify_change:
                return ActionOutcome(success=True, match=match)

            if not sleep_fn(float(step.get("verify_delay_s", 0.25))):
                return ActionOutcome(success=False, error="Cancelled by queue")
            _, diff_res = self.screen.observe(win, baseline=before_frame)
            last_diff = diff_res
            if diff_res is not None and diff_res.has_change:
                return ActionOutcome(success=True, changed=True, diff_result=diff_res, match=match)
            if attempt < max_retries:
                if not sleep_fn(retry_delay_s):
                    return ActionOutcome(success=False, error="Cancelled by queue")
                continue
            return ActionOutcome(
                success=False,
                changed=False,
                diff_result=diff_res,
                match=match,
                error=f"Click at ({match.x}, {match.y}) produced no visible screen change.",
            )

        err_msg = f"Target element not found for {action_type}: {locator}"
        save_failure_screenshot(step_id, str(step.get("description") or ""), win)
        return ActionOutcome(success=False, diff_result=last_diff, match=last_match, error=err_msg)

    def scroll(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
    ) -> ActionOutcome:
        win = substitute_fn(str(step.get("window_title") or target_window or ""), context)
        if win:
            ok, focus_err = verify_and_ensure_focus(win)
            if not ok:
                return ActionOutcome(success=False, error=f"Scroll aborted by Focus Guard: {focus_err}")

        direction = str(step.get("direction") or "down").strip().lower()
        clicks = max(1, int(step.get("clicks", 3)))
        if "delta" in step and step["delta"] is not None:
            delta = int(step["delta"])
        else:
            delta = (120 * clicks) if direction == "up" else (-120 * clicks)

        locator = substitute_locator(step.get("locator"), context, substitute_fn)
        frame = capture_window(win)
        if locator:
            match = self.grounder.locate(locator, window_title=win, reuse_frame=frame)
            if match is None:
                return ActionOutcome(success=False, error=f"Scroll target not found: {locator}")
            tx, ty = match.x, match.y
        elif frame is not None:
            tx, ty = frame.screen_rect.center
        else:
            return ActionOutcome(success=False, error="No target window frame available for SCROLL.")

        with input_shield():
            sent = send_scroll(tx, ty, delta=delta)
        return ActionOutcome(success=sent or sys.platform != "win32", error="" if sent else "SendInput scroll failed")

    def type_text(
        self,
        step: Mapping[str, Any],
        step_id: str,
        action_type: str,
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
    ) -> ActionOutcome:
        raw_text = str(step.get("text") or step.get("content") or "")
        text_to_type = substitute_fn(raw_text, context)
        if "{" in raw_text and not text_to_type.strip():
            return ActionOutcome(success=False, error=f"Placeholder in {raw_text!r} resolved to empty string.")

        win = substitute_fn(str(step.get("window_title") or target_window or ""), context).strip()
        if win:
            ok, focus_err = verify_and_ensure_focus(win)
            if not ok:
                err_msg = f"Type text aborted by Focus Guard: {focus_err}"
                save_failure_screenshot(step_id, err_msg, win)
                return ActionOutcome(success=False, error=err_msg)

        press_enter = bool(step.get("press_enter", False))
        use_clipboard = bool(
            step.get("use_clipboard", False)
            or action_type == "PASTE_CLIPBOARD"
            or ("\\" in text_to_type or "/" in text_to_type or len(text_to_type) > 15)
        )
        is_secret = bool(step.get("is_secret", False)) or is_sensitive_credential_text(
            raw_text, str(step.get("description") or "")
        )
        if is_secret:
            logger.info("  [Action %s] %s: [PROTECTED SENSITIVE CREDENTIAL MASKED]", step_id, action_type)
            use_clipboard = False

        with input_shield():
            if use_clipboard and sys.platform == "win32":
                paste_text_via_clipboard(text_to_type, press_enter=press_enter)
            else:
                type_unicode_text(text_to_type, press_enter=press_enter)
        return ActionOutcome(success=True)

    def type_file_path(
        self,
        step: Mapping[str, Any],
        step_id: str,
        context: Mapping[str, Any],
        target_window: str | None,
        rdp_prefix: str,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
    ) -> ActionOutcome:
        raw_path = str(step.get("file_path", context.get("document_fullpath", "") or ""))
        sub_path = substitute_fn(raw_path, context).strip()
        if not sub_path:
            return ActionOutcome(success=False, error="Target file path is empty or unresolved.")

        mode = str(step.get("mode") or "").lower()
        action_type = str(step.get("action_type") or "").upper()
        must_exist = bool(step.get("must_exist", True))
        if mode == "save" or action_type in ("SAVE_FILE_PATH", "TYPE_SAVE_PATH"):
            must_exist = False

        is_valid, resolved_str, err_msg = validate_target_file_path(sub_path, must_exist=must_exist)
        if not is_valid:
            msg = err_msg or "Path validation failed"
            save_failure_screenshot(step_id, msg, target_window)
            return ActionOutcome(success=False, error=msg)

        final_path = resolved_str
        if rdp_prefix and re.match(r"^[a-zA-Z]:", final_path):
            final_path = f"{rdp_prefix.rstrip(chr(92) + '/')}\\{final_path[0].upper()}{final_path[2:]}"

        win = substitute_fn(str(step.get("window_title") or target_window or ""), context).strip()
        if win:
            ok, focus_err = verify_and_ensure_focus(win)
            if not ok:
                msg = f"Type file path aborted by Focus Guard: {focus_err}"
                save_failure_screenshot(step_id, msg, win)
                return ActionOutcome(success=False, error=msg)

        with input_shield():
            paste_text_via_clipboard(final_path, press_enter=bool(step.get("press_enter", True)))
        return ActionOutcome(success=True)

    def hotkey(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
    ) -> ActionOutcome:
        keys = step.get("keys", [])
        if not keys:
            return ActionOutcome(success=True)
        win = substitute_fn(str(step.get("window_title") or target_window or ""), context).strip()
        if win:
            ok, focus_err = verify_and_ensure_focus(win)
            if not ok:
                return ActionOutcome(success=False, error=f"Hotkey aborted by Focus Guard: {focus_err}")
        if sys.platform == "win32":
            with input_shield():
                send_hotkey(keys)
        return ActionOutcome(success=True)

    def wait_for_element(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
        wait_for_queue_fn: Callable[..., bool],
        sleep_fn: Callable[[float], bool],
    ) -> bool:
        locator = substitute_locator(step.get("locator"), context, substitute_fn)
        win = substitute_fn(str(step.get("window_title") or target_window or ""), context)
        timeout_s = float(step.get("timeout_s", step.get("duration_s", 5.0)))
        poll_s = float(step.get("poll_interval_s", 0.25))
        deadline = time.monotonic() + max(timeout_s, 0.0)
        prev_fp: int | None = None

        while True:
            if not wait_for_queue_fn():
                return False
            frame = capture_window(win)
            if frame is not None and frame.fingerprint != prev_fp:
                prev_fp = frame.fingerprint
                if self.grounder.locate(locator, window_title=win, reuse_frame=frame) is not None:
                    return True
            elif frame is None and prev_fp is None:
                # Allow mocked locate/UIA tests where capture_window returns None
                if self.grounder.locate(locator, window_title=win) is not None:
                    return True
            if time.monotonic() >= deadline:
                return False
            if not sleep_fn(poll_s):
                return False

    def wait_for_change(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
        wait_for_queue_fn: Callable[..., bool],
        sleep_fn: Callable[[float], bool],
    ) -> ActionOutcome:
        win = substitute_fn(str(step.get("window_title") or target_window or ""), context)
        timeout_s = float(step.get("timeout_s", 10.0))
        poll_s = float(step.get("poll_interval_s", 0.2))
        question = substitute_fn(str(step.get("question") or step.get("prompt") or ""), context).strip()
        threshold = int(step.get("pixel_threshold", 18))

        if question and self.vision_extractor is None:
            return ActionOutcome(
                success=False,
                error="WAIT_FOR_CHANGE with a question requires a configured vision_extractor.",
            )

        baseline = self.screen.last_frame if step.get("use_last_frame", False) else capture_window(win)
        if baseline is None:
            return ActionOutcome(success=False, error=f"Could not capture baseline frame for window '{win}'.")

        deadline = time.monotonic() + max(timeout_s, 0.0)
        last_diff: DiffResult | None = None
        while time.monotonic() <= deadline:
            if not wait_for_queue_fn():
                return ActionOutcome(success=False, error="Cancelled by queue")
            if not sleep_fn(poll_s):
                return ActionOutcome(success=False, error="Cancelled by queue")
            curr, diff = self.screen.observe(win, baseline=baseline, pixel_threshold=threshold)
            last_diff = diff
            if curr is None or diff is None or not diff.has_change:
                continue
            if not question:
                return ActionOutcome(success=True, changed=True, diff_result=diff)
            ok, summary = evaluate_diff_with_vlm(curr, diff, question, self.vision_extractor)
            if ok:
                return ActionOutcome(success=True, changed=True, diff_result=diff)
            logger.debug("[ComputerUse] Diff changed but VLM did not match (%s); continuing wait.", summary)

        return ActionOutcome(success=False, changed=False, diff_result=last_diff, error="WAIT_FOR_CHANGE timed out.")

    def wait_for_stable(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
        wait_for_queue_fn: Callable[..., bool],
        sleep_fn: Callable[[float], bool],
    ) -> ActionOutcome:
        win = substitute_fn(str(step.get("window_title") or target_window or ""), context)
        timeout_s = float(step.get("timeout_s", 10.0))
        stable_s = float(step.get("stable_ms", 600)) / 1000.0
        poll_s = float(step.get("poll_interval_s", 0.15))
        threshold = int(step.get("pixel_threshold", 18))

        prev = capture_window(win)
        if prev is None:
            return ActionOutcome(success=False, error=f"Could not capture frame for WAIT_FOR_STABLE ('{win}').")

        start = time.monotonic()
        stable_since = start
        while (time.monotonic() - start) <= timeout_s:
            if not wait_for_queue_fn():
                return ActionOutcome(success=False, error="Cancelled by queue")
            if not sleep_fn(poll_s):
                return ActionOutcome(success=False, error="Cancelled by queue")
            curr = capture_window(win)
            if curr is None:
                continue
            diff = compute_frame_diff(prev.image, curr.image, pixel_threshold=threshold)
            self.screen.last_frame = curr
            self.screen.last_diff = diff
            if diff.has_change:
                stable_since = time.monotonic()
            elif (time.monotonic() - stable_since) >= stable_s:
                return ActionOutcome(success=True, changed=False, diff_result=diff)
            prev = curr

        return ActionOutcome(success=False, changed=True, error="WAIT_FOR_STABLE timed out (UI still changing).")

    def verify_screen(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
    ) -> tuple[bool, str]:
        win = substitute_fn(str(step.get("window_title") or target_window or ""), context)
        question = substitute_fn(str(step.get("question") or ""), context).strip()
        mode = str(step.get("mode") or "").strip().lower()

        if (question or mode == "diff_vlm") and self.vision_extractor is not None:
            frame = capture_window(win)
            if frame is None:
                return False, "Could not capture window frame for diff verification"
            diff = self.screen.last_diff or compute_frame_diff(
                self.screen.last_frame.image if self.screen.last_frame else None, frame.image
            )
            return evaluate_diff_with_vlm(frame, diff, question or str(step.get("description") or ""), self.vision_extractor)

        locator = substitute_locator(step.get("locator"), context, substitute_fn)
        match = self.grounder.locate(locator, window_title=win, prefer_diff=bool(step.get("prefer_diff", False)))
        return (match is not None, match.label if match else "")

    def extract_ui_text(
        self,
        step: Mapping[str, Any],
        context: Mapping[str, Any],
        default_target_window: str | None,
        substitute_fn: Callable[[str, Mapping[str, Any]], str],
    ) -> tuple[str, str, str]:
        locator = substitute_locator(step.get("locator"), context, substitute_fn)
        win = substitute_fn(str(step.get("window_title") or default_target_window or ""), context)
        var_name = (
            str(step.get("extract_to_var") or step.get("variable") or step.get("var") or "extracted_ui_text")
            .strip()
            .strip("{}")
        )
        provider = str(step.get("provider") or "auto").lower()
        text = ""
        if provider in ("uia", "auto") and UIALocator.is_available() and locator:
            text = UIALocator.get_element_text(locator, win)
        if not text and provider in ("vision", "auto", "ocr"):
            frame = capture_window(win)
            if frame is not None:
                raw_region = locator.get("region") or locator.get("bbox")
                crop_rect = None
                if isinstance(raw_region, (list, tuple)) and len(raw_region) == 4:
                    rx, ry, rw, rh = (int(v) for v in raw_region)
                    crop_rect = Rect(rx, ry, rx + rw, ry + rh)
                boxes = self.screen.get_ocr_boxes(frame, crop_rect=crop_rect)
                text = " ".join(b.text for b in boxes if b.text.strip()).strip()
        return var_name, text, win
