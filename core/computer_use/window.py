"""Win32 window lifecycle, DWM bounds, RDP detection, and Focus Guard (Layer 1)."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from core.computer_use.models import Rect
from core.utils import sanitize_safe_path

logger = logging.getLogger(__name__)

_REMOTE_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "tscshellcontainerclass",
        "transparent windows client",
        "wfica",
        "rail_window",
        "vmuiframe",
        "ihwindowclass",
        "opcontainerclass",
        "ctxicadisp",
        "anydesk",
        "tv_window",
        "rustdesk",
        "sunawtframe",
    }
)

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GA_ROOTOWNER = 3
MAX_FAILURE_SCREENSHOTS = 20

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    try:
        _user32 = ctypes.windll.user32
        _kernel32 = ctypes.windll.kernel32
        _kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        _user32.GetForegroundWindow.restype = wintypes.HWND
        _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        _user32.GetWindowTextLengthW.restype = ctypes.c_int
        _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetWindowTextW.restype = ctypes.c_int
        _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetClassNameW.restype = ctypes.c_int
        _user32.IsWindowVisible.argtypes = [wintypes.HWND]
        _user32.IsWindowVisible.restype = wintypes.BOOL
        _user32.IsIconic.argtypes = [wintypes.HWND]
        _user32.IsIconic.restype = wintypes.BOOL
        _user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        _user32.EnumWindows.restype = wintypes.BOOL
        _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        _user32.ShowWindow.restype = wintypes.BOOL
        _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        _user32.SetForegroundWindow.restype = wintypes.BOOL
        _user32.BringWindowToTop.argtypes = [wintypes.HWND]
        _user32.BringWindowToTop.restype = wintypes.BOOL
        _user32.SetFocus.argtypes = [wintypes.HWND]
        _user32.SetFocus.restype = wintypes.HWND
        _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        _user32.AttachThreadInput.restype = wintypes.BOOL
        _user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
        _user32.GetAncestor.restype = wintypes.HWND
        _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        _user32.GetWindowRect.restype = wintypes.BOOL
        _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        _user32.GetSystemMetrics.restype = ctypes.c_int
    except (AttributeError, OSError) as e:
        logger.debug("[Window] Win32 prototype setup skipped: %s", e)


def get_virtual_screen_rect() -> Rect:
    """Returns the virtual multi-monitor bounding rect in desktop coordinates."""
    if sys.platform != "win32":
        return Rect(0, 0, 1920, 1080)
    try:
        u32 = ctypes.windll.user32
        x_v = int(u32.GetSystemMetrics(76))
        y_v = int(u32.GetSystemMetrics(77))
        w_v = int(u32.GetSystemMetrics(78))
        h_v = int(u32.GetSystemMetrics(79))
        if w_v <= 0 or h_v <= 0:
            return Rect(0, 0, max(1, int(u32.GetSystemMetrics(0))), max(1, int(u32.GetSystemMetrics(1))))
        return Rect(x_v, y_v, x_v + w_v, y_v + h_v)
    except Exception:
        return Rect(0, 0, 1920, 1080)


def get_window_class_name(hwnd: int) -> str:
    if sys.platform != "win32" or not hwnd:
        return ""
    try:
        buff = ctypes.create_unicode_buffer(256)
        length = ctypes.windll.user32.GetClassNameW(hwnd, buff, 256)
        return buff.value[:length] if length > 0 else ""
    except Exception:
        return ""


def is_rdp_or_remote_window(hwnd: int) -> bool:
    """Returns True if the window belongs to an RDP/Citrix/remote-desktop or Java canvas host."""
    if sys.platform != "win32" or not hwnd:
        return False
    cls_lower = get_window_class_name(hwnd).strip().lower()
    if not cls_lower:
        return False
    return any(marker in cls_lower for marker in _REMOTE_WINDOW_CLASSES)


def is_window_cloaked(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        dwmapi = getattr(ctypes.windll, "dwmapi", None)
        if dwmapi is None:
            return False
        cloaked = ctypes.c_int(0)
        hr = dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd),
            DWMWA_CLOAKED,
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def get_window_rect(hwnd: int) -> Rect | None:
    """Returns visible window bounds using DWM extended frame bounds, or None if minimized/invalid."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        u32 = ctypes.windll.user32
        if u32.IsIconic(hwnd):
            return None
        from ctypes import wintypes

        rect = wintypes.RECT()
        dwmapi = getattr(ctypes.windll, "dwmapi", None)
        got_rect = False
        if dwmapi is not None:
            try:
                hr = dwmapi.DwmGetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    DWMWA_EXTENDED_FRAME_BOUNDS,
                    ctypes.byref(rect),
                    ctypes.sizeof(rect),
                )
                got_rect = hr == 0
            except Exception:
                got_rect = False
        if not got_rect:
            got_rect = bool(u32.GetWindowRect(hwnd, ctypes.byref(rect)))
        if not got_rect:
            return None
        result = Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        return None if result.is_empty() else result
    except Exception:
        return None


