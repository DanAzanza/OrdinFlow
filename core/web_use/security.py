"""Pure security guards for URLs, CDP endpoints, uploads, draft-only mode, and browser profiles (Layer 0)."""

from __future__ import annotations

import getpass
import hashlib
import os
import re
import sys
import unicodedata
import urllib.parse
from collections.abc import Sequence
from pathlib import Path

from core.utils import RESERVED_WIN_NAMES, is_within_allowed_roots, is_within_base, safe_join_path, sanitize_safe_path
from core.web_use.models import DEFAULT_FORBIDDEN_SUBMIT_TERMS, WebSecurityError

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\s]")
_WHITESPACE_RE = re.compile(r"\s+")
_ALLOWED_WEB_SCHEMES: frozenset[str] = frozenset({"https", "http"})
_ALLOWED_CDP_SCHEMES: frozenset[str] = frozenset({"http", "https", "ws", "wss"})


def _normalize_host(raw_host: str) -> str:
    """Normalizes a hostname or IPv6 literal to lowercase ASCII IDNA; raises on malformed values."""
    if not raw_host or "\\" in raw_host or _CONTROL_OR_SPACE_RE.search(raw_host):
        raise WebSecurityError(f"Malformed hostname: {raw_host!r}")
    host = raw_host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ".." in host or not host:
        raise WebSecurityError(f"Malformed hostname: {raw_host!r}")
    if host.endswith("."):
        host = host[:-1]
    if not host:
        raise WebSecurityError(f"Malformed hostname: {raw_host!r}")
    if ":" in host:
        # IPv6 literal (e.g. ::1)
        return host.lower()
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError as e:
        raise WebSecurityError(f"Invalid IDN hostname: {raw_host!r}") from e


def sanitize_url_for_log(url: str) -> str:
    """Removes userinfo, query strings, params, and fragments for PII/token-safe logging."""
    if not isinstance(url, str) or not url.strip():
        return ""
    raw = url.strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
        if not parsed.scheme:
            return raw.split("?", 1)[0].split("#", 1)[0]
        if not parsed.hostname:
            return f"{parsed.scheme.lower()}://<redacted>"
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port_part = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme.lower()}://{host}{port_part}{parsed.path}"
    except ValueError:
        return "<invalid-url>"


