"""Atomic Win32 `SendInput` primitives, PII-safe clipboard paste, and `input_shield` (Layer 1)."""

from __future__ import annotations

import atexit
import ctypes
import logging
import sys
import threading
import time
from contextlib import contextmanager

from core.computer_use.window import get_virtual_screen_rect

logger = logging.getLogger(__name__)

# Input event constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

_ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """Exact Win32 INPUT struct (`sizeof(INPUT) == 40` on 64-bit Windows)."""

    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("_union", _INPUT_UNION),
    ]


_VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "cmd": 0x5B,
    "super": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}

_EXTENDED_VKS: frozenset[int] = frozenset(
    {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C}
)

_block_input_active = False
_shield_lock = threading.Lock()
_shield_depth = 0


def normalize_virtual_coords(x: int, y: int, vx: int, vy: int, vw: int, vh: int) -> tuple[int, int]:
    """Maps desktop coordinates `(x, y)` to `[0, 65535]` virtual-desktop SendInput space."""
    nx = int(round((x - vx + 0.5) * 65535.0 / max(vw, 1)))
    ny = int(round((y - vy + 0.5) * 65535.0 / max(vh, 1)))
    return (max(0, min(65535, nx)), max(0, min(65535, ny)))


def pack_wheel_delta(delta: int) -> int:
    """Packs signed wheel delta into unsigned 32-bit DWORD for `MOUSEINPUT.mouseData`."""
    return int(delta) & 0xFFFFFFFF


def _send_inputs(events: list[INPUT]) -> int:
    if sys.platform != "win32" or not events:
        return 0
    arr = (INPUT * len(events))(*events)
    return int(ctypes.windll.user32.SendInput(len(events), ctypes.byref(arr), ctypes.sizeof(INPUT)))


