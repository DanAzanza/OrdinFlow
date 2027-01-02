"""Clean-slate layered Computer-Use package for OrdinFlow."""

from core.computer_use.capture import ScreenSession, capture_rect, capture_window
from core.computer_use.diff import compute_frame_diff, compute_frame_fingerprint, prepare_vlm_crop
from core.computer_use.grounding import UnifiedGrounder
from core.computer_use.input import (
    input_shield,
    normalize_virtual_coords,
    paste_text_via_clipboard,
    send_click,
    send_double_click,
    send_hotkey,
    send_scroll,
    set_block_input,
    type_unicode_text,
)
from core.computer_use.models import (
    ActionOutcome,
    CapturedFrame,
    DiffRegion,
    DiffResult,
    GroundingMatch,
    OcrBox,
    Rect,
)
from core.computer_use.recorder import SkillRecorder, build_recorded_locator
from core.computer_use.session import ComputerUseSession, resolve_failure_policy, validate_target_file_path
from core.computer_use.uia import UIALocator
from core.computer_use.vlm_grounding import (
    evaluate_diff_with_vlm,
    ground_with_vlm,
    parse_vlm_grounding_response,
    scale_normalized_bbox,
    scale_normalized_point,
)
from core.computer_use.window import (
    find_window_hwnd,
    get_active_window_title,
    get_foreground_hwnd,
    get_window_rect,
    is_rdp_or_remote_window,
    prune_failure_screenshots,
    save_failure_screenshot,
    verify_and_ensure_focus,
)

__all__ = [
    "ActionOutcome",
    "CapturedFrame",
    "ComputerUseSession",
    "DiffRegion",
    "DiffResult",
    "GroundingMatch",
    "OcrBox",
    "Rect",
    "ScreenSession",
    "SkillRecorder",
    "UIALocator",
    "UnifiedGrounder",
    "build_recorded_locator",
    "capture_rect",
    "capture_window",
    "compute_frame_diff",
    "compute_frame_fingerprint",
    "evaluate_diff_with_vlm",
    "find_window_hwnd",
    "get_active_window_title",
    "get_foreground_hwnd",
    "get_window_rect",
    "ground_with_vlm",
    "input_shield",
    "is_rdp_or_remote_window",
    "normalize_virtual_coords",
    "parse_vlm_grounding_response",
    "paste_text_via_clipboard",
    "prepare_vlm_crop",
    "prune_failure_screenshots",
    "resolve_failure_policy",
    "save_failure_screenshot",
    "scale_normalized_bbox",
    "scale_normalized_point",
    "send_click",
    "send_double_click",
    "send_hotkey",
    "send_scroll",
    "set_block_input",
    "type_unicode_text",
    "validate_target_file_path",
    "verify_and_ensure_focus",
]
