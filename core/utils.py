import logging
import os
import re
import shutil
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
import uuid

logger = logging.getLogger(__name__)

# ── In-memory log handler for web dashboard buffering ──


class MemoryLogHandler(logging.Handler):
    def __init__(self, max_records: int = 3000):
        super().__init__()
        self.records: deque[dict[str, Any]] = deque(maxlen=max_records)
        self._lock: threading.Lock = threading.Lock()
        self.seq_id = 0
        self._initialized_from_file = False

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            entry: dict[str, Any] | None = None
            with self._lock:
                self.seq_id += 1
                entry = {
                    "id": self.seq_id,
                    "level": record.levelname,
                    "message": msg,
                    "time": time.strftime("%H:%M:%S", time.localtime(record.created)),
                }
                self.records.append(entry)
            if entry is not None:
                try:
                    from core.state import event_broadcaster

                    event_broadcaster.broadcast({"type": "log", "data": entry})
                except (ConnectionError, RuntimeError, OSError):
                    pass
        except Exception:
            self.handleError(record)

    def load_initial_from_file(self, log_path: str = "main.log", limit: int = 500) -> None:
        """Populates the in-memory ring buffer with recent historical lines from log file."""
        if not os.path.exists(log_path):
            base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            candidate = os.path.join(base_dir, log_path)
            if os.path.exists(candidate):
                log_path = candidate
            else:
                self._initialized_from_file = True
                return
        try:
            recent: list[str] = []
            backup_candidate = f"{log_path}.1"
            with open(log_path, encoding="utf-8", errors="replace") as f:
                recent = list(deque(f, maxlen=limit))

            if len(recent) < limit and os.path.exists(backup_candidate):
                try:
                    remaining = limit - len(recent)
                    with open(backup_candidate, encoding="utf-8", errors="replace") as bf:
                        prev_lines = list(deque(bf, maxlen=remaining))
                        recent = prev_lines + recent
                except OSError:
                    pass
            parsed: list[dict[str, Any]] = []
            for line in recent:
                line_str = line.strip()
                if not line_str:
                    continue
                p = line_str.split(" ", 3)
                if len(p) >= 4 and p[2].startswith("[") and p[2].endswith("]"):
                    tm = p[1].split(",")[0]
                    lvl = p[2][1:-1]
                    msg = p[3]
                    parsed.append({"level": lvl, "message": msg, "time": tm})
                else:
                    parsed.append({"level": "INFO", "message": line_str, "time": ""})

            with self._lock:
                for item in parsed:
                    self.seq_id += 1
                    item["id"] = self.seq_id
                    self.records.append(item)
                self._initialized_from_file = True
        except Exception as e:
            logger.debug("Could not pre-load logs from file: %s", e)
            self._initialized_from_file = True

    def get_logs(self, since_id: int = 0, limit: int = 300) -> tuple[list[dict[str, Any]], int]:
        if not self._initialized_from_file:
            self.load_initial_from_file()
        with self._lock:
            if since_id == 0:
                logs = list(self.records)[-limit:]
            else:
                logs = [r for r in self.records if int(r["id"]) > since_id][:limit]
            return logs, self.seq_id

    def clear(self) -> None:
        with self._lock:
            self.records.clear()
            self.seq_id = 0
            self._initialized_from_file = True


memory_log_handler = MemoryLogHandler()


_RE_INVALID_PATH_CHARS = re.compile(r'[\\/*?:"<>|]')


MISSING_PLACEHOLDER = "----"

_MISSING_VALUES = frozenset(
    [
        "NONE",
        "NULL",
        "UNKNOWN",
        "",
        "[MISSING]",
        "MISSING",
        "NA",
        "N/A",
        "N.A.",
        "-",
        "NO INFORMATION",
        "----",
    ]
)


_RESERVED_WIN_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    "COM1",
    "COM2",
    "COM3",
    "COM4",
    "COM5",
    "COM6",
    "COM7",
    "COM8",
    "COM9",
    "LPT1",
    "LPT2",
    "LPT3",
    "LPT4",
    "LPT5",
    "LPT6",
    "LPT7",
    "LPT8",
    "LPT9",
}


