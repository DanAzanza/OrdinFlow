"""Window-scoped GDI `GetDIBits` screenshot capture and stateful `ScreenSession` (Layer 1)."""

from __future__ import annotations

import ctypes
import logging
import sys
import time
from collections import OrderedDict
from typing import Any

import numpy as np
from PIL import Image, ImageGrab

from core.computer_use.diff import compute_frame_diff, compute_frame_fingerprint
from core.computer_use.models import CapturedFrame, DiffResult, OcrBox, Rect
from core.computer_use.window import (
    find_window_hwnd,
    get_foreground_hwnd,
    get_virtual_screen_rect,
    get_window_rect,
    is_rdp_or_remote_window,
    is_target_or_child_active,
)
from core.utils import init_windows_dpi_awareness

logger = logging.getLogger(__name__)

_OCR_CACHE_LIMIT = 8

if sys.platform == "win32":
    from ctypes import wintypes

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", _BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    try:
        _user32 = ctypes.windll.user32
        _gdi32 = ctypes.windll.gdi32
        _user32.GetDC.argtypes = [wintypes.HWND]
        _user32.GetDC.restype = ctypes.c_void_p
        _user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        _user32.ReleaseDC.restype = ctypes.c_int
        _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        _gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        _gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
        _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        _gdi32.SelectObject.restype = ctypes.c_void_p
        _gdi32.BitBlt.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        _gdi32.BitBlt.restype = wintypes.BOOL
        _gdi32.GetDIBits.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
        ]
        _gdi32.GetDIBits.restype = ctypes.c_int
        _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        _gdi32.DeleteObject.restype = wintypes.BOOL
        _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        _gdi32.DeleteDC.restype = wintypes.BOOL
    except (AttributeError, OSError) as e:
        logger.debug("[Capture] Win32 GDI prototype init skipped: %s", e)