def _make_mouse_input(dx: int, dy: int, flags: int, mouse_data: int = 0) -> INPUT:
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = _MOUSEINPUT(dx=dx, dy=dy, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _make_key_input(vk: int, scan: int, flags: int) -> INPUT:
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _send_mouse_move(x: int, y: int) -> bool:
    vrect = get_virtual_screen_rect()
    nx, ny = normalize_virtual_coords(x, y, vrect.left, vrect.top, vrect.width, vrect.height)
    flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    return _send_inputs([_make_mouse_input(nx, ny, flags)]) > 0


def send_click(x: int, y: int, button: str = "left", double: bool = False) -> bool:
    """Dispatches atomic Win32 `SendInput` click with RDP-safe move/down/up delays."""
    if sys.platform != "win32":
        return False
    try:
        down_flag = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
        up_flag = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP
        _send_mouse_move(int(x), int(y))
        time.sleep(0.015)

        clicks = 2 if (double and button != "right") else 1
        for idx in range(clicks):
            _send_inputs([_make_mouse_input(0, 0, down_flag)])
            time.sleep(0.02)
            _send_inputs([_make_mouse_input(0, 0, up_flag)])
            if idx + 1 < clicks:
                time.sleep(0.05)
        return True
    except Exception as e:
        logger.debug("[Input] send_click error: %s", e)
        return False


def send_double_click(x: int, y: int) -> bool:
    return send_click(x, y, button="left", double=True)


def send_scroll(x: int, y: int, delta: int = -120) -> bool:
    """Moves cursor to `(x, y)` and sends a vertical mouse wheel scroll event."""
    if sys.platform != "win32":
        return False
    try:
        _send_mouse_move(int(x), int(y))
        time.sleep(0.015)
        return _send_inputs([_make_mouse_input(0, 0, MOUSEEVENTF_WHEEL, pack_wheel_delta(delta))]) > 0
    except Exception as e:
        logger.debug("[Input] send_scroll error: %s", e)
        return False


def type_unicode_text(text: str, press_enter: bool = False) -> None:
    """Types Unicode text using UTF-16LE code units via `SendInput` (`KEYEVENTF_UNICODE`)."""
    if sys.platform != "win32":
        return
    u32 = ctypes.windll.user32
    events: list[INPUT] = []
    for ch in text:
        if ch == "\n":
            scan = int(u32.MapVirtualKeyW(0x0D, 0))
            events.append(_make_key_input(0x0D, scan, 0))
            events.append(_make_key_input(0x0D, scan, KEYEVENTF_KEYUP))
            continue
        if ch == "\t":
            scan = int(u32.MapVirtualKeyW(0x09, 0))
            events.append(_make_key_input(0x09, scan, 0))
            events.append(_make_key_input(0x09, scan, KEYEVENTF_KEYUP))
            continue
        encoded = ch.encode("utf-16-le")
        for i in range(0, len(encoded), 2):
            unit = int.from_bytes(encoded[i : i + 2], "little")
            events.append(_make_key_input(0, unit, KEYEVENTF_UNICODE))
            events.append(_make_key_input(0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))

    if press_enter:
        scan = int(u32.MapVirtualKeyW(0x0D, 0))
        events.append(_make_key_input(0x0D, scan, 0))
        events.append(_make_key_input(0x0D, scan, KEYEVENTF_KEYUP))

    if events:
        _send_inputs(events)


def send_hotkey(keys: list[str] | str) -> None:
    """Sends a hotkey combination with proper scan codes and `KEYEVENTF_EXTENDEDKEY` flags."""
    if sys.platform != "win32":
        return
    key_list = [k.strip() for k in keys.split("+")] if isinstance(keys, str) else list(keys)
    vks: list[int] = []
    for k in key_list:
        kl = k.lower()
        if kl in _VK_MAP:
            vks.append(_VK_MAP[kl])
        elif len(k) == 1:
            vks.append(ord(k.upper()))
    if not vks:
        return

    u32 = ctypes.windll.user32
    try:
        for vk in vks:
            scan = int(u32.MapVirtualKeyW(vk, 0))
            ext = KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
            _send_inputs([_make_key_input(vk, scan, ext)])
        time.sleep(0.05)
    finally:
        for vk in reversed(vks):
            scan = int(u32.MapVirtualKeyW(vk, 0))
            ext = KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0
            _send_inputs([_make_key_input(vk, scan, ext | KEYEVENTF_KEYUP)])


def _open_clipboard_with_retry(user32: object, retries: int = 5, delay: float = 0.01) -> bool:
    u32 = user32  # type: ignore[assignment]
    for _ in range(retries):
        if u32.OpenClipboard(0):  # type: ignore[attr-defined]
            return True
        time.sleep(delay)
    return False


def _get_clipboard_unicode(user32: object, kernel32: object) -> str | None:
    u32: ctypes.WinDLL = user32  # type: ignore[assignment]
    k32: ctypes.WinDLL = kernel32  # type: ignore[assignment]
    if not u32.IsClipboardFormatAvailable(13):
        return None
    u32.GetClipboardData.restype = ctypes.c_void_p
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    h_data = u32.GetClipboardData(13)
    if not h_data:
        return None
    ptr = k32.GlobalLock(h_data)
    if not ptr:
        return None
    try:
        return str(ctypes.wstring_at(ptr))
    finally:
        k32.GlobalUnlock(h_data)


def _set_dword_clipboard_format(u32: object, k32: object, fmt_name: str, value: int) -> None:
    """Marks clipboard content excluded from Windows Clipboard History / cloud sync (§203 StGB)."""
    try:
        fmt_id = u32.RegisterClipboardFormatW(fmt_name)  # type: ignore[attr-defined]
        if not fmt_id:
            return
        h_mem = k32.GlobalAlloc(0x0002, 4)  # type: ignore[attr-defined]
        if not h_mem:
            return
        ptr = k32.GlobalLock(h_mem)  # type: ignore[attr-defined]
        if not ptr:
            k32.GlobalFree(h_mem)  # type: ignore[attr-defined]
            return
        ctypes.c_uint32.from_address(ptr).value = value
        k32.GlobalUnlock(h_mem)  # type: ignore[attr-defined]
        if not u32.SetClipboardData(fmt_id, h_mem):  # type: ignore[attr-defined]
            k32.GlobalFree(h_mem)  # type: ignore[attr-defined]
    except Exception as e:
        logger.debug("[Input] Clipboard DWORD format skipped: %s", e)


def _set_clipboard_unicode(user32: object, kernel32: object, text: str, *, mark_private: bool = False) -> bool:
    u32: ctypes.WinDLL = user32  # type: ignore[assignment]
    k32: ctypes.WinDLL = kernel32  # type: ignore[assignment]
    encoded = text.encode("utf-16le") + b"\x00\x00"
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    k32.GlobalFree.restype = ctypes.c_void_p
    k32.GlobalFree.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.restype = ctypes.c_void_p
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]

    h_mem = k32.GlobalAlloc(0x0002, len(encoded))
    if not h_mem:
        return False
    ptr = k32.GlobalLock(h_mem)
    if not ptr:
        k32.GlobalFree(h_mem)
        return False
    ctypes.memmove(ptr, encoded, len(encoded))
    k32.GlobalUnlock(h_mem)
    u32.EmptyClipboard()
    if not u32.SetClipboardData(13, h_mem):
        k32.GlobalFree(h_mem)
        return False
    if mark_private:
        _set_dword_clipboard_format(u32, k32, "CanIncludeInClipboardHistory", 0)
        _set_dword_clipboard_format(u32, k32, "ExcludeClipboardContentFromMonitorProcessing", 0)
    return True