def is_bool_value(val: Any) -> bool:
    """Generically checks whether a value represents an explicit boolean."""
    if isinstance(val, bool):
        return True
    if isinstance(val, str) and val.strip().lower() in (
        "true",
        "false",
        "yes",
        "no",
        "ja",
        "nein",
    ):
        return True
    return False


def to_bool_value(val: Any) -> bool:
    """Generically converts a string or boolean value to a Python bool."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "ja")
    return bool(val)


def sanitize_filename(text: str, fallback: str = "UNKNOWN") -> str:
    """Sanitizes a string for safe use in file and directory names."""
    if not text:
        return fallback
    clean = re.sub(r'[\x00-\x1f\\/*?:"<>|]', "", str(text)).strip()
    clean = clean.strip(". ")
    if not clean:
        return fallback
    if clean.upper() in _RESERVED_WIN_NAMES:
        return f"_{clean}"
    return clean.replace("__", "_").replace("--", "-").strip()


def clean_path_component(text: str) -> str:
    """Strips characters from text that are invalid or disruptive in the Windows filesystem (e.g. square brackets)."""
    return sanitize_filename(text, fallback="UNKNOWN")


def clean_template_result(text: str, delimiter: str = "__") -> str:
    """Cleans multiple spaces, spaces before commas, and orphaned delimiters after a template substitution."""
    if not text:
        return ""
    if text == "----":
        return "----"
    cleaned = re.sub(r" +", " ", str(text))
    cleaned = re.sub(r" +,", ",", cleaned)
    # Sanitize the active delimiter at start, end, and for doubled delimiters
    if delimiter:
        escaped = re.escape(delimiter)
        # Protect the placeholder "----" with a token without underscores/hyphens
        placeholder_mask = "QQQMISSINGPLACEHOLDERQQQ"
        cleaned = cleaned.replace("----", placeholder_mask)
        cleaned = re.sub(f"{escaped}(?:{escaped})+", delimiter, cleaned)
        cleaned = re.sub(f"(?:{escaped})+$", "", cleaned)
        cleaned = re.sub(f"^{escaped}+", "", cleaned)
        cleaned = cleaned.replace(placeholder_mask, "----")
    return cleaned.strip()


def is_missing_value(val: Any) -> bool:
    """Checks whether a value is empty or contains a typical AI placeholder (e.g. NA, N/A, [MISSING])."""
    if not val:
        return True
    s = str(val).strip().upper()
    if s in _MISSING_VALUES:
        return True
    if "MISSING" in s:
        return True
    return False


def clean_extracted_value(val: Any) -> str:
    """Cleans extracted values of known OCR errors (such as dotless i)."""
    if not val:
        return "----"
    s = str(val).strip()
    s = s.replace("\u0131", "i")  # Turkish/OCR dotless i -> i
    return s


def format_result(res: dict, include_missing: bool = True) -> str:
    """Formats the result dictionary for clean log output with all extracted fields."""
    if not res:
        return "No data"
    ignore_keys = {"pages", "page_results", "b64_img", "raw_text", "images"}
    parts = []
    for k, val in res.items():
        if k in ignore_keys or isinstance(val, (dict, list)):
            continue
        if include_missing or (val and not is_missing_value(val)):
            parts.append(f"{k}='{val}'")
    return ", ".join(parts) if parts else "No extracted fields"


def is_file_locked(filepath: str) -> bool:
    """Checks whether a file is exclusively locked by another process, unreadable, or actively being written."""
    if not os.path.exists(filepath):
        return False
    try:
        with open(filepath, "rb"):
            pass
    except (OSError, PermissionError):
        return True

    # On Windows, check for active write handles / sharing violations if file is writable
    if sys.platform == "win32" and os.access(filepath, os.W_OK):
        try:
            fd = os.open(filepath, os.O_RDWR | os.O_BINARY)
            os.close(fd)
        except PermissionError:
            return True
        except OSError:
            pass

    return False


def _is_file_ready(filepath: str, is_pdf: bool) -> bool:
    """Checks whether a file is unlocked, non-empty, and structurally valid."""
    if is_file_locked(filepath):
        return False
    try:
        if os.path.getsize(filepath) <= 0:
            return False
    except OSError:
        return False

    if not is_pdf:
        return True

    try:
        import fitz

        with fitz.open(filepath) as doc:
            return len(doc) > 0 and not doc.is_closed
    except Exception as e:
        logger.debug("PDF not structurally complete yet: %s", e)
        return False


def wait_until_unlocked(filepath: str, retries: int = 6, delay: float = 0.5) -> bool:
    """Patiently waits until a file is no longer locked, non-empty, and structurally ready."""
    if not os.path.exists(filepath):
        return False

    filename = os.path.basename(filepath)
    is_pdf = filepath.lower().endswith(".pdf")

    for attempt in range(retries):
        if _is_file_ready(filepath, is_pdf):
            return True

        if attempt < retries - 1:
            logger.info(
                f"[*] File '{filename}' is still writing or locked. "
                f"Waiting {delay}s (attempt {attempt + 1}/{retries})..."
            )
            time.sleep(delay)

    # Final fallback check if retries exhausted
    return _is_file_ready(filepath, is_pdf)


def safe_move(src: str, dst: str, retries: int = 3, delay: float = 2.0) -> bool:
    for attempt in range(retries):
        try:
            shutil.move(src, dst)
            return True
        except PermissionError:
            if attempt < retries - 1:
                logger.warning(f"[*] File locked, retrying {attempt + 1}/{retries} for {src}...")
                time.sleep(delay)
    raise PermissionError(f"File could not be moved: {src}")


def safe_copy(src: str, dst: str, retries: int = 4, delay: float = 0.5) -> bool:
    """Safely copies a file into the destination path with atomic replace and retry logic against Windows locks."""
    dst_dir = os.path.dirname(dst)
    if dst_dir:
        os.makedirs(dst_dir, exist_ok=True)
    tmp_dst = f"{dst}.{uuid.uuid4().hex}.tmp"
    try:
        shutil.copy2(src, tmp_dst)
        for attempt in range(1, retries + 1):
            try:
                os.replace(tmp_dst, dst)
                return True
            except (PermissionError, OSError) as e:
                if attempt < retries:
                    time.sleep(delay * attempt)
                else:
                    logger.warning(f"[!] Error replacing temp copy '{tmp_dst}' -> '{dst}': {e}")
                    raise
    finally:
        if os.path.exists(tmp_dst):
            try:
                os.remove(tmp_dst)
            except OSError:
                pass
    return False


def deduplicate_path(target_filepath: str, max_attempts: int = 10_000) -> str:
    """Ensures target_filepath does not collide with existing files by appending an incrementing or timestamp suffix.

    Handles Windows path normalization, sidecars, and bounds iteration against runaway I/O loops.
    """
    if not target_filepath:
        return ""

    target_filepath = os.path.normpath(target_filepath)
    if not os.path.exists(target_filepath):
        return target_filepath

    # Handle .meta sidecars cleanly to avoid orphaned metadata
    is_meta = target_filepath.lower().endswith(".meta")
    if is_meta:
        core_path = target_filepath[:-5]
        core_base, core_ext = os.path.splitext(core_path)
        base = core_base
        ext = f"{core_ext}.meta"
    else:
        base, ext = os.path.splitext(target_filepath)

    ts = int(time.time())
    candidate = f"{base}_{ts}{ext}"
    if not os.path.exists(candidate):
        return candidate

    counter = 1
    while counter <= max_attempts:
        candidate = f"{base}_{ts}_{counter}{ext}"
        if not os.path.exists(candidate):
            return candidate
        counter += 1

    raise RuntimeError(
        f"Exhausted {max_attempts} attempts deduplicating path: {target_filepath}"
    )


def init_windows_dpi_awareness() -> None:
    """Configures Per-Monitor V2 DPI awareness on Windows with progressive fallbacks."""
    if sys.platform == "win32":
        try:
            import ctypes

            u32 = getattr(ctypes.windll, "user32", None)
            shcore = getattr(ctypes.windll, "shcore", None)
            if u32 and hasattr(u32, "SetProcessDpiAwarenessContext"):
                u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
                return
            if shcore and hasattr(shcore, "SetProcessDpiAwareness"):
                shcore.SetProcessDpiAwareness(2)
                return
            if u32 and hasattr(u32, "SetProcessDPIAware"):
                u32.SetProcessDPIAware()
        except Exception as e:
            logger.debug("[Utils] DPI awareness init error: %s", e)


def send_to_trash(path: str) -> bool:
    """Moves a file or directory to the OS recycle bin (Windows Recycle Bin / trash).

    Returns True if successfully trashed or False if path does not exist or failed.
    """
    if not os.path.exists(path):
        return False

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", wintypes.WORD),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", wintypes.LPVOID),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        fo_delete = 0x0003
        fof_allowundo = 0x0040
        fof_noconfirmation = 0x0010
        fof_silent = 0x0004
        fof_noerrorui = 0x0400

        abs_path = os.path.abspath(path)
        p_from = abs_path + "\0\0"
        fileop = SHFILEOPSTRUCTW()
        fileop.hwnd = None
        fileop.wFunc = fo_delete
        fileop.pFrom = p_from
        fileop.pTo = None
        fileop.fFlags = fof_allowundo | fof_noconfirmation | fof_silent | fof_noerrorui
        shell32 = ctypes.windll.shell32
        shell32.SHFileOperationW.argtypes = [ctypes.c_void_p]
        shell32.SHFileOperationW.restype = ctypes.c_int
        res = shell32.SHFileOperationW(ctypes.byref(fileop))
        return res == 0
    else:
        try:
            import send2trash

            send2trash.send2trash(path)
            return True
        except ImportError:
            if os.path.isdir(path):
                import shutil

                shutil.rmtree(path)
            else:
                os.remove(path)
            return True


def trash_source_with_meta(filepath: str) -> None:
    """Moves the source file and its associated .meta sidecar file to the Recycle Bin."""
    try:
        if os.path.exists(filepath):
            send_to_trash(filepath)
        meta_path = filepath + ".meta"
        if os.path.exists(meta_path):
            send_to_trash(meta_path)
    except Exception as e:
        logger.warning(f"[!] Error moving source file to trash '{filepath}': {e}")


def remove_source_with_meta(filepath: str, retries: int = 3, delay: float = 0.5) -> bool:
    """Deletes the source file and its associated .meta sidecar file with retries."""
    success = True
    for attempt in range(1, max(retries, 1) + 1):
        try:
            if os.path.exists(filepath):
                os.remove(filepath)
            meta_path = filepath + ".meta"
            if os.path.exists(meta_path):
                os.remove(meta_path)
            success = True
            break
        except OSError as e:
            success = False
            if attempt < retries:
                time.sleep(delay)
            else:
                logger.warning(f"[!] Error deleting source file '{filepath}' after {retries} attempts: {e}")
    return success and not os.path.exists(filepath)


def cleanup_empty_folder(folder_path: str, stop_at: str | None = None) -> None:
    """Recursively deletes empty directory and parent directories upwards up to stop_at."""
    if not folder_path or not isinstance(folder_path, str):
        return

    is_safe, clean_folder = sanitize_safe_path(folder_path)
    if not is_safe or not clean_folder:
        return

    if stop_at:
        if not is_within_base(clean_folder, stop_at):
            return
        stop_p = Path(stop_at).resolve()
    else:
        stop_p = None

    cur_p = Path(clean_folder).resolve()

    while cur_p.is_dir():
        if stop_p and (cur_p == stop_p or not is_within_base(cur_p, stop_p)):
            break
        try:
            entries = list(cur_p.iterdir())
            def _is_auxiliary(entry: Path) -> bool:
                if not entry.is_file():
                    return False
                lower = entry.name.lower()
                return (
                    lower.endswith(".meta")
                    or lower in {"desktop.ini", ".case.json", ".approved"}
                    or lower.startswith(".case.json.")
                )

            doc_files = [f for f in entries if not _is_auxiliary(f)]
            if not doc_files:
                for f in entries:
                    try:
                        f.unlink(missing_ok=True)
                    except OSError as e:
                        logger.debug("[Utils] Could not remove auxiliary file %s: %s", f, e)
                cur_p.rmdir()
                logger.info("[+] Deleted empty folder: %s", cur_p)
                cur_p = cur_p.parent
            else:
                break
        except OSError as e:
            logger.debug("[Utils] Could not clean folder %s: %s", cur_p, e)
            break


def is_sensitive_credential_text(text: str, description: str = "") -> bool:
    """Checks if a string or description contains suspected credentials, passwords, or secret tokens."""
    if not text and not description:
        return False
    combined = f"{description} {text}".lower()
    pattern = r"\b(password|passwort|kennwort|geheim|secret|pin|api_key|token|access_key|auth_token|bearer)\b"
    return bool(re.search(pattern, combined))


def is_within_base(path: str | Path, base_dir: str | Path) -> bool:
    """Verifies that path resolves strictly inside base_dir, handling Win32 drive & case rules and UNC paths."""
    if not path or not base_dir:
        return False
    try:
        p = os.path.normcase(os.path.abspath(os.path.realpath(str(path))))
        base = os.path.normcase(os.path.abspath(os.path.realpath(str(base_dir))))
        if p == base:
            return True
        return os.path.commonpath([p, base]) == base
    except (ValueError, TypeError, OSError):
        return False


RESERVED_WIN_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)


def get_user_desktop_dir() -> str:
    """Returns user's Desktop directory path, resolving Windows Known Folder if available."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_byte * 8),
                ]

            # FOLDERID_Desktop = {B4BFCC3A-DB2C-424C-B029-7FE99A87C641}
            guid_desktop = _GUID(
                0xB4BFCC3A,
                0xDB2C,
                0x424C,
                (ctypes.c_byte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41),
            )
            path_ptr = ctypes.c_wchar_p()
            hr = ctypes.windll.shell32.SHGetKnownFolderPath(
                ctypes.byref(guid_desktop), 0, None, ctypes.byref(path_ptr)
            )
            if hr == 0 and path_ptr.value:
                resolved_desktop = str(path_ptr.value)
                ctypes.windll.ole32.CoTaskMemFree(path_ptr)
                return resolved_desktop
        except Exception as e:
            logger.debug("[get_user_desktop_dir] Failed resolving Windows Known Folder: %s", e)

    user_prof = os.environ.get("USERPROFILE", "") or os.path.expanduser("~")
    if user_prof:
        cand = os.path.join(user_prof, "Desktop")
        if os.path.exists(cand):
            return cand
    return os.path.expanduser("~/Desktop")


