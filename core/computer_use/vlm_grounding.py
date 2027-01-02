"""Qwen3-VL native `[0, 1000]` grounding, zoom refinement, and diff-only evaluation (Layer 0)."""

from __future__ import annotations

import base64
import json
import logging
import math
import re
from collections.abc import Mapping
from io import BytesIO
from typing import Any

from PIL import Image

from core.computer_use.diff import prepare_vlm_crop
from core.computer_use.models import CapturedFrame, DiffResult, GroundingMatch, Rect

logger = logging.getLogger(__name__)

# Flat GBNF-safe JSON schemas (no anyOf/oneOf/nullable arrays)
GROUNDING_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "x": {"type": "integer"},
        "y": {"type": "integer"},
        "x1": {"type": "integer"},
        "y1": {"type": "integer"},
        "x2": {"type": "integer"},
        "y2": {"type": "integer"},
        "reason": {"type": "string"},
    },
    "required": ["found", "x", "y", "x1", "y1", "x2", "y2", "reason"],
    "additionalProperties": False,
}

DIFF_EVAL_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "matches": {"type": "boolean"},
        "summary": {"type": "string"},
    },
    "required": ["matches", "summary"],
    "additionalProperties": False,
}


def _encode_jpeg_b64(img: Image.Image, quality: int = 85) -> str:
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    buf = BytesIO()
    rgb.save(buf, format="JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def _clamp_1000(value: float) -> float:
    return max(0.0, min(1000.0, float(value)))


def _strip_wrapping(raw_text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()
    if "```" in text:
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text, flags=re.MULTILINE)
        text = re.sub(r"\n?```$", "", text, flags=re.MULTILINE).strip()
    return text


def _parse_json_any(raw: str | Mapping[str, Any] | list[Any]) -> Any:
    if isinstance(raw, (Mapping, list)):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = _strip_wrapping(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    first_obj = cleaned.find("{")
    last_obj = cleaned.rfind("}")
    if first_obj != -1 and last_obj > first_obj:
        try:
            return json.loads(cleaned[first_obj : last_obj + 1])
        except json.JSONDecodeError:
            pass
    first_arr = cleaned.find("[")
    last_arr = cleaned.rfind("]")
    if first_arr != -1 and last_arr > first_arr:
        try:
            return json.loads(cleaned[first_arr : last_arr + 1])
        except json.JSONDecodeError:
            pass
    return None


def _to_number(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
        return num if math.isfinite(num) else None
    if isinstance(val, str):
        try:
            num = float(val.strip())
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def parse_vlm_grounding_response(
    raw: str | Mapping[str, Any] | list[Any],
) -> tuple[bool, tuple[float, float] | None, tuple[float, float, float, float] | None, str]:
    """Parses flat JSON or native Qwen3-VL `point_2d`/`bbox_2d` arrays in `[0, 1000]` space."""
    parsed = _parse_json_any(raw)
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], Mapping):
        parsed = parsed[0]
    if not isinstance(parsed, Mapping):
        return False, None, None, ""

    reason = str(parsed.get("reason") or parsed.get("label") or "").strip()
    found_val = parsed.get("found")
    if found_val is False:
        return False, None, None, reason

    point: tuple[float, float] | None = None
    bbox: tuple[float, float, float, float] | None = None

    # 1. Native Qwen3-VL array keys
    raw_pt = parsed.get("point_2d")
    if isinstance(raw_pt, (list, tuple)) and len(raw_pt) >= 2:
        px, py = _to_number(raw_pt[0]), _to_number(raw_pt[1])
        if px is not None and py is not None:
            point = (_clamp_1000(px), _clamp_1000(py))

    raw_bb = parsed.get("bbox_2d")
    if isinstance(raw_bb, (list, tuple)) and len(raw_bb) >= 4:
        coords = [_to_number(raw_bb[i]) for i in range(4)]
        if all(c is not None for c in coords):
            x1, y1, x2, y2 = (_clamp_1000(c) for c in coords if c is not None)
            if x2 > x1 and y2 > y1:
                bbox = (x1, y1, x2, y2)

    # 2. Flat schema integers
    if point is None:
        fx, fy = _to_number(parsed.get("x")), _to_number(parsed.get("y"))
        if fx is not None and fy is not None:
            point = (_clamp_1000(fx), _clamp_1000(fy))

    if bbox is None:
        flat_vals = [_to_number(parsed.get(k)) for k in ("x1", "y1", "x2", "y2")]
        if all(v is not None for v in flat_vals):
            x1, y1, x2, y2 = (_clamp_1000(v) for v in flat_vals if v is not None)
            if x2 > x1 and y2 > y1:
                bbox = (x1, y1, x2, y2)

    if point is None and bbox is not None:
        point = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)

    if point is None:
        return False, None, bbox, reason

    # Guard against `found: true` with uninitialized zero bbox when not explicitly requested
    if found_val is None and point == (0.0, 0.0) and bbox is None:
        return False, None, None, reason

    return True, point, bbox, reason