def _restore_clipboard(u32: object, k32: object, prev_text: str | None) -> None:
    if not _open_clipboard_with_retry(u32):
        return
    try:
        if prev_text is not None:
            _set_clipboard_unicode(u32, k32, prev_text, mark_private=False)
        else:
            u32.EmptyClipboard()  # type: ignore[attr-defined]
    finally:
        u32.CloseClipboard()  # type: ignore[attr-defined]


def paste_text_via_clipboard(text: str, press_enter: bool = False) -> bool:
    """Pastes text via Windows clipboard with history exclusion, 80ms yield, and guaranteed PII cleanup."""
    if sys.platform != "win32":
        type_unicode_text(text, press_enter=press_enter)
        return True
    try:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        prev_text: str | None = None
        if _open_clipboard_with_retry(u32):
            try:
                prev_text = _get_clipboard_unicode(u32, k32)
            finally:
                u32.CloseClipboard()

        if not _open_clipboard_with_retry(u32):
            type_unicode_text(text, press_enter=press_enter)
            return False
        try:
            if not _set_clipboard_unicode(u32, k32, text, mark_private=True):
                type_unicode_text(text, press_enter=press_enter)
                return False
        finally:
            u32.CloseClipboard()

        try:
            send_hotkey(["ctrl", "v"])
            if press_enter:
                time.sleep(0.05)
                send_hotkey(["enter"])
            # Mandatory yield delay so target app consumes WM_PASTE before restoration
            time.sleep(0.08)
        finally:
            _restore_clipboard(u32, k32, prev_text)
        return True
    except Exception as e:
        logger.debug("[Input] Clipboard paste failed, falling back to Unicode typing: %s", e)
        type_unicode_text(text, press_enter=press_enter)
        return False


def set_block_input(enable: bool) -> bool:
    """Best-effort crash-safe Windows BlockInput toggle (non-fatal on standard user accounts)."""
    global _block_input_active
    if sys.platform != "win32":
        return False
    try:
        result = ctypes.windll.user32.BlockInput(ctypes.c_bool(enable))
        if result or not enable:
            _block_input_active = enable
        return bool(result)
    except OSError as e:
        logger.warning("[InputShield] BlockInput(%s) failed: %s", enable, e)
        _block_input_active = False
        return False


def _emergency_unblock() -> None:
    global _shield_depth
    with _shield_lock:
        _shield_depth = 0
    if _block_input_active:
        set_block_input(False)


atexit.register(_emergency_unblock)


@contextmanager
def input_shield(enabled: bool = True):
    """Context manager blocking physical user input during atomic injection sequences."""
    global _shield_depth
    if not enabled or sys.platform != "win32":
        yield
        return
    with _shield_lock:
        if _shield_depth == 0:
            set_block_input(True)
        _shield_depth += 1
    try:
        yield
    finally:
        with _shield_lock:
            _shield_depth = max(0, _shield_depth - 1)
            if _shield_depth == 0:
                set_block_input(False)
