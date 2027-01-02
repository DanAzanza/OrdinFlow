"""Perceptual dirty-region screenshot diffing and 28px-aligned VLM crop helpers (Layer 0)."""

from __future__ import annotations

import zlib
from typing import Any

import numpy as np
from PIL import Image

from core.computer_use.models import CapturedFrame, DiffRegion, DiffResult, Rect

try:
    import cv2  # type: ignore[import-untyped]
except ImportError:
    cv2 = None  # type: ignore[assignment]

_NO_CHANGE = DiffResult(
    has_change=False,
    is_full_change=False,
    total_change_ratio=0.0,
    regions=(),
    merged_rect=None,
)


def _to_gray_array(img: Image.Image) -> np.ndarray:
    """Converts a PIL image to a contiguous uint8 grayscale NumPy array."""
    return np.asarray(img.convert("L"), dtype=np.uint8)


def compute_frame_fingerprint(img: Image.Image) -> int:
    """Computes an exact full-resolution grayscale CRC32 fingerprint (zero lossy collisions)."""
    gray = _to_gray_array(img)
    return zlib.crc32(gray.tobytes()) & 0xFFFFFFFF


def _morph_open_3x3(binary: np.ndarray) -> np.ndarray:
    """3x3 morphological OPEN (erode -> dilate) to erase 1-2px blinking cursors and RDP jitter."""
    if cv2 is not None:
        kernel = np.ones((3, 3), dtype=np.uint8)
        return cv2.morphologyEx(binary, cv2.MORPH_OPEN, kernel)

    # Pure NumPy 3x3 erosion followed by 3x3 dilation
    h, w = binary.shape
    if h < 3 or w < 3:
        return np.zeros_like(binary)

    eroded = np.zeros_like(binary)
    win_e = (
        binary[0 : h - 2, 0 : w - 2]
        & binary[0 : h - 2, 1 : w - 1]
        & binary[0 : h - 2, 2:w]
        & binary[1 : h - 1, 0 : w - 2]
        & binary[1 : h - 1, 1 : w - 1]
        & binary[1 : h - 1, 2:w]
        & binary[2:h, 0 : w - 2]
        & binary[2:h, 1 : w - 1]
        & binary[2:h, 2:w]
    )
    eroded[1 : h - 1, 1 : w - 1] = win_e

    opened = np.zeros_like(binary)
    win_d = (
        eroded[0 : h - 2, 0 : w - 2]
        | eroded[0 : h - 2, 1 : w - 1]
        | eroded[0 : h - 2, 2:w]
        | eroded[1 : h - 1, 0 : w - 2]
        | eroded[1 : h - 1, 1 : w - 1]
        | eroded[1 : h - 1, 2:w]
        | eroded[2:h, 0 : w - 2]
        | eroded[2:h, 1 : w - 1]
        | eroded[2:h, 2:w]
    )
    opened[1 : h - 1, 1 : w - 1] = win_d
    return opened


