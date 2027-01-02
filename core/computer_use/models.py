"""Pure immutable domain models for OrdinFlow Computer-Use (Layer 0 — zero OS imports)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class Rect:
    """Axis-aligned integer rectangle `(left, top, right, bottom)` with exclusive right/bottom."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)

    def is_empty(self) -> bool:
        return self.right <= self.left or self.bottom <= self.top

    def translate(self, dx: int, dy: int) -> Rect:
        return Rect(self.left + dx, self.top + dy, self.right + dx, self.bottom + dy)

    def clamp(self, bounds: Rect) -> Rect:
        left = max(bounds.left, min(self.left, bounds.right))
        top = max(bounds.top, min(self.top, bounds.bottom))
        right = max(left, min(self.right, bounds.right))
        bottom = max(top, min(self.bottom, bounds.bottom))
        return Rect(left, top, right, bottom)

    def union(self, other: Rect) -> Rect:
        if self.is_empty():
            return other
        if other.is_empty():
            return self
        return Rect(
            min(self.left, other.left),
            min(self.top, other.top),
            max(self.right, other.right),
            max(self.bottom, other.bottom),
        )

    def intersects(self, other: Rect, gap: int = 0) -> bool:
        return not (
            self.right + gap < other.left
            or other.right + gap < self.left
            or self.bottom + gap < other.top
            or other.bottom + gap < self.top
        )

    def pad_and_align(
        self,
        pad: int = 28,
        align: int = 28,
        bounds: Rect | None = None,
    ) -> Rect:
        """Pads rect outward and expands dimensions to multiples of `align`, clamped to `bounds`."""
        left = self.left - pad
        top = self.top - pad
        right = self.right + pad
        bottom = self.bottom + pad

        if bounds is not None:
            left = max(bounds.left, left)
            top = max(bounds.top, top)
            right = min(bounds.right, right)
            bottom = min(bounds.bottom, bottom)

        if align > 1:
            w = max(0, right - left)
            h = max(0, bottom - top)
            rem_w = w % align
            rem_h = h % align
            if rem_w:
                add_w = align - rem_w
                add_l = add_w // 2
                add_r = add_w - add_l
                left -= add_l
                right += add_r
            if rem_h:
                add_h = align - rem_h
                add_t = add_h // 2
                add_b = add_h - add_t
                top -= add_t
                bottom += add_b

            if bounds is not None:
                # Shift back inside bounds if expansion pushed past an edge
                if left < bounds.left:
                    shift = bounds.left - left
                    left += shift
                    right = min(bounds.right, right + shift)
                if right > bounds.right:
                    shift = right - bounds.right
                    right -= shift
                    left = max(bounds.left, left - shift)
                if top < bounds.top:
                    shift = bounds.top - top
                    top += shift
                    bottom = min(bounds.bottom, bottom + shift)
                if bottom > bounds.bottom:
                    shift = bottom - bounds.bottom
                    bottom -= shift
                    top = max(bounds.top, top - shift)

        return Rect(left, top, right, bottom)

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    """Window- or desktop-scoped screenshot with virtual-desktop origin metadata."""

    image: Any  # PIL.Image.Image
    origin_x: int
    origin_y: int
    width: int
    height: int
    timestamp: float
    window_title: str = ""
    window_hwnd: int = 0
    is_rdp: bool = False
    fingerprint: int = 0

    @property
    def bounds(self) -> Rect:
        return Rect(0, 0, self.width, self.height)

    @property
    def screen_rect(self) -> Rect:
        return Rect(self.origin_x, self.origin_y, self.origin_x + self.width, self.origin_y + self.height)

    def to_screen_coords(self, local_x: int, local_y: int) -> tuple[int, int]:
        return (self.origin_x + local_x, self.origin_y + local_y)

    def to_local_coords(self, screen_x: int, screen_y: int) -> tuple[int, int]:
        return (screen_x - self.origin_x, screen_y - self.origin_y)


@dataclass(frozen=True, slots=True)
class OcrBox:
    """Single OCR text detection in frame-local pixel coordinates."""

    text: str
    rect: Rect
    confidence: float = 1.0


@dataclass(frozen=True, slots=True)
class DiffRegion:
    """Localized changed screen region in frame-local pixel coordinates."""

    rect: Rect
    changed_pixels: int
    change_ratio: float


@dataclass(frozen=True, slots=True)
class DiffResult:
    """Perceptual diff summary between two screenshots."""

    has_change: bool
    is_full_change: bool
    total_change_ratio: float
    regions: tuple[DiffRegion, ...]
    merged_rect: Rect | None


@dataclass(frozen=True, slots=True)
class GroundingMatch:
    """Resolved target coordinates and provenance metadata from UnifiedGrounder."""

    x: int
    y: int
    rect: Rect | None
    tier: str
    confidence: float
    label: str = ""
    used_diff_crop: bool = False


@dataclass(frozen=True, slots=True)
class ActionOutcome:
    """Structured outcome returned by ComputerUseSession actions."""

    success: bool
    changed: bool = False
    diff_result: DiffResult | None = None
    match: GroundingMatch | None = None
    error: str = ""