def _get_effective_allowed_roots(
    allowed_roots: list[str | Path] | None = None,
    allow_desktop: bool = False,
) -> list[str | Path]:
    if allowed_roots is not None:
        return [r for r in allowed_roots if r]
    import tempfile

    roots: list[str | Path] = [tempfile.gettempdir()]
    try:
        from core.state import DashboardState

        if DashboardState.config:
            if DashboardState.config.watch_dir:
                roots.append(DashboardState.config.watch_dir)
            if DashboardState.config.target_base_dir:
                roots.append(DashboardState.config.target_base_dir)
            bdir = DashboardState.config.base_dir
            if bdir and bdir != "." and os.path.isabs(bdir):
                roots.append(bdir)
    except (ImportError, AttributeError):
        pass
    if allow_desktop:
        dt = get_user_desktop_dir()
        if dt:
            roots.append(dt)
    return [r for r in roots if r]


def is_within_allowed_roots(
    path: str | Path,
    allowed_roots: list[str | Path] | None = None,
    allow_desktop: bool = False,
) -> bool:
    """Verifies that path is within any of the allowed application roots, tempdir, or optionally user desktop."""
    if not path:
        return False
    roots = _get_effective_allowed_roots(allowed_roots, allow_desktop)
    return any(is_within_base(path, r) for r in roots)