def scale_normalized_point(x_1000: float, y_1000: float, source_rect: Rect) -> tuple[int, int]:
    """Maps normalized `[0, 1000]` coordinates linearly back to frame-local pixels inside `source_rect`."""
    lx = source_rect.left + int(round(_clamp_1000(x_1000) / 1000.0 * max(source_rect.width - 1, 0)))
    ly = source_rect.top + int(round(_clamp_1000(y_1000) / 1000.0 * max(source_rect.height - 1, 0)))
    return (lx, ly)


def scale_normalized_bbox(bbox_1000: tuple[float, float, float, float], source_rect: Rect) -> Rect:
    """Maps normalized `[0, 1000]` bbox linearly back to frame-local pixels inside `source_rect`."""
    x1, y1, x2, y2 = bbox_1000
    w = max(source_rect.width, 1)
    h = max(source_rect.height, 1)
    return Rect(
        source_rect.left + int(round(_clamp_1000(x1) / 1000.0 * w)),
        source_rect.top + int(round(_clamp_1000(y1) / 1000.0 * h)),
        source_rect.left + int(round(_clamp_1000(x2) / 1000.0 * w)),
        source_rect.top + int(round(_clamp_1000(y2) / 1000.0 * h)),
    ).clamp(source_rect)


def _call_vlm_json(vision_extractor: Any, payload: dict[str, Any]) -> Any:
    if hasattr(vision_extractor, "call_vision_api_json") and callable(vision_extractor.call_vision_api_json):
        return vision_extractor.call_vision_api_json(payload)
    if hasattr(vision_extractor, "call_vision_api") and callable(vision_extractor.call_vision_api):
        return vision_extractor.call_vision_api(payload)
    return None


def _run_single_grounding_pass(
    frame: CapturedFrame,
    target_prompt: str,
    vision_extractor: Any,
    crop_rect: Rect | None,
    max_dim: int,
) -> tuple[bool, tuple[int, int] | None, Rect | None, Rect, float, str]:
    crop_img, src_rect, scale = prepare_vlm_crop(frame, crop_rect, max_dim=max_dim)
    b64 = _encode_jpeg_b64(crop_img)
    prompt = (
        f"Locate the UI element matching: {target_prompt!r}.\n"
        "Return JSON with normalized integer coordinates in [0, 1000] relative to this image:\n"
        '{"found": true/false, "x": int, "y": int, "x1": int, "y1": int, "x2": int, "y2": int, "reason": str}\n'
        "If the element is not present, set found=false and all coordinates to 0."
    )
    payload: dict[str, Any] = {
        "messages": [
            {
                "role": "system",
                "content": "You are a precise GUI grounding model. Output ONLY valid JSON.",
            },
            {"role": "user", "content": prompt, "images": [b64]},
        ],
        "temperature": 0.0,
        "max_tokens": 256,
        "json_schema": GROUNDING_JSON_SCHEMA,
    }
    raw_resp = _call_vlm_json(vision_extractor, payload)
    found, point_1000, bbox_1000, reason = parse_vlm_grounding_response(raw_resp)
    if not found or point_1000 is None:
        return False, None, None, src_rect, scale, reason

    local_pt = scale_normalized_point(point_1000[0], point_1000[1], src_rect)
    local_box = scale_normalized_bbox(bbox_1000, src_rect) if bbox_1000 is not None else None
    return True, local_pt, local_box, src_rect, scale, reason