def find_window_hwnd(title_pattern: str, require_visible: bool = True) -> int | None:
    """Finds a top-level HWND matching `title_pattern` substring on Windows."""
    if sys.platform != "win32" or not title_pattern:
        return None
    try:
        clean_pat = title_pattern.lower().replace("*", "").strip()
        if not clean_pat:
            return None
        found: list[int] = []

        def enum_proc(h_val: int, _lparam: int) -> bool:
            u32 = ctypes.windll.user32
            if require_visible and (not u32.IsWindowVisible(h_val) or is_window_cloaked(h_val)):
                return True
            length = u32.GetWindowTextLengthW(h_val)
            if length > 0:
                buff = ctypes.create_unicode_buffer(length + 1)
                u32.GetWindowTextW(h_val, buff, length + 1)
                if clean_pat in buff.value.strip().lower():
                    found.append(int(h_val))
                    return False
            return True

        wnd_enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(enum_proc)
        ctypes.windll.user32.EnumWindows(wnd_enum_proc, 0)
        return found[0] if found else None
    except Exception as e:
        logger.debug("[Window] find_window_hwnd error: %s", e)
        return None


def activate_window(hwnd: int, show_cmd: int = 9) -> bool:
    """Brings the target window to the foreground using temporary thread input attachment."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        current_tid = k32.GetCurrentThreadId()
        target_tid = u32.GetWindowThreadProcessId(hwnd, None)
        attached = False
        if current_tid != target_tid:
            attached = bool(u32.AttachThreadInput(current_tid, target_tid, True))
        try:
            u32.ShowWindow(hwnd, show_cmd)
            u32.SetForegroundWindow(hwnd)
            u32.BringWindowToTop(hwnd)
            u32.SetFocus(hwnd)
        finally:
            if attached:
                u32.AttachThreadInput(current_tid, target_tid, False)
        return True
    except Exception as e:
        logger.debug("[Window] activate_window error: %s", e)
        return False


def get_active_window_title() -> str:
    """Returns the title of the active foreground window on Windows."""
    if sys.platform == "win32":
        try:
            u32 = ctypes.windll.user32
            hwnd = u32.GetForegroundWindow()
            if hwnd:
                length = u32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buff = ctypes.create_unicode_buffer(length + 1)
                    u32.GetWindowTextW(hwnd, buff, length + 1)
                    return buff.value
        except (AttributeError, OSError, RuntimeError, ValueError):
            pass
    return ""


def get_foreground_hwnd() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        return int(hwnd) if hwnd else None
    except Exception:
        return None


def get_window_pid(hwnd: int) -> int | None:
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        from ctypes import wintypes

        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value) if pid.value else None
    except Exception:
        return None


def get_window_root_owner(hwnd: int) -> int | None:
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        owner = ctypes.windll.user32.GetAncestor(hwnd, GA_ROOTOWNER)
        return int(owner) if owner else None
    except Exception:
        return None


def is_desktop_locked_or_minimized() -> tuple[bool, str]:
    """Detects whether the Windows desktop is locked (Win+L) or RDP surface detached."""
    if sys.platform != "win32":
        return False, ""
    try:
        fg = ctypes.windll.user32.GetForegroundWindow()
        if not fg:
            return True, "No active foreground window (desktop surface detached or RDP minimized)"
        title = get_active_window_title().lower()
        if any(ind in title for ind in ("lockapp", "logonui", "windows-sicherheit", "windows security")):
            return True, f"Windows lock screen active ({title})"
    except Exception as e:
        logger.debug("[Window] Lock screen check error: %s", e)
    return False, ""


def is_target_or_child_active(target_pattern: str, target_hwnd: int | None = None) -> bool:
    """Returns True if foreground matches target pattern, shares PID, or is an owned child modal."""
    if sys.platform != "win32" or not target_pattern:
        return True
    try:
        fg_hwnd = get_foreground_hwnd()
        if not fg_hwnd:
            return False

        active_title = get_active_window_title().strip()
        clean_pat = target_pattern.lower().replace("*", "").strip()
        if clean_pat and clean_pat in active_title.lower():
            return True

        t_hwnd = target_hwnd if target_hwnd else find_window_hwnd(target_pattern)
        if not t_hwnd:
            return False
        if fg_hwnd == t_hwnd:
            return True

        root_owner = get_window_root_owner(fg_hwnd)
        if root_owner and (root_owner == t_hwnd or root_owner == get_window_root_owner(t_hwnd)):
            return True

        fg_pid = get_window_pid(fg_hwnd)
        t_pid = get_window_pid(t_hwnd)
        return bool(fg_pid and t_pid and fg_pid == t_pid)
    except Exception as e:
        logger.debug("[Window] is_target_or_child_active error: %s", e)
        return False


def verify_and_ensure_focus(target_pattern: str | None, auto_activate: bool = True) -> tuple[bool, str]:
    """Ensures the target application or one of its owned modal dialogs has focus before input."""
    if sys.platform != "win32" or not target_pattern:
        return True, ""

    locked, lock_reason = is_desktop_locked_or_minimized()
    if locked:
        return False, f"Desktop locked or detached: {lock_reason}"

    if is_target_or_child_active(target_pattern):
        return True, ""

    if auto_activate:
        t_hwnd = find_window_hwnd(target_pattern)
        if t_hwnd:
            activate_window(t_hwnd)
            time.sleep(0.12)
            if is_target_or_child_active(target_pattern, t_hwnd):
                return True, ""

    active_title = get_active_window_title()
    return False, f"Target window '{target_pattern}' is not active (currently active: '{active_title}')"


def maximize_target_window(win_pattern: str) -> None:
    if sys.platform != "win32" or not win_pattern:
        return
    hwnd = find_window_hwnd(win_pattern)
    if hwnd:
        activate_window(hwnd, show_cmd=3)  # SW_MAXIMIZE
        time.sleep(0.15)


def ensure_window_ready(
    win_pattern: str,
    context: Mapping[str, Any],
    launch_skill_id: str = "",
    exe_path: str = "",
    maximize: bool = False,
    execute_skill_fn: Callable[[str, dict[str, Any]], bool] | None = None,
    is_cancelled_fn: Callable[[], bool] | None = None,
) -> bool:
    """Checks for a real visible target window; launches sub-skill or executable if absent."""
    if is_cancelled_fn and is_cancelled_fn():
        return False

    hwnd = find_window_hwnd(win_pattern, require_visible=True) if win_pattern else None
    if hwnd is not None:
        activate_window(hwnd, show_cmd=3 if maximize else 9)
        time.sleep(0.15)
        return True

    if launch_skill_id and execute_skill_fn:
        logger.info("[Window] Window '%s' not found. Triggering launch skill: '%s'", win_pattern, launch_skill_id)
        if not execute_skill_fn(str(launch_skill_id), dict(context)):
            logger.warning("[Window] Launch skill '%s' failed.", launch_skill_id)
            return False
    elif exe_path:
        if not _launch_validated_executable(exe_path):
            return False
    elif not win_pattern:
        return True

    for tick in range(100):
        if is_cancelled_fn and is_cancelled_fn():
            return False
        time.sleep(0.1)
        if (tick + 1) % 5 == 0 and win_pattern:
            hwnd = find_window_hwnd(win_pattern, require_visible=True)
            if hwnd is not None:
                activate_window(hwnd, show_cmd=3 if maximize else 9)
                time.sleep(0.15)
                return True
    return False


_SAFE_EXE_NAME_RE = re.compile(r"^[A-Za-z0-9 ._()-]+$")


def _launch_validated_executable(exe_path: str) -> bool:
    logger.info("[Window] Launching executable: '%s'", os.path.basename(str(exe_path)))
    try:
        exe_str = str(exe_path).strip("\"'")
        if exe_str.startswith(("\\\\", "//")):
            logger.warning("[Window] Rejected UNC network executable path: %r", exe_str)
            return False
        is_safe, clean_exe = sanitize_safe_path(exe_str)
        if not is_safe or not clean_exe:
            logger.warning("[Window] Rejected unsafe executable path: %r", exe_str)
            return False
        base_name = os.path.basename(clean_exe)
        if not base_name or not _SAFE_EXE_NAME_RE.fullmatch(base_name):
            logger.warning("[Window] Rejected executable name with unsafe characters: %r", base_name)
            return False
        ext = os.path.splitext(base_name)[1].lower()
        if sys.platform == "win32" and ext not in (".exe", ".com", ""):
            logger.warning("[Window] Non-executable file type rejected: %r", base_name)
            return False
        norm_clean = os.path.normpath(os.path.abspath(clean_exe))
        if os.path.islink(norm_clean):
            logger.warning("[Window] Rejected symlinked executable path: %r", base_name)
            return False
        real_candidate = os.path.normpath(os.path.realpath(norm_clean))
        resolved_bin = real_candidate if os.path.isfile(real_candidate) else shutil.which(base_name)
        if resolved_bin and not os.path.islink(resolved_bin) and os.path.isfile(resolved_bin):
            subprocess.Popen([os.path.normpath(os.path.realpath(resolved_bin))], shell=False)
            return True
        logger.warning("[Window] Could not resolve executable binary for: %r", base_name)
        return False
    except Exception as e:
        logger.error("[Window] Failed to launch executable: %s", e)
        return False


def prune_failure_screenshots(fail_dir: str, max_count: int = MAX_FAILURE_SCREENSHOTS) -> int:
    """Retains at most `max_count` most recent PNG screenshots in `fail_dir`."""
    if not os.path.isdir(fail_dir) or max_count < 0:
        return 0
    try:
        entries: list[tuple[float, str]] = []
        for f in os.listdir(fail_dir):
            if f.lower().endswith(".png"):
                full_path = os.path.join(fail_dir, f)
                try:
                    entries.append((os.path.getmtime(full_path), full_path))
                except OSError:
                    continue
        if len(entries) <= max_count:
            return 0
        entries.sort(key=lambda x: x[0])
        deleted = 0
        for _, path in entries[: len(entries) - max_count]:
            try:
                os.unlink(path)
                deleted += 1
            except OSError:
                pass
        return deleted
    except Exception as e:
        logger.debug("[Window] Error pruning failure screenshots: %s", e)
        return 0


def save_failure_screenshot(step_id: str, desc: str = "", window_title: str | None = None) -> str | None:
    """Captures and saves a diagnostic failure screenshot without stealing focus."""
    try:
        from core.computer_use.capture import capture_window

        frame = capture_window(window_title) or capture_window(None)
        if frame is None:
            return None
        base_dir = str(Path(__file__).resolve().parents[2])
        fail_dir = os.path.join(base_dir, "scratch", "rpa_failures")
        os.makedirs(fail_dir, exist_ok=True)
        sanitized_step = re.sub(r"[^\w\-_\.]", "_", step_id)
        target_path = os.path.join(fail_dir, f"failure_{int(time.time())}_{sanitized_step}.png")
        frame.image.save(target_path)
        logger.info("[Window] Saved failure screenshot to: %s", target_path)
        prune_failure_screenshots(fail_dir, max_count=MAX_FAILURE_SCREENSHOTS)
        return target_path
    except Exception as e:
        logger.debug("[Window] Could not save failure screenshot: %s", e)
        return None