def resolve_confined_path(
    path: str | Path,
    allowed_roots: list[str | Path] | None = None,
    *,
    allow_desktop: bool = False,
    reject_symlink: bool = False,
) -> Path | None:
    """Sanitizes, normalizes, and confines `path` strictly within allowed roots before FS access."""
    is_safe, clean_path = sanitize_safe_path(str(path or ""))
    if not is_safe or not clean_path.strip():
        return None
    norm_abs = os.path.normpath(os.path.abspath(clean_path))
    if reject_symlink:
        parent_dir = os.path.dirname(norm_abs)
        leaf = os.path.basename(norm_abs)
        parent_real = os.path.normpath(os.path.realpath(parent_dir)) if parent_dir else ""
        norm_target = (
            os.path.normpath(os.path.join(parent_real, leaf))
            if (parent_real and leaf)
            else os.path.normpath(os.path.realpath(norm_abs))
        )
    else:
        norm_target = os.path.normpath(os.path.realpath(norm_abs))
    for root in _get_effective_allowed_roots(allowed_roots, allow_desktop):
        try:
            real_root = os.path.normpath(os.path.realpath(str(root)))
            if not is_within_base(norm_target, real_root):
                continue
            rel = os.path.relpath(norm_target, real_root)
            if rel.startswith("..") or os.path.isabs(rel):
                continue
            rebuilt = os.path.normpath(os.path.join(real_root, rel))
            prefix = real_root if real_root.endswith(os.sep) else real_root + os.sep
            if rebuilt != real_root and not rebuilt.startswith(prefix):
                continue
            if reject_symlink and os.path.islink(rebuilt):
                return None
            final_real = os.path.normpath(os.path.realpath(rebuilt))
            if final_real == real_root or final_real.startswith(prefix):
                return Path(final_real)
        except (ValueError, TypeError, OSError):
            continue
    return None