def _capture_rect_win32(rect: Rect) -> Image.Image | None:
    if sys.platform != "win32" or rect.is_empty():
        return None
    w, h = rect.width, rect.height
    hdc = 0
    memdc = 0
    hbmp = 0
    old_bmp = 0
    user32 = getattr(ctypes.windll, "user32", None)
    gdi32 = getattr(ctypes.windll, "gdi32", None)
    if not user32 or not gdi32:
        return None
    try:
        init_windows_dpi_awareness()
        hdc = user32.GetDC(0)
        if not hdc:
            return None
        memdc = gdi32.CreateCompatibleDC(hdc)
        if not memdc:
            return None
        hbmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
        if not hbmp:
            return None
        old_bmp = gdi32.SelectObject(memdc, hbmp)
        gdi32.BitBlt(memdc, 0, 0, w, h, hdc, rect.left, rect.top, 0x00CC0020)

        # Force 32-bit top-down BGRA regardless of RDP/Citrix 16bpp or 24bpp display depth
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # Top-down scanlines
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB

        buf = (ctypes.c_char * (w * h * 4))()
        lines = gdi32.GetDIBits(memdc, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
        if lines != h:
            return None
        return Image.frombuffer("RGB", (w, h), bytes(buf), "raw", "BGRX", 0, 1)
    except Exception as e:
        logger.debug("[Capture] Win32 GetDIBits capture failed: %s", e)
        return None
    finally:
        if gdi32 and memdc and old_bmp:
            gdi32.SelectObject(memdc, old_bmp)
        if gdi32 and hbmp:
            gdi32.DeleteObject(hbmp)
        if gdi32 and memdc:
            gdi32.DeleteDC(memdc)
        if user32 and hdc:
            user32.ReleaseDC(0, hdc)


def capture_rect(rect: Rect) -> Image.Image | None:
    """Captures a screen rectangle cleanly without stealing focus."""
    if rect.is_empty():
        return None
    if sys.platform == "win32":
        img = _capture_rect_win32(rect)
        if img is not None:
            return img
    if ImageGrab is not None and hasattr(ImageGrab, "grab"):
        try:
            return ImageGrab.grab(bbox=rect.as_tuple(), all_screens=True).convert("RGB")
        except OSError as e:
            logger.error("[Capture] ImageGrab failed: %s", e)
    return None


def capture_window(
    window_title: str | None = None,
    *,
    include_active_modal: bool = True,
) -> CapturedFrame | None:
    """Captures the target window (union with active owned modal) or virtual desktop.

    Never calls `activate_window`; focus management belongs to Focus Guard / FOCUS_WINDOW.
    """
    virtual_bounds = get_virtual_screen_rect()
    hwnd = 0
    is_rdp = False
    target_rect = virtual_bounds

    if window_title and sys.platform == "win32":
        found_hwnd = find_window_hwnd(window_title, require_visible=True)
        if not found_hwnd:
            return None
        rect = get_window_rect(found_hwnd)
        if rect is None:
            return None
        hwnd = found_hwnd
        is_rdp = is_rdp_or_remote_window(hwnd)
        target_rect = rect.clamp(virtual_bounds)

        if include_active_modal:
            fg_hwnd = get_foreground_hwnd()
            if fg_hwnd and fg_hwnd != hwnd and is_target_or_child_active(window_title, hwnd):
                modal_rect = get_window_rect(fg_hwnd)
                if modal_rect is not None:
                    # Union keeps frame anchored to parent rect so diffing isolates the modal
                    target_rect = target_rect.union(modal_rect).clamp(virtual_bounds)

    if target_rect.is_empty():
        return None

    img = capture_rect(target_rect)
    if img is None:
        return None

    return CapturedFrame(
        image=img,
        origin_x=target_rect.left,
        origin_y=target_rect.top,
        width=img.width,
        height=img.height,
        timestamp=time.monotonic(),
        window_title=window_title or "",
        window_hwnd=hwnd,
        is_rdp=is_rdp,
        fingerprint=compute_frame_fingerprint(img),
    )


def _run_ocr_on_image(img: Image.Image, offset_x: int = 0, offset_y: int = 0) -> list[OcrBox]:
    from core.image_processing import run_rapid_ocr

    img_np = np.asarray(img.convert("RGB"), dtype=np.uint8)
    raw_res = run_rapid_ocr(img_np)
    if not raw_res:
        return []
    boxes: list[OcrBox] = []
    for item in raw_res:
        pts, text, conf = item
        clean_text = str(text or "").strip()
        if not clean_text:
            continue
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        rect = Rect(
            int(min(xs)) + offset_x,
            int(min(ys)) + offset_y,
            int(max(xs)) + offset_x,
            int(max(ys)) + offset_y,
        )
        conf_val = float(conf) if isinstance(conf, (int, float)) else 1.0
        boxes.append(OcrBox(text=clean_text, rect=rect, confidence=conf_val))
    return boxes


class ScreenSession:
    """Stateful per-run screen observer maintaining diff history and exact-fingerprint OCR cache."""

    def __init__(self, cache_limit: int = _OCR_CACHE_LIMIT) -> None:
        self.last_frame: CapturedFrame | None = None
        self.last_diff: DiffResult | None = None
        self._cache_limit = max(1, cache_limit)
        self._ocr_cache: OrderedDict[int, list[OcrBox]] = OrderedDict()

    def reset(self) -> None:
        self.last_frame = None
        self.last_diff = None
        self._ocr_cache.clear()

    def observe(
        self,
        window_title: str | None = None,
        *,
        diff_against_previous: bool = True,
        baseline: CapturedFrame | None = None,
        pixel_threshold: int = 18,
    ) -> tuple[CapturedFrame | None, DiffResult | None]:
        """Captures a fresh frame and computes its perceptual diff against `baseline` or `last_frame`."""
        frame = capture_window(window_title)
        if frame is None:
            return None, None

        diff: DiffResult | None = None
        ref = baseline if baseline is not None else self.last_frame
        if diff_against_previous:
            diff = compute_frame_diff(
                ref.image if ref is not None else None,
                frame.image,
                pixel_threshold=pixel_threshold,
            )
            self.last_diff = diff

        self.last_frame = frame
        return frame, diff

    def get_ocr_boxes(
        self,
        frame: CapturedFrame,
        *,
        crop_rect: Rect | None = None,
    ) -> list[OcrBox]:
        """Returns cached full-frame OCR boxes on exact CRC32 hit, or runs OCR on a localized crop."""
        if crop_rect is None:
            cached = self._ocr_cache.get(frame.fingerprint)
            if cached is not None:
                self._ocr_cache.move_to_end(frame.fingerprint)
                return cached
            try:
                boxes = _run_ocr_on_image(frame.image)
            except Exception as e:
                logger.warning("[ScreenSession] RapidOCR error: %s", e)
                return []
            self._ocr_cache[frame.fingerprint] = boxes
            if len(self._ocr_cache) > self._cache_limit:
                self._ocr_cache.popitem(last=False)
            return boxes

        clamped = crop_rect.clamp(frame.bounds)
        if clamped.is_empty():
            return []
        try:
            cropped = frame.image.crop(clamped.as_tuple())
            return _run_ocr_on_image(cropped, offset_x=clamped.left, offset_y=clamped.top)
        except Exception as e:
            logger.warning("[ScreenSession] Cropped RapidOCR error: %s", e)
            return []

    def clear_last_diff(self) -> None:
        self.last_diff = None

    def get_cached_ocr_count(self) -> int:
        return len(self._ocr_cache)

    def seed_frame(self, frame: CapturedFrame, ocr_boxes: list[OcrBox] | None = None) -> None:
        """Seeds a frame (and optional precomputed OCR boxes) for tests or external captures."""
        self.last_frame = frame
        if ocr_boxes is not None:
            self._ocr_cache[frame.fingerprint] = list(ocr_boxes)
            if len(self._ocr_cache) > self._cache_limit:
                self._ocr_cache.popitem(last=False)

    def diff_between(self, before: CapturedFrame, after: CapturedFrame, **kwargs: Any) -> DiffResult:
        return compute_frame_diff(before.image, after.image, **kwargs)
