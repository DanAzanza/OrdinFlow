"""Fast native Windows UI Automation (COM `IUIAutomation2` + Win32 fallback, Layer 1)."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections.abc import Mapping
from typing import Any

from core.computer_use.window import (
    find_window_hwnd,
    get_foreground_hwnd,
    is_rdp_or_remote_window,
    is_target_or_child_active,
)

logger = logging.getLogger(__name__)

UIA_ControlTypePropertyId = 30003
UIA_NamePropertyId = 30005
UIA_AutomationIdPropertyId = 30011
UIA_InvokePatternId = 10000
UIA_ValuePatternId = 10002
TreeScope_Descendants = 0x4
PropertyConditionFlags_IgnoreCase = 0x1

UIA_CONTROL_TYPES: dict[str, int] = {
    "button": 50000,
    "calendar": 50001,
    "checkbox": 50002,
    "combobox": 50003,
    "edit": 50004,
    "hyperlink": 50005,
    "image": 50006,
    "listitem": 50007,
    "list": 50008,
    "menu": 50009,
    "menubar": 50010,
    "menuitem": 50011,
    "progressbar": 50012,
    "radiobutton": 50013,
    "scrollbar": 50014,
    "slider": 50015,
    "spinner": 50016,
    "statusbar": 50017,
    "tab": 50018,
    "tabitem": 50019,
    "text": 50020,
    "toolbar": 50021,
    "tooltip": 50022,
    "tree": 50023,
    "treeitem": 50024,
    "document": 50030,
    "window": 50032,
    "pane": 50033,
}
_CONTROL_TYPE_NAMES: dict[int, str] = {v: k for k, v in UIA_CONTROL_TYPES.items()}
_INTERACTIVE_CONTROL_TYPES: frozenset[str] = frozenset(
    {"button", "checkbox", "combobox", "edit", "hyperlink", "listitem", "menuitem", "radiobutton", "tabitem", "treeitem"}
)

_local_com = threading.local()


def _get_uia_com() -> Any:
    if sys.platform != "win32":
        return None
    cached = getattr(_local_com, "instance", None)
    if cached is not None:
        return cached
    try:
        import comtypes.client  # type: ignore[import-untyped]

        ctypes.windll.ole32.CoInitializeEx(0, 0x0)  # MTA
        core_mod = comtypes.client.GetModule("UIAutomationCore.dll")
        inst = comtypes.client.CreateObject(core_mod.CUIAutomation, interface=core_mod.IUIAutomation)
        # Apply transaction/connection timeouts via IUIAutomation2 to prevent freezes on huge UI trees
        try:
            uia2 = inst.QueryInterface(core_mod.IUIAutomation2)
            uia2.ConnectionTimeout = 1500
            uia2.TransactionTimeout = 1500
        except Exception as e:
            logger.debug("[UIALocator] IUIAutomation2 timeout setup skipped: %s", e)
        _local_com.core_mod = core_mod
        _local_com.instance = inst
        return inst
    except Exception as e:
        logger.debug("[UIALocator] COM IUIAutomation unavailable (falling back to Win32): %s", e)
        return None


def _element_to_dict(elem: Any) -> dict[str, Any]:
    rect = elem.CurrentBoundingRectangle
    left = int(rect.left) if hasattr(rect, "left") else 0
    top = int(rect.top) if hasattr(rect, "top") else 0
    right = int(rect.right) if hasattr(rect, "right") else 0
    bottom = int(rect.bottom) if hasattr(rect, "bottom") else 0
    type_id = int(elem.CurrentControlType or 0)
    return {
        "hwnd": int(elem.CurrentNativeWindowHandle or 0),
        "name": str(elem.CurrentName or "").strip(),
        "automation_id": str(elem.CurrentAutomationId or "").strip(),
        "class_name": str(elem.CurrentClassName or "").strip(),
        "control_type": type_id,
        "control_type_name": _CONTROL_TYPE_NAMES.get(type_id, ""),
        "rect": {"left": left, "top": top, "right": right, "bottom": bottom},
        "center": ((left + right) // 2, (top + bottom) // 2) if right > left and bottom > top else None,
        "com_elem": elem,
    }


def _create_prop_cond(uia: Any, prop_id: int, value: Any, *, ignore_case: bool = False) -> Any:
    if ignore_case and hasattr(uia, "CreatePropertyConditionEx"):
        try:
            return uia.CreatePropertyConditionEx(prop_id, value, PropertyConditionFlags_IgnoreCase)
        except Exception as e:
            logger.debug("[UIALocator] CreatePropertyConditionEx unavailable: %s", e)
    return uia.CreatePropertyCondition(prop_id, value)


class UIALocator:
    """Native Windows UI Automation provider with modal priority and Win32 fallback."""

    @staticmethod
    def is_available() -> bool:
        return sys.platform == "win32"

    @classmethod
    def _candidate_hwnds(cls, window_title: str) -> list[int]:
        if sys.platform != "win32" or not window_title:
            return []
        target_hwnd = find_window_hwnd(window_title, require_visible=True)
        if not target_hwnd or is_rdp_or_remote_window(target_hwnd):
            return []
        hwnds: list[int] = []
        fg_hwnd = get_foreground_hwnd()
        # Query active owned modal dialog BEFORE parent window so Save/Open dialogs are hit immediately
        if fg_hwnd and fg_hwnd != target_hwnd and is_target_or_child_active(window_title, target_hwnd):
            if not is_rdp_or_remote_window(fg_hwnd):
                hwnds.append(fg_hwnd)
        hwnds.append(target_hwnd)
        return hwnds

    @classmethod
    def find_element(
        cls,
        locator: Mapping[str, Any],
        window_title: str = "",
        timeout_s: float = 1.5,
    ) -> dict[str, Any] | None:
        if not cls.is_available() or not locator:
            return None

        hwnds = cls._candidate_hwnds(window_title)
        if not hwnds:
            return None

        auto_id = str(locator.get("automation_id") or locator.get("id") or "").strip()
        name = str(locator.get("name") or locator.get("title") or "").strip()
        raw_ctrl = str(locator.get("control_type") or "").strip().lower()
        if not raw_ctrl:
            raw_type = str(locator.get("type") or "").strip().lower()
            if raw_type in UIA_CONTROL_TYPES:
                raw_ctrl = raw_type
        class_name = str(locator.get("class_name") or locator.get("class") or "").strip()
        if not any((auto_id, name, raw_ctrl, class_name)):
            return None

        deadline = time.monotonic() + max(timeout_s, 0.05)
        while True:
            for hwnd in hwnds:
                found = cls._find_via_com(hwnd, auto_id, name, raw_ctrl, class_name)
                if found is not None:
                    return found
                win32_found = cls._inspect_child_windows(hwnd, auto_id, name, raw_ctrl, class_name)
                if win32_found is not None:
                    return win32_found
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.08)

    @classmethod
    def element_from_point(cls, x: int, y: int) -> dict[str, Any] | None:
        """Returns the interactive UIA element under desktop coordinates `(x, y)`."""
        if not cls.is_available():
            return None
        uia = _get_uia_com()
        if uia is None:
            return None
        try:
            from ctypes import wintypes

            pt = wintypes.POINT(int(x), int(y))
            elem = uia.ElementFromPoint(pt)
            if not elem:
                return None
            hwnd = int(elem.CurrentNativeWindowHandle or 0)
            if hwnd and is_rdp_or_remote_window(hwnd):
                return None

            # Walk up 1-2 parents if a passive Text/Image child inside a Button/MenuItem was hit
            walker = uia.ControlViewWalker
            cur = elem
            for _ in range(2):
                info = _element_to_dict(cur)
                if info["automation_id"] or info["control_type_name"] in _INTERACTIVE_CONTROL_TYPES:
                    return info
                if walker is None:
                    break
                parent = walker.GetParentElement(cur)
                if not parent:
                    break
                parent_info = _element_to_dict(parent)
                if parent_info["control_type_name"] in _INTERACTIVE_CONTROL_TYPES or parent_info["automation_id"]:
                    return parent_info
                cur = parent
            return _element_to_dict(elem)
        except Exception as e:
            logger.debug("[UIALocator] ElementFromPoint failed: %s", e)
            return None

    @classmethod
    def _find_via_com(
        cls,
        hwnd: int,
        auto_id: str,
        name: str,
        control_type: str,
        class_name: str,
    ) -> dict[str, Any] | None:
        uia = _get_uia_com()
        if uia is None:
            return None
        try:
            root = uia.ElementFromHandle(ctypes.c_void_p(hwnd))
            if not root:
                return None

            # Fast C++ FindFirst with AND-condition
            conds: list[Any] = []
            if auto_id:
                conds.append(_create_prop_cond(uia, UIA_AutomationIdPropertyId, auto_id, ignore_case=True))
            if name:
                conds.append(_create_prop_cond(uia, UIA_NamePropertyId, name, ignore_case=True))
            if control_type in UIA_CONTROL_TYPES:
                conds.append(_create_prop_cond(uia, UIA_ControlTypePropertyId, UIA_CONTROL_TYPES[control_type]))

            if conds and not class_name:
                combined = conds[0]
                for c in conds[1:]:
                    combined = uia.CreateAndCondition(combined, c)
                hit = root.FindFirst(TreeScope_Descendants, combined)
                if hit:
                    return _element_to_dict(hit)

            # Bounded ControlViewWalker fallback for substring / class matching
            walker = uia.ControlViewWalker
            if not walker:
                return None
            budget = [500]
            deadline = time.monotonic() + 1.2
            return cls._walk_bounded(walker, root, auto_id, name, control_type, class_name, 0, budget, deadline)
        except Exception as e:
            logger.debug("[UIALocator] COM query failed: %s", e)
            return None

    @classmethod
    def _walk_bounded(
        cls,
        walker: Any,
        elem: Any,
        auto_id: str,
        name: str,
        control_type: str,
        class_name: str,
        depth: int,
        budget: list[int],
        deadline: float,
    ) -> dict[str, Any] | None:
        if depth > 12 or budget[0] <= 0 or not elem or time.monotonic() > deadline:
            return None
        budget[0] -= 1
        try:
            cur_name = str(elem.CurrentName or "")
            cur_id = str(elem.CurrentAutomationId or "")
            cur_class = str(elem.CurrentClassName or "")
            cur_type = int(elem.CurrentControlType or 0)

            ok = True
            if auto_id and auto_id.lower() != cur_id.lower():
                ok = False
            if ok and name and name.lower() not in cur_name.lower():
                ok = False
            if ok and class_name and class_name.lower() not in cur_class.lower():
                ok = False
            if ok and control_type in UIA_CONTROL_TYPES and cur_type != UIA_CONTROL_TYPES[control_type]:
                ok = False
            if ok and any((auto_id, name, class_name, control_type)):
                return _element_to_dict(elem)

            child = walker.GetFirstChildElement(elem)
            while child and budget[0] > 0 and time.monotonic() <= deadline:
                res = cls._walk_bounded(walker, child, auto_id, name, control_type, class_name, depth + 1, budget, deadline)
                if res is not None:
                    return res
                child = walker.GetNextSiblingElement(child)
        except Exception as e:
            logger.debug("[UIALocator] Bounded walk error: %s", e)
        return None

    @classmethod
    def get_element_text(
        cls,
        locator: Mapping[str, Any],
        window_title: str = "",
        timeout_s: float = 1.5,
    ) -> str:
        elem = cls.find_element(locator, window_title=window_title, timeout_s=timeout_s)
        if not elem:
            return ""
        com_elem = elem.get("com_elem")
        core_mod = getattr(_local_com, "core_mod", None)
        if com_elem is not None and core_mod is not None:
            try:
                pattern = com_elem.GetCurrentPattern(UIA_ValuePatternId)
                if pattern:
                    val_pattern = pattern.QueryInterface(core_mod.IUIAutomationValuePattern)
                    if val_pattern:
                        return str(val_pattern.CurrentValue or "").strip()
            except Exception as e:
                logger.debug("[UIALocator] ValuePattern get error: %s", e)
        hwnd = int(elem.get("hwnd") or 0)
        if hwnd and sys.platform == "win32":
            u32 = ctypes.windll.user32
            length = u32.SendMessageW(hwnd, 0x000E, 0, 0)
            if length > 0:
                buff = ctypes.create_unicode_buffer(length + 1)
                u32.SendMessageW(hwnd, 0x000D, length + 1, buff)
                if buff.value.strip():
                    return buff.value.strip()
        return str(elem.get("name") or "").strip()

    @classmethod
    def set_element_text(
        cls,
        locator: Mapping[str, Any],
        text: str,
        window_title: str = "",
        timeout_s: float = 1.5,
    ) -> bool:
        elem = cls.find_element(locator, window_title=window_title, timeout_s=timeout_s)
        if not elem:
            return False
        com_elem = elem.get("com_elem")
        core_mod = getattr(_local_com, "core_mod", None)
        if com_elem is not None and core_mod is not None:
            try:
                pattern = com_elem.GetCurrentPattern(UIA_ValuePatternId)
                if pattern:
                    val_pattern = pattern.QueryInterface(core_mod.IUIAutomationValuePattern)
                    if val_pattern:
                        val_pattern.SetValue(str(text))
                        return True
            except Exception as e:
                logger.debug("[UIALocator] ValuePattern set error: %s", e)
        hwnd = int(elem.get("hwnd") or 0)
        if hwnd and sys.platform == "win32":
            buff = ctypes.create_unicode_buffer(str(text))
            return bool(ctypes.windll.user32.SendMessageW(hwnd, 0x000C, 0, buff))
        return False

    @classmethod
    def click_element(
        cls,
        locator: Mapping[str, Any],
        window_title: str = "",
        timeout_s: float = 1.5,
    ) -> bool:
        elem = cls.find_element(locator, window_title=window_title, timeout_s=timeout_s)
        if not elem:
            return False
        com_elem = elem.get("com_elem")
        core_mod = getattr(_local_com, "core_mod", None)
        if com_elem is not None and core_mod is not None:
            try:
                pattern = com_elem.GetCurrentPattern(UIA_InvokePatternId)
                if pattern:
                    inv = pattern.QueryInterface(core_mod.IUIAutomationInvokePattern)
                    if inv:
                        inv.Invoke()
                        return True
            except Exception as e:
                logger.debug("[UIALocator] InvokePattern error: %s", e)
        hwnd = int(elem.get("hwnd") or 0)
        if hwnd and sys.platform == "win32":
            ctypes.windll.user32.SendMessageW(hwnd, 0x00F5, 0, 0)  # BM_CLICK
            return True
        center = elem.get("center")
        if center and sys.platform == "win32":
            from core.computer_use.input import send_click

            return send_click(center[0], center[1])
        return False

    @classmethod
    def is_element_visible(
        cls,
        locator: Mapping[str, Any],
        window_title: str = "",
        timeout_s: float = 0.5,
    ) -> bool:
        return cls.find_element(locator, window_title=window_title, timeout_s=timeout_s) is not None

    @staticmethod
    def _inspect_child_windows(
        parent_hwnd: int,
        auto_id: str,
        name: str,
        control_type: str,
        class_name: str,
    ) -> dict[str, Any] | None:
        if sys.platform != "win32":
            return None
        from ctypes import wintypes

        u32 = ctypes.windll.user32
        matched: dict[str, Any] | None = None

        def enum_child_cb(child_h: int, _lparam: int) -> bool:
            nonlocal matched
            cls_buff = ctypes.create_unicode_buffer(256)
            u32.GetClassNameW(child_h, cls_buff, 256)
            cur_class = cls_buff.value

            txt_buff = ctypes.create_unicode_buffer(512)
            u32.GetWindowTextW(child_h, txt_buff, 512)
            cur_text = txt_buff.value

            ctrl_id = str(u32.GetDlgCtrlID(child_h))
            if auto_id and auto_id.lower() not in (ctrl_id.lower(), cur_text.lower()):
                return True
            if name and name.lower() not in cur_text.lower():
                return True
            if class_name and class_name.lower() not in cur_class.lower():
                return True
            if control_type == "button" and "button" not in cur_class.lower():
                return True
            if control_type == "edit" and "edit" not in cur_class.lower():
                return True

            rect = wintypes.RECT()
            u32.GetWindowRect(child_h, ctypes.byref(rect))
            matched = {
                "hwnd": int(child_h),
                "name": cur_text,
                "automation_id": ctrl_id,
                "class_name": cur_class,
                "control_type_name": control_type,
                "rect": {"left": rect.left, "top": rect.top, "right": rect.right, "bottom": rect.bottom},
                "center": ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2),
            }
            return False

        wnd_enum = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        u32.EnumChildWindows(parent_hwnd, wnd_enum(enum_child_cb), 0)
        return matched