def _extract_raw_boxes(mask: np.ndarray, merge_gap: int) -> list[Rect]:
    """Dilates cleaned change mask and extracts axis-aligned bounding boxes."""
    h, w = mask.shape
    if cv2 is not None:
        k_size = max(3, int(merge_gap) | 1)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k_size, k_size))
        dilated = cv2.dilate(mask, kernel, iterations=1)
        contours, _ = cv2.findContours(dilated, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes: list[Rect] = []
        for cnt in contours:
            x, y, bw, bh = cv2.boundingRect(cnt)
            boxes.append(Rect(int(x), int(y), int(min(w, x + bw)), int(min(h, y + bh))))
        return boxes

    # Fallback without OpenCV: compute tight bounding box of non-zero pixels
    ys, xs = np.nonzero(mask)
    if xs.size == 0:
        return []
    return [Rect(int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)]


def _merge_overlapping_rects(rects: list[Rect], gap: int = 0) -> list[Rect]:
    """Iteratively merges intersecting or nearby rectangles."""
    pending = [r for r in rects if not r.is_empty()]
    changed = True
    while changed:
        changed = False
        result: list[Rect] = []
        while pending:
            cur = pending.pop(0)
            merged_any = False
            for idx, existing in enumerate(result):
                if cur.intersects(existing, gap=gap):
                    result[idx] = existing.union(cur)
                    merged_any = True
                    changed = True
                    break
            if not merged_any:
                result.append(cur)
        pending = result
    return pending


def compute_frame_diff(
    prev_img: Image.Image | None,
    curr_img: Image.Image,
    *,
    pixel_threshold: int = 18,
    min_w: int = 12,
    min_h: int = 10,
    min_area: int = 200,
    merge_gap: int = 24,
    full_change_ratio: float = 0.65,
    patch_align: int = 28,
    pad: int = 28,
) -> DiffResult:
    """Computes localized dirty regions between two frames while ignoring blinking carets."""
    bounds = Rect(0, 0, curr_img.width, curr_img.height)
    if prev_img is None or prev_img.size != curr_img.size:
        return DiffResult(
            has_change=True,
            is_full_change=True,
            total_change_ratio=1.0,
            regions=(),
            merged_rect=bounds,
        )

    prev_gray = _to_gray_array(prev_img)
    curr_gray = _to_gray_array(curr_img)
    if np.array_equal(prev_gray, curr_gray):
        return _NO_CHANGE

    if cv2 is not None:
        abs_diff = cv2.absdiff(prev_gray, curr_gray)
    else:
        abs_diff = np.abs(curr_gray.astype(np.int16) - prev_gray.astype(np.int16)).astype(np.uint8)

    raw_mask = np.where(abs_diff >= pixel_threshold, 255, 0).astype(np.uint8)
    clean_mask = _morph_open_3x3(raw_mask)

    changed_total = int(np.count_nonzero(clean_mask))
    if changed_total == 0:
        return _NO_CHANGE

    raw_boxes = _extract_raw_boxes(clean_mask, merge_gap=merge_gap)
    filtered_boxes = [
        b for b in raw_boxes if b.width >= min_w and b.height >= min_h and b.area >= min_area
    ]
    if not filtered_boxes:
        return _NO_CHANGE

    padded = [b.pad_and_align(pad=pad, align=patch_align, bounds=bounds) for b in filtered_boxes]
    merged_rects = _merge_overlapping_rects(padded, gap=0)

    total_pixels = max(1, curr_img.width * curr_img.height)
    regions: list[DiffRegion] = []
    for rect in merged_rects:
        sub = clean_mask[rect.top : rect.bottom, rect.left : rect.right]
        sub_changed = int(np.count_nonzero(sub))
        if sub_changed == 0:
            continue
        ratio = sub_changed / max(1, rect.area)
        regions.append(DiffRegion(rect=rect, changed_pixels=sub_changed, change_ratio=ratio))

    if not regions:
        return _NO_CHANGE

    regions.sort(key=lambda r: r.changed_pixels, reverse=True)
    merged_rect = regions[0].rect
    for reg in regions[1:]:
        merged_rect = merged_rect.union(reg.rect)
    merged_rect = merged_rect.pad_and_align(pad=0, align=patch_align, bounds=bounds)

    total_ratio = changed_total / total_pixels
    is_full = total_ratio >= full_change_ratio
    return DiffResult(
        has_change=True,
        is_full_change=is_full,
        total_change_ratio=total_ratio,
        regions=tuple(regions),
        merged_rect=bounds if is_full else merged_rect,
    )


def _align_dim(val: int, align: int) -> int:
    if align <= 1:
        return max(1, val)
    return max(align, (val // align) * align)


def prepare_vlm_crop(
    frame: CapturedFrame,
    region: Rect | None = None,
    *,
    max_dim: int = 1120,
    patch_align: int = 28,
) -> tuple[Image.Image, Rect, float]:
    """Crops and directly resizes (no letterbox padding) to 28px-aligned dims <= max_dim."""
    source = region.clamp(frame.bounds) if region is not None else frame.bounds
    if source.is_empty():
        source = frame.bounds

    cropped = frame.image.crop(source.as_tuple())
    if cropped.mode != "RGB":
        cropped = cropped.convert("RGB")

    src_w, src_h = cropped.size
    scale = min(1.0, max_dim / max(src_w, src_h, 1))
    target_w = _align_dim(int(round(src_w * scale)), patch_align)
    target_h = _align_dim(int(round(src_h * scale)), patch_align)
    if target_w > max_dim:
        target_w = _align_dim(max_dim, patch_align)
    if target_h > max_dim:
        target_h = _align_dim(max_dim, patch_align)

    if (target_w, target_h) == (src_w, src_h):
        return cropped, source, 1.0

    resample: Any = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS  # type: ignore[attr-defined]
    resized = cropped.resize((target_w, target_h), resample)
    eff_scale = min(target_w / max(src_w, 1), target_h / max(src_h, 1))
    return resized, source, eff_scale