def build_zoom_rect(center_local: tuple[int, int], bounds: Rect, size: int = 448) -> Rect:
    """Builds a 28px-aligned `size x size` zoom rect centered on `center_local`, clamped to `bounds`."""
    half = size // 2
    cx, cy = center_local
    raw = Rect(cx - half, cy - half, cx + half, cy + half)
    return raw.pad_and_align(pad=0, align=28, bounds=bounds)


def ground_with_vlm(
    frame: CapturedFrame,
    target_prompt: str,
    vision_extractor: Any,
    *,
    crop_rect: Rect | None = None,
    max_dim: int = 1120,
    enable_zoom_refinement: bool = True,
    used_diff_crop: bool = False,
) -> GroundingMatch | None:
    """Locates a UI element using Qwen3-VL native `[0, 1000]` grounding (max 1 image per call)."""
    if not vision_extractor or not target_prompt.strip():
        return None

    found, local_pt, local_box, src_rect, scale, reason = _run_single_grounding_pass(
        frame, target_prompt, vision_extractor, crop_rect, max_dim
    )
    if not found or local_pt is None:
        return None

    # Coarse-to-fine zoom refinement when downscaled and predicted element is small
    is_small = local_box is not None and (
        local_box.width < src_rect.width * 0.12 and local_box.height < src_rect.height * 0.12
    )
    if enable_zoom_refinement and scale < 0.85 and is_small:
        zoom_rect = build_zoom_rect(local_pt, frame.bounds, size=448)
        z_found, z_pt, z_box, _, _, z_reason = _run_single_grounding_pass(
            frame, target_prompt, vision_extractor, zoom_rect, max_dim=448
        )
        if z_found and z_pt is not None:
            local_pt = z_pt
            local_box = z_box or local_box
            reason = z_reason or reason

    sx, sy = frame.to_screen_coords(local_pt[0], local_pt[1])
    screen_box = local_box.translate(frame.origin_x, frame.origin_y) if local_box is not None else None
    return GroundingMatch(
        x=sx,
        y=sy,
        rect=screen_box,
        tier="vlm_diff" if used_diff_crop else "vlm",
        confidence=0.85 if used_diff_crop else 0.8,
        label=reason or target_prompt,
        used_diff_crop=used_diff_crop,
    )


def evaluate_diff_with_vlm(
    frame: CapturedFrame,
    diff_result: DiffResult,
    question: str,
    vision_extractor: Any,
    *,
    max_dim: int = 1120,
) -> tuple[bool, str]:
    """Evaluates whether the changed UI region satisfies `question` using at most 1 image."""
    if not vision_extractor or not question.strip():
        return False, "No vision extractor or question provided"
    if not diff_result.has_change:
        return False, "No screen change detected"

    region = None if diff_result.is_full_change else diff_result.merged_rect
    crop_img, _, _ = prepare_vlm_crop(frame, region, max_dim=max_dim)
    b64 = _encode_jpeg_b64(crop_img)
    scope_hint = "the updated window" if region is None else "only the changed region of the window"
    prompt = (
        f"This image shows {scope_hint}.\n"
        f"Question: {question}\n"
        'Reply strictly as JSON: {"matches": true/false, "summary": "brief reason"}.'
    )
    payload: dict[str, Any] = {
        "messages": [
            {"role": "system", "content": "You verify UI state changes concisely. Output ONLY valid JSON."},
            {"role": "user", "content": prompt, "images": [b64]},
        ],
        "temperature": 0.0,
        "max_tokens": 128,
        "json_schema": DIFF_EVAL_JSON_SCHEMA,
    }
    parsed = _parse_json_any(_call_vlm_json(vision_extractor, payload))
    if isinstance(parsed, Mapping):
        matches = bool(parsed.get("matches", False))
        summary = str(parsed.get("summary") or "").strip()
        return matches, summary
    return False, "Unparseable VLM diff response"
