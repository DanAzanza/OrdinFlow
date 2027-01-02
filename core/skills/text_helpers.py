"""Pure placeholder substitution and string modifier helpers for RPA skills."""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Mapping
from pathlib import PurePath, PureWindowsPath
from typing import Any

from core.utils import get_user_desktop_dir

logger = logging.getLogger(__name__)


def apply_string_modifier(val: str, modifier: str) -> str:
    """Applies string formatting modifiers to placeholder values."""
    mod = modifier.strip().lower()
    if not val:
        return ""

    if mod == "upper":
        return val.upper()
    if mod == "lower":
        return val.lower()
    if mod == "capitalize":
        return val.capitalize()
    if mod == "title":
        return val.title()
    if mod in ("nodots", "digits_only"):
        return re.sub(r"\D", "", val)
    if mod in ("slug", "clean_filename"):
        s = val.replace("ä", "ae").replace("Ä", "Ae")
        s = s.replace("ö", "oe").replace("Ö", "Oe")
        s = s.replace("ü", "ue").replace("Ü", "Ue")
        s = s.replace("ß", "ss")
        return re.sub(r"[^a-zA-Z0-9_-]", "_", s)
    if mod in ("filename", "basename", "stem", "ext", "extension", "parent", "folder"):
        p = PureWindowsPath(val) if ("\\" in val or ":" in val) else PurePath(val)
        if mod == "filename":
            return p.name
        if mod in ("basename", "stem"):
            return p.stem
        if mod in ("ext", "extension"):
            return p.suffix
        if mod in ("parent", "folder"):
            return str(p.parent)
    if mod.startswith("format:"):
        fmt = modifier.strip()[7:]
        clean_d = val.strip().replace("/", ".").replace("-", ".")
        parts = clean_d.split(".")
        try:
            if len(parts) == 3:
                if len(parts[0]) == 4:
                    y, m, d = parts[0], parts[1].zfill(2), parts[2].zfill(2)
                else:
                    d, m, y = parts[0].zfill(2), parts[1].zfill(2), parts[2]
                formats = {
                    "YYYYMMDD": f"{y}{m}{d}",
                    "DDMMYYYY": f"{d}{m}{y}",
                    "DD.MM.YYYY": f"{d}.{m}.{y}",
                    "DD-MM-YYYY": f"{d}-{m}-{y}",
                    "YYYY-MM-DD": f"{y}-{m}-{d}",
                    "DD.MM.YY": f"{d}.{m}.{y[-2:]}",
                }
                return formats.get(fmt, val)
        except (ValueError, TypeError, IndexError) as e:
            logger.debug("[TextHelpers] Date formatting failed for '%s': %s", val, e)

    return val


def substitute_placeholders(text: str, context: Mapping[str, Any]) -> str:
    """Dynamically substitutes `{placeholders}` with optional modifiers (e.g. `{Nachname|upper}`)."""
    if not isinstance(text, str) or "{" not in text:
        return text

    fullpath = str(context.get("document_fullpath", "") or "")
    derived: dict[str, Any] = {}
    for k, v in context.items():
        derived[k] = v
        clean_k = str(k).strip("{} ")
        if clean_k and clean_k not in derived:
            derived[clean_k] = v

    person_val = str(
        derived.get("Person") or derived.get("person") or derived.get("Patient") or derived.get("patient") or ""
    ).strip()
    if person_val and "," in person_val:
        parts = person_val.split(",", 1)
        derived.setdefault("Nachname", parts[0].strip())
        derived.setdefault("Vorname", parts[1].strip())
    elif person_val and " " in person_val:
        parts = person_val.split(" ", 1)
        derived.setdefault("Vorname", parts[0].strip())
        derived.setdefault("Nachname", parts[1].strip())

    if fullpath:
        p = PureWindowsPath(fullpath) if ("\\" in fullpath or ":" in fullpath) else PurePath(fullpath)
        derived.setdefault("document_filename", p.name)
        derived.setdefault("filename", p.name)
        derived.setdefault("document_basename", p.stem)
        derived.setdefault("basename", p.stem)
        derived.setdefault("document_extension", p.suffix)
        derived.setdefault("extension", p.suffix)
        derived.setdefault("document_parent", str(p.parent))
        derived.setdefault("case_folder", str(p.parent))
        derived.setdefault("target_folder", str(p.parent))

    now = time.localtime()
    derived.setdefault("Datum", time.strftime("%Y-%m-%d", now))
    derived.setdefault("date", time.strftime("%Y-%m-%d", now))
    derived.setdefault("Jahr", time.strftime("%Y", now))
    derived.setdefault("year", time.strftime("%Y", now))
    derived.setdefault("Monat", time.strftime("%m", now))
    derived.setdefault("month", time.strftime("%m", now))
    derived.setdefault("Tag", time.strftime("%d", now))
    derived.setdefault("day", time.strftime("%d", now))
    derived.setdefault("Zeit", time.strftime("%H-%M-%S", now))
    derived.setdefault("time", time.strftime("%H-%M-%S", now))

    user_prof = os.environ.get("USERPROFILE", "") or os.path.expanduser("~")
    if user_prof:
        derived.setdefault("userprofile", user_prof)
        derived.setdefault("USERPROFILE", user_prof)
    desktop_dir = get_user_desktop_dir()
    if desktop_dir:
        derived.setdefault("desktop", desktop_dir)
        derived.setdefault("Desktop", desktop_dir)

    lower_map = {k.lower(): v for k, v in derived.items() if isinstance(k, str)}

    def replace_match(match: re.Match[str]) -> str:
        raw_expr = match.group(1).strip()
        if "|" in raw_expr:
            key, modifier = (part.strip() for part in raw_expr.split("|", 1))
        else:
            key, modifier = raw_expr, ""
        if not re.match(r"^[\w\-]+$", key):
            return match.group(0)
        val = derived.get(key)
        if val is None and key in derived:
            val = derived[key]
        if val is None and key.lower() in lower_map:
            val = lower_map[key.lower()]
        str_val = str(val) if val is not None else ""
        return apply_string_modifier(str_val, modifier) if modifier else str_val

    return re.sub(r"\{([^{}]+)\}", replace_match, text)


__all__ = ["apply_string_modifier", "substitute_placeholders"]