def safe_join_path(base_dir: str | Path, *subpaths: str) -> str | None:
    """Safely joins subpaths to base_dir, rejecting directory traversal and drive escapes."""
    try:
        base = Path(base_dir).resolve()
        clean_parts: list[str] = []
        for p in subpaths:
            if not p or not isinstance(p, str):
                continue
            # Block null bytes and control chars
            if "\x00" in p or "\r" in p or "\n" in p:
                return None
            # Strip drive specifiers and leading slashes/backslashes
            p_clean = re.sub(r"^[a-zA-Z]:", "", p).lstrip("/\\")
            clean_parts.append(p_clean)

        target = (base.joinpath(*clean_parts)).resolve()
        if target.is_relative_to(base):
            return str(target)
        return None
    except (ValueError, TypeError, RuntimeError):
        return None


def sanitize_safe_path(path: str) -> tuple[bool, str]:
    """Validates and sanitizes a file path against null bytes, traversal, and dangerous characters.

    Returns (is_safe, sanitized_normalized_path).
    """
    if not path or not isinstance(path, str):
        return True, ""

    # 1. Null byte check
    if "\x00" in path or "\r" in path or "\n" in path:
        logger.warning("[Security] Blocked path containing control characters: %r", path)
        return False, ""

    # 2. Directory traversal checks (reject '..' components)
    parts = re.split(r"[\\/]", path)
    if ".." in parts:
        logger.warning("[Security] Blocked path containing directory traversal sequence '..': %r", path)
        return False, ""

    # 3. Clean and normalize
    normalized = os.path.normpath(path.strip())
    return True, normalized