def _validate_allowlist_entries(allowed_hosts: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    for entry in allowed_hosts:
        if not isinstance(entry, str):
            continue
        item = entry.strip().lower()
        if not item:
            continue
        if item in ("*", "*.*") or item.startswith("*.") and not item[2:].strip("."):
            raise WebSecurityError(f"Overly broad host wildcard rejected: {entry!r}")
        if item.startswith("*."):
            suffix = _normalize_host(item[2:])
            cleaned.append(f"*.{suffix}")
        elif "*" in item:
            raise WebSecurityError(f"Unsupported host wildcard pattern: {entry!r}")
        else:
            cleaned.append(_normalize_host(item))
    return cleaned


def host_matches_allowlist(host: str, allowed_hosts: Sequence[str]) -> bool:
    """Returns True when normalized `host` matches an exact entry or strict `*.domain` wildcard."""
    norm_host = _normalize_host(host)
    normalized_entries = _validate_allowlist_entries(allowed_hosts)
    for entry in normalized_entries:
        if entry.startswith("*."):
            suffix = entry[1:]  # leading dot, e.g. ".example.de"
            if norm_host.endswith(suffix) and len(norm_host) > len(suffix):
                return True
        elif norm_host == entry:
            return True
    return False


def validate_url(url: str, allowed_hosts: Sequence[str] | None = None) -> str:
    """Validates a web URL against scheme, syntax, loopback-HTTP, and host allowlist rules."""
    if not isinstance(url, str) or not url.strip():
        raise WebSecurityError("Web URL must be a non-empty string.")
    raw = url.strip()
    if "\\" in raw or _CONTROL_OR_SPACE_RE.search(raw):
        raise WebSecurityError(f"Web URL contains forbidden characters: {sanitize_url_for_log(raw)}")

    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError as e:
        raise WebSecurityError(f"Malformed web URL: {sanitize_url_for_log(raw)}") from e

    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_WEB_SCHEMES:
        raise WebSecurityError(f"URL scheme {scheme!r} is not allowed (only https:// or loopback http://).")
    if parsed.username is not None or parsed.password is not None:
        raise WebSecurityError(f"Embedded credentials in URL are forbidden: {sanitize_url_for_log(raw)}")
    if not parsed.hostname:
        raise WebSecurityError(f"Web URL is missing a hostname: {sanitize_url_for_log(raw)}")
    if port is not None and not (1 <= port <= 65535):
        raise WebSecurityError(f"Invalid URL port: {port}")

    host = _normalize_host(parsed.hostname)
    if scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise WebSecurityError(f"Plain http:// is only allowed on loopback hosts (got {host!r}).")

    if allowed_hosts is not None:
        entries = _validate_allowlist_entries(allowed_hosts)
        if not entries:
            raise WebSecurityError("allowed_hosts must contain at least one valid host entry.")
        if not host_matches_allowlist(host, entries):
            raise WebSecurityError(
                f"Host {host!r} is not permitted by allowed_hosts ({sanitize_url_for_log(raw)})."
            )
    return raw


def validate_loopback_cdp_url(url: str) -> str:
    """Validates a Chrome DevTools Protocol URL strictly confined to loopback with explicit port."""
    if not isinstance(url, str) or not url.strip():
        raise WebSecurityError("CDP URL must be a non-empty loopback URL.")
    raw = url.strip()
    if "\\" in raw or _CONTROL_OR_SPACE_RE.search(raw):
        raise WebSecurityError("CDP URL contains forbidden characters.")

    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError as e:
        raise WebSecurityError("Malformed CDP URL.") from e

    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_CDP_SCHEMES:
        raise WebSecurityError(f"CDP URL scheme {scheme!r} is not allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise WebSecurityError("CDP URL must not contain embedded credentials.")
    if parsed.query or parsed.fragment:
        raise WebSecurityError("CDP URL must not contain query strings or fragments.")
    if not parsed.hostname:
        raise WebSecurityError("CDP URL is missing a hostname.")

    host = _normalize_host(parsed.hostname)
    if host not in _LOOPBACK_HOSTS:
        raise WebSecurityError(f"CDP URL must target loopback (127.0.0.1, localhost, or ::1); got {host!r}.")
    if port is None or not (1 <= port <= 65535):
        raise WebSecurityError("CDP URL must specify an explicit port between 1 and 65535.")
    return raw


def validate_upload_files(
    paths: Sequence[str | Path],
    allowed_roots: Sequence[str | Path] | None = None,
) -> list[str]:
    """Validates, confines (allow_desktop=False), rejects symlinks/sidecars, and deduplicates uploads."""
    if not paths:
        raise WebSecurityError("No upload files provided.")

    roots_list = list(allowed_roots) if allowed_roots is not None else None
    validated: list[str] = []
    seen: set[str] = set()

    for raw_item in paths:
        raw_str = str(raw_item or "").strip()
        if not raw_str:
            raise WebSecurityError("Upload file path must not be empty.")
        is_safe, clean_path = sanitize_safe_path(raw_str)
        if not is_safe or not clean_path:
            raise WebSecurityError(f"Upload file path failed security sanitization: {raw_str!r}")

        candidate = Path(clean_path)
        if candidate.is_symlink():
            raise WebSecurityError(f"Refusing to upload symlinked file: {raw_str!r}")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as e:
            raise WebSecurityError(f"Upload file does not exist or cannot be resolved: {raw_str!r}") from e

        if not resolved.is_file():
            raise WebSecurityError(f"Upload target is not a regular file: {resolved}")
        if resolved.stem.upper() in RESERVED_WIN_NAMES:
            raise WebSecurityError(f"Upload filename is a reserved Windows device name: {resolved.name!r}")

        lower_name = resolved.name.lower()
        if (
            lower_name in (".case.json", ".approved", "desktop.ini")
            or lower_name.startswith(".case.json.")
            or lower_name.endswith(".meta")
        ):
            raise WebSecurityError(f"Refusing to upload internal metadata sidecar: {resolved.name!r}")

        if not is_within_allowed_roots(resolved, allowed_roots=roots_list, allow_desktop=False):
            raise WebSecurityError(f"Upload file is outside allowed roots: {resolved}")

        resolved_str = str(resolved)
        if resolved_str not in seen:
            seen.add(resolved_str)
            validated.append(resolved_str)

    return validated


_INVISIBLE_FORMAT_RE = re.compile(r"[\u00ad\u200b\u200c\u200d\ufeff]")


def _normalize_guard_text(text: str) -> str:
    cleaned = _INVISIBLE_FORMAT_RE.sub("", unicodedata.normalize("NFKC", text))
    return _WHITESPACE_RE.sub(" ", cleaned).strip().lower()


def check_draft_only_guard(
    label_parts: Sequence[str],
    forbidden_terms: Sequence[str] = DEFAULT_FORBIDDEN_SUBMIT_TERMS,
) -> tuple[bool, str]:
    """Checks element labels/attributes against forbidden submit terms (draft-only safety guard)."""
    normalized_terms = [_normalize_guard_text(t) for t in forbidden_terms if isinstance(t, str) and t.strip()]
    if not normalized_terms:
        return False, ""

    for part in label_parts:
        if not isinstance(part, str) or not part.strip():
            continue
        norm_part = _normalize_guard_text(part)
        for term in normalized_terms:
            if term in norm_part:
                return True, term
    return False, ""


def validate_profile_name(profile_name: str) -> str:
    """Validates a browser profile identifier against strict safe-character and reserved-name rules."""
    clean = str(profile_name or "").strip()
    if not _PROFILE_NAME_RE.fullmatch(clean):
        raise WebSecurityError(
            f"Invalid browser profile name {profile_name!r} (allowed: 1-64 chars of A-Z, a-z, 0-9, _, -)."
        )
    if clean.upper() in RESERVED_WIN_NAMES:
        raise WebSecurityError(f"Browser profile name {clean!r} is a reserved Windows device name.")
    return clean


def resolve_browser_profile_dir(
    profile_name: str = "default",
    *,
    base_dir: str | Path | None = None,
) -> Path:
    """Resolves a user-isolated persistent browser profile directory."""
    clean_name = validate_profile_name(profile_name)
    user_hash = hashlib.sha256(getpass.getuser().lower().encode("utf-8")).hexdigest()[:12]

    if base_dir is not None:
        root_dir = Path(base_dir).resolve()
    elif sys.platform == "win32":
        appdata = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        root_dir = Path(appdata) / "OrdinFlow" / "browser_profiles" / user_hash
    else:
        root_dir = Path.home() / ".local" / "share" / "ordinflow" / "browser_profiles" / user_hash

    joined = safe_join_path(str(root_dir), clean_name)
    if not joined or not is_within_base(joined, str(root_dir)):
        raise WebSecurityError(f"Browser profile directory escaped base root: {clean_name!r}")
    return Path(joined).resolve()
