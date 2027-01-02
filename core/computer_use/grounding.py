"""4-tier unified GUI grounder: UIA -> Diff-First Cached OCR -> Qwen3-VL `[0, 1000]` -> `rel_pos`."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from typing import Any

from core.computer_use.capture import ScreenSession, capture_window
from core.computer_use.models import CapturedFrame, GroundingMatch, OcrBox, Rect
from core.computer_use.uia import UIA_CONTROL_TYPES, UIALocator
from core.computer_use.vlm_grounding import ground_with_vlm

logger = logging.getLogger(__name__)

_MIN_DIFF_VLM_AREA = 10_000


def resolve_offset(locator: Mapping[str, Any]) -> tuple[int, int]:
    """Safely extracts integer `(offset_x, offset_y)` from locator dict."""
    raw = locator.get("offset")
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        return (0, 0)
    try:
        ox = int(raw[0])
    except (TypeError, ValueError):
        ox = 0
    try:
        oy = int(raw[1])
    except (TypeError, ValueError):
        oy = 0
    return (ox, oy)


def _match_ocr_boxes(
    boxes: list[OcrBox],
    search_term: str,
    *,
    allow_contains: bool,
) -> OcrBox | None:
    needle = search_term.strip().lower()
    if not needle or not boxes:
        return None
    # Pass 1: exact match
    for box in boxes:
        if box.text.strip().lower() == needle:
            return box
    if not allow_contains:
        return None
    # Pass 2: normalized/contains match
    for box in boxes:
        if needle in box.text.strip().lower():
            return box
    return None


def is_explicit_uia_locator(locator: Mapping[str, Any]) -> bool:
    auto_id = locator.get("automation_id") or locator.get("id")
    ctrl_type = str(locator.get("control_type") or "").strip().lower()
    loc_type = str(locator.get("type") or "").strip().lower()
    return bool(auto_id or (ctrl_type and ctrl_type in UIA_CONTROL_TYPES) or loc_type == "uia" or loc_type in UIA_CONTROL_TYPES)


def _has_uia_criteria(locator: Mapping[str, Any]) -> bool:
    return bool(
        locator.get("automation_id")
        or locator.get("id")
        or locator.get("name")
        or locator.get("title")
        or locator.get("control_type")
        or locator.get("class_name")
        or str(locator.get("type") or "").strip().lower() in UIA_CONTROL_TYPES
    )


class UnifiedGrounder:
    """Combines UIA, diff-first exact-cached RapidOCR, Qwen3-VL native grounding, and `rel_pos`."""

    def __init__(self, session: ScreenSession | None = None, vision_extractor: Any = None) -> None:
        self.session = session or ScreenSession()
        self.vision_extractor = vision_extractor

    def locate(
        self,
        locator: Mapping[str, Any],
        window_title: str | None = None,
        *,
        prefer_diff: bool = False,
        reuse_frame: CapturedFrame | None = None,
    ) -> GroundingMatch | None:
        if not isinstance(locator, Mapping) or not locator:
            return None

        loc_type = str(locator.get("type") or "auto").strip().lower()
        search_term = str(
            locator.get("prompt") or locator.get("value") or locator.get("target") or locator.get("name") or ""
        ).strip()
        off_x, off_y = resolve_offset(locator)

        # Tier 0: Native Windows UI Automation (auto-skipped for RDP/remote windows inside UIALocator)
        if (
            sys.platform == "win32"
            and loc_type in ("auto", "smart", "uia", *UIA_CONTROL_TYPES)
            and (_has_uia_criteria(locator) or is_explicit_uia_locator(locator))
            and window_title
        ):
            elem = UIALocator.find_element(locator, window_title=window_title, timeout_s=0.4)
            center = elem.get("center") if elem else None
            if center is not None:
                raw_rect = elem.get("rect") if elem else None
                box = (
                    Rect(raw_rect["left"], raw_rect["top"], raw_rect["right"], raw_rect["bottom"])
                    if isinstance(raw_rect, dict)
                    else None
                )
                return GroundingMatch(
                    x=int(center[0]) + off_x,
                    y=int(center[1]) + off_y,
                    rect=box,
                    tier="uia",
                    confidence=1.0,
                    label=str(elem.get("name") or elem.get("automation_id") or search_term) if elem else search_term,
                )

        if loc_type == "uia":
            return None

        frame = reuse_frame if reuse_frame is not None else capture_window(window_title)
        if frame is None:
            logger.warning("[Grounder] Could not capture frame for window %r.", window_title)
            return None

        last_diff = self.session.last_diff
        localized_dirty: Rect | None = None
        if prefer_diff and last_diff is not None and last_diff.has_change and not last_diff.is_full_change:
            localized_dirty = last_diff.merged_rect

        # Tier 1: Diff-First Cached RapidOCR
        if loc_type in ("auto", "smart", "ocr_exact", "ocr_contains", "ocr_text") and search_term:
            allow_contains = loc_type != "ocr_exact"
            if localized_dirty is not None:
                dirty_boxes = self.session.get_ocr_boxes(frame, crop_rect=localized_dirty)
                hit = _match_ocr_boxes(dirty_boxes, search_term, allow_contains=allow_contains)
                if hit is not None:
                    cx, cy = hit.rect.center
                    sx, sy = frame.to_screen_coords(cx, cy)
                    return GroundingMatch(
                        x=sx + off_x,
                        y=sy + off_y,
                        rect=hit.rect.translate(frame.origin_x, frame.origin_y),
                        tier="ocr_diff",
                        confidence=hit.confidence,
                        label=hit.text,
                        used_diff_crop=True,
                    )

            full_boxes = self.session.get_ocr_boxes(frame)
            hit = _match_ocr_boxes(full_boxes, search_term, allow_contains=allow_contains)
            if hit is not None:
                cx, cy = hit.rect.center
                sx, sy = frame.to_screen_coords(cx, cy)
                return GroundingMatch(
                    x=sx + off_x,
                    y=sy + off_y,
                    rect=hit.rect.translate(frame.origin_x, frame.origin_y),
                    tier="ocr",
                    confidence=hit.confidence,
                    label=hit.text,
                    used_diff_crop=False,
                )

        # Tier 2: Qwen3-VL Native [0, 1000] Grounding (diff-crop gated to avoid false positives)
        if loc_type in ("auto", "smart", "vlm", "som_vlm") and self.vision_extractor and search_term:
            if localized_dirty is not None and localized_dirty.area >= _MIN_DIFF_VLM_AREA:
                diff_match = ground_with_vlm(
                    frame,
                    search_term,
                    self.vision_extractor,
                    crop_rect=localized_dirty,
                    used_diff_crop=True,
                )
                if diff_match is not None:
                    return GroundingMatch(
                        x=diff_match.x + off_x,
                        y=diff_match.y + off_y,
                        rect=diff_match.rect,
                        tier=diff_match.tier,
                        confidence=diff_match.confidence,
                        label=diff_match.label,
                        used_diff_crop=True,
                    )

            full_match = ground_with_vlm(
                frame,
                search_term,
                self.vision_extractor,
                crop_rect=None,
                used_diff_crop=False,
            )
            if full_match is not None:
                return GroundingMatch(
                    x=full_match.x + off_x,
                    y=full_match.y + off_y,
                    rect=full_match.rect,
                    tier=full_match.tier,
                    confidence=full_match.confidence,
                    label=full_match.label,
                    used_diff_crop=False,
                )

        # Tier 3: Relative Window Anchor Fallback
        raw_rel = locator.get("rel_pos")
        allow_rel = bool(locator.get("allow_rel_fallback", True))
        if (loc_type == "rel_pos" or allow_rel) and isinstance(raw_rel, (list, tuple)) and len(raw_rel) >= 2:
            try:
                rx = max(0.0, min(1.0, float(raw_rel[0])))
                ry = max(0.0, min(1.0, float(raw_rel[1])))
                lx = int(round(rx * max(frame.width - 1, 0)))
                ly = int(round(ry * max(frame.height - 1, 0)))
                sx, sy = frame.to_screen_coords(lx, ly)
                return GroundingMatch(
                    x=sx + off_x,
                    y=sy + off_y,
                    rect=None,
                    tier="rel_pos",
                    confidence=0.4,
                    label=search_term or "rel_pos",
                )
            except (TypeError, ValueError):
                pass

        logger.warning("[Grounder] Locator could not be resolved: %s", locator)
        return None
