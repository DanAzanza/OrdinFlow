"""Case-level metadata sidecar (`.case.json`) storage, locking, and consolidation.

Pure field sanitization, merging, legacy unpacking, and context-precedence helpers live
in `core.case_metadata_fields` and are re-exported here as the single public module.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from core.case_metadata_fields import (
    CASE_META_SCHEMA_VERSION,
    build_case_file_meta_response,
    build_export_context,
    dedupe_skill_list,
    extract_doc_type_from_legacy_meta,
    extract_fields_from_legacy_meta,
    merge_fields,
    merge_history,
    normalize_history,
    sanitize_extracted_fields,
    union_skills,
)
from core.utils import is_within_base, resolve_confined_path

logger = logging.getLogger(__name__)

CASE_META_FILENAME = ".case.json"

_CASE_META_LOCK = threading.RLock()
_READ_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)
_REPLACE_RETRY_DELAYS = (0.05, 0.1, 0.25, 0.5, 1.0)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _parse_iso_timestamp(raw: Any) -> datetime.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt
    except ValueError:
        return None


def _new_case_payload() -> dict[str, Any]:
    return {
        "schema_version": CASE_META_SCHEMA_VERSION,
        "updated_at": _utc_now_iso(),
        "fields": {},
        "documents": {},
    }


def _normalize_document_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    raw_doc_type = entry.get("document_type") or entry.get("Document") or entry.get("Dokument") or "UNKNOWN"
    doc_type = str(raw_doc_type).strip() or "UNKNOWN"
    raw_fields = entry.get("fields")
    fields = sanitize_extracted_fields(raw_fields) if isinstance(raw_fields, Mapping) else {}
    routed_at = entry.get("routed_at")
    if not isinstance(routed_at, str) or not routed_at.strip():
        routed_at = _utc_now_iso()
    return {
        "document_type": doc_type,
        "fields": fields,
        "routed_at": routed_at,
        "executed_skills": dedupe_skill_list(entry.get("executed_skills")),
        "skill_execution_history": normalize_history(entry.get("skill_execution_history")),
    }


def _normalize_case_payload(data: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        return _new_case_payload()

    raw_fields = data.get("fields")
    fields = sanitize_extracted_fields(raw_fields) if isinstance(raw_fields, Mapping) else {}

    raw_docs = data.get("documents")
    documents: dict[str, Any] = {}
    if isinstance(raw_docs, Mapping):
        for fname, entry in raw_docs.items():
            if not isinstance(fname, str) or not fname or not isinstance(entry, Mapping):
                continue
            documents[fname] = _normalize_document_entry(entry)

    updated_at = data.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at.strip():
        updated_at = _utc_now_iso()

    return {
        "schema_version": CASE_META_SCHEMA_VERSION,
        "updated_at": updated_at,
        "fields": fields,
        "documents": documents,
    }


def _validate_case_dir(
    folder_path: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
) -> Path | None:
    """Validates that folder_path is safe, within allowed_roots, and free of symlink escapes."""
    raw = str(folder_path or "").strip()
    if not raw:
        return None
    roots_list = list(allowed_roots) if allowed_roots is not None else None
    resolved = resolve_confined_path(raw, allowed_roots=roots_list)
    if resolved is None:
        return None

    base_str = str(resolved)
    prefix = base_str if base_str.endswith(os.sep) else base_str + os.sep
    case_str = os.path.normpath(os.path.join(base_str, CASE_META_FILENAME))
    if not case_str.startswith(prefix):
        return None
    try:
        if os.path.islink(case_str):
            logger.warning("[CaseMeta] Rejected symlinked case metadata file in %s", resolved)
            return None
        real_case = os.path.normpath(os.path.realpath(case_str))
        if not real_case.startswith(prefix) or not is_within_base(real_case, base_str):
            logger.warning("[CaseMeta] Rejected out-of-bounds case metadata path in %s", resolved)
            return None
    except OSError:
        return None
    return resolved


def _read_json_with_retry(case_path: Path) -> tuple[bool, dict[str, Any] | None]:
    """Reads `.case.json`, distinguishing missing files from transient lock errors.

    Returns (exists, payload_or_none). Raises PermissionError/OSError if locked
    after all retries so callers never overwrite an existing file with empty state.
    """
    if case_path.is_symlink():
        raise PermissionError(f"Refusing to read symlinked metadata file: {case_path}")

    last_err: OSError | None = None
    for attempt in range(len(_READ_RETRY_DELAYS) + 1):
        try:
            with case_path.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
            if not isinstance(loaded, dict):
                logger.warning("[CaseMeta] Non-object JSON in %s; ignoring payload.", case_path)
                return True, None
            return True, loaded
        except FileNotFoundError:
            return False, None
        except json.JSONDecodeError as e:
            logger.warning("[CaseMeta] Corrupt JSON in %s: %s", case_path, e)
            return True, None
        except OSError as e:
            last_err = e
            if attempt < len(_READ_RETRY_DELAYS):
                time.sleep(_READ_RETRY_DELAYS[attempt])
                continue
            raise

    if last_err is not None:
        raise last_err
    return False, None


def _atomic_write_json(case_path: Path, payload: dict[str, Any]) -> bool:
    """Writes payload to a dotfile temp path, fsyncs, closes, then atomically replaces."""
    tmp_path = case_path.parent / f"{CASE_META_FILENAME}.{uuid.uuid4().hex}.tmp"
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())

        for attempt, delay in enumerate(_REPLACE_RETRY_DELAYS, start=1):
            try:
                os.replace(tmp_path, case_path)
                return True
            except OSError:
                if attempt == len(_REPLACE_RETRY_DELAYS):
                    raise
                time.sleep(delay)
        return False
    except (OSError, TypeError, ValueError) as e:
        logger.error("[CaseMeta] Failed writing %s: %s", case_path, e)
        return False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _load_for_write(case_path: Path) -> dict[str, Any]:
    exists, raw = _read_json_with_retry(case_path)
    if not exists or raw is None:
        return _new_case_payload()
    return _normalize_case_payload(raw)


def load_case_metadata(
    folder_path: str | Path,
    allowed_roots: Sequence[str | Path] | None = None,
) -> dict[str, Any] | None:
    """Loads `.case.json` from a case folder, returning None if missing, corrupt, unsafe, or locked."""
    folder_p = _validate_case_dir(folder_path, allowed_roots=allowed_roots)
    if folder_p is None:
        return None
    case_path = folder_p / CASE_META_FILENAME
    with _CASE_META_LOCK:
        try:
            exists, raw = _read_json_with_retry(case_path)
        except OSError as e:
            logger.warning("[CaseMeta] Could not read %s: %s", case_path, e)
            return None
        if not exists or raw is None:
            return None
        return _normalize_case_payload(raw)


def upsert_case_document(
    folder_path: str | Path,
    filename: str,
    document_type: str,
    extracted: Mapping[str, Any] | None = None,
    *,
    executed_skills: list[str] | None = None,
    skill_execution_history: Mapping[str, Any] | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> bool:
    """Creates or merges a document entry and case-level fields in `<folder_path>/.case.json`."""
    if not filename or not isinstance(filename, str):
        return False
    folder_p = _validate_case_dir(folder_path, allowed_roots=allowed_roots)
    if folder_p is None or not folder_p.is_dir():
        return False
    case_path = folder_p / CASE_META_FILENAME
    clean_doc_type = str(document_type or "UNKNOWN").strip() or "UNKNOWN"
    incoming_fields = sanitize_extracted_fields(extracted)

    with _CASE_META_LOCK:
        try:
            payload = _load_for_write(case_path)
        except OSError as e:
            logger.error("[CaseMeta] Read lock prevented update of %s: %s", case_path, e)
            return False

        payload["fields"] = merge_fields(payload["fields"], incoming_fields)
        docs: dict[str, Any] = payload["documents"]
        existing_doc = docs.get(filename)

        if isinstance(existing_doc, dict):
            merged_doc_fields = merge_fields(existing_doc.get("fields"), incoming_fields)
            merged_skills = union_skills(existing_doc.get("executed_skills", []), executed_skills or [])
            merged_history = merge_history(existing_doc.get("skill_execution_history", {}), skill_execution_history or {})
            doc_type = (
                clean_doc_type if clean_doc_type.upper() != "UNKNOWN" else existing_doc.get("document_type", "UNKNOWN")
            )
        else:
            merged_doc_fields = incoming_fields
            merged_skills = dedupe_skill_list(executed_skills)
            merged_history = normalize_history(skill_execution_history)
            doc_type = clean_doc_type

        docs[filename] = {
            "document_type": doc_type,
            "fields": merged_doc_fields,
            "routed_at": _utc_now_iso(),
            "executed_skills": merged_skills,
            "skill_execution_history": merged_history,
        }
        payload["updated_at"] = _utc_now_iso()
        return _atomic_write_json(case_path, payload)


def update_case_fields(
    folder_path: str | Path,
    fields: Mapping[str, Any],
    *,
    allowed_roots: Sequence[str | Path] | None = None,
) -> bool:
    """Merges updated case-level fields into `<folder_path>/.case.json`."""
    folder_p = _validate_case_dir(folder_path, allowed_roots=allowed_roots)
    if folder_p is None or not folder_p.is_dir():
        return False
    case_path = folder_p / CASE_META_FILENAME

    with _CASE_META_LOCK:
        try:
            payload = _load_for_write(case_path)
        except OSError as e:
            logger.error("[CaseMeta] Read lock prevented field update of %s: %s", case_path, e)
            return False

        payload["fields"] = merge_fields(payload["fields"], fields)
        payload["updated_at"] = _utc_now_iso()
        return _atomic_write_json(case_path, payload)


def _recompute_case_fields(documents: Mapping[str, Any]) -> dict[str, Any]:
    """Recomputes case-level fields chronologically from remaining documents."""
    epoch_min = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    ordered = sorted(
        (
            (fname, entry)
            for fname, entry in documents.items()
            if isinstance(fname, str) and isinstance(entry, Mapping)
        ),
        key=lambda item: (_parse_iso_timestamp(item[1].get("routed_at")) or epoch_min, item[0]),
    )
    recomputed: dict[str, Any] = {}
    for _, entry in ordered:
        doc_fields = entry.get("fields")
        if isinstance(doc_fields, Mapping):
            recomputed = merge_fields(recomputed, doc_fields)
    return recomputed


def remove_case_document(
    folder_path: str | Path,
    filename: str,
    *,
    allowed_roots: Sequence[str | Path] | None = None,
) -> dict[str, Any] | None:
    """Removes a document entry from `<folder_path>/.case.json` and returns the removed entry."""
    if not filename or not isinstance(filename, str):
        return None
    folder_p = _validate_case_dir(folder_path, allowed_roots=allowed_roots)
    if folder_p is None:
        return None
    case_path = folder_p / CASE_META_FILENAME

    with _CASE_META_LOCK:
        try:
            exists, raw = _read_json_with_retry(case_path)
        except OSError as e:
            logger.error("[CaseMeta] Read lock prevented removing '%s' from %s: %s", filename, case_path, e)
            return None
        if not exists or raw is None:
            return None

        payload = _normalize_case_payload(raw)
        removed = payload["documents"].pop(filename, None)
        if removed is None:
            return None

        payload["fields"] = _recompute_case_fields(payload["documents"])
        payload["updated_at"] = _utc_now_iso()
        if not _atomic_write_json(case_path, payload):
            return None
        return removed


def move_case_document(
    src_folder: str | Path,
    src_filename: str,
    dst_folder: str | Path,
    dst_filename: str,
    *,
    document_type: str | None = None,
    updated_fields: Mapping[str, Any] | None = None,
    preserve_executed_skills: bool = True,
    allowed_roots: Sequence[str | Path] | None = None,
) -> bool:
    """Moves or renames a document entry between `.case.json` files without losing source data on failure."""
    src_p = _validate_case_dir(src_folder, allowed_roots=allowed_roots)
    dst_p = _validate_case_dir(dst_folder, allowed_roots=allowed_roots)
    if src_p is None or dst_p is None or not dst_p.is_dir():
        return False

    with _CASE_META_LOCK:
        src_payload = load_case_metadata(src_p, allowed_roots=allowed_roots)
        src_doc: dict[str, Any] | None = None
        other_docs: list[str] = []
        if isinstance(src_payload, dict):
            src_docs = src_payload.get("documents", {})
            if isinstance(src_docs, dict):
                raw_entry = src_docs.get(src_filename)
                if isinstance(raw_entry, dict):
                    src_doc = raw_entry
                other_docs = [k for k in src_docs if k != src_filename]

        prior_fields: dict[str, Any] = {}
        # Only inherit case-level fields when no other document exists in the source folder
        # to prevent leaking another patient's metadata on misrouted multi-doc folders.
        if isinstance(src_payload, dict) and not other_docs and isinstance(src_payload.get("fields"), dict):
            prior_fields = merge_fields(prior_fields, src_payload["fields"])
        if isinstance(src_doc, dict) and isinstance(src_doc.get("fields"), dict):
            prior_fields = merge_fields(prior_fields, src_doc["fields"])

        merged_fields = merge_fields(prior_fields, updated_fields)
        prior_type = src_doc.get("document_type", "UNKNOWN") if isinstance(src_doc, dict) else "UNKNOWN"
        final_type = str(document_type).strip() if document_type else str(prior_type)

        skills = src_doc.get("executed_skills", []) if (preserve_executed_skills and isinstance(src_doc, dict)) else None
        history = (
            src_doc.get("skill_execution_history", {}) if (preserve_executed_skills and isinstance(src_doc, dict)) else None
        )

        # Write destination first; only delete source entry once destination commit succeeds.
        ok = upsert_case_document(
            dst_p,
            dst_filename,
            final_type,
            merged_fields,
            executed_skills=skills,
            skill_execution_history=history,
            allowed_roots=allowed_roots,
        )
        if not ok:
            return False

        if src_doc is not None and (src_p != dst_p or src_filename != dst_filename):
            removed = remove_case_document(src_p, src_filename, allowed_roots=allowed_roots)
            if removed is None:
                logger.warning(
                    "[CaseMeta] Destination updated but failed removing prior document entry '%s' from source.",
                    src_filename,
                )
        return True


def _merge_two_payloads(
    src_payload: dict[str, Any],
    dst_payload: dict[str, Any],
    filename_map: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    src_dt = _parse_iso_timestamp(src_payload.get("updated_at"))
    dst_dt = _parse_iso_timestamp(dst_payload.get("updated_at"))
    src_is_newer = src_dt is not None and (dst_dt is None or src_dt > dst_dt)

    if src_is_newer:
        merged_fields = merge_fields(dst_payload["fields"], src_payload["fields"])
        updated_at = src_payload["updated_at"]
    else:
        merged_fields = merge_fields(src_payload["fields"], dst_payload["fields"])
        updated_at = dst_payload["updated_at"]

    merged_docs: dict[str, Any] = dict(dst_payload["documents"])
    rename_map = dict(filename_map or {})
    for old_fname, src_doc in src_payload["documents"].items():
        new_fname = rename_map.get(old_fname) or old_fname
        existing_dst = merged_docs.get(new_fname)
        if isinstance(existing_dst, dict):
            doc_type = (
                existing_dst.get("document_type", "UNKNOWN")
                if existing_dst.get("document_type", "UNKNOWN") != "UNKNOWN"
                else src_doc.get("document_type", "UNKNOWN")
            )
            doc_fields = (
                merge_fields(existing_dst.get("fields"), src_doc.get("fields"))
                if src_is_newer
                else merge_fields(src_doc.get("fields"), existing_dst.get("fields"))
            )
            merged_docs[new_fname] = {
                "document_type": doc_type,
                "fields": doc_fields,
                "routed_at": existing_dst.get("routed_at") or src_doc.get("routed_at") or _utc_now_iso(),
                "executed_skills": union_skills(
                    existing_dst.get("executed_skills", []),
                    src_doc.get("executed_skills", []),
                ),
                "skill_execution_history": merge_history(
                    existing_dst.get("skill_execution_history", {}),
                    src_doc.get("skill_execution_history", {}),
                ),
            }
        else:
            merged_docs[new_fname] = dict(src_doc)

    return {
        "schema_version": CASE_META_SCHEMA_VERSION,
        "updated_at": updated_at or _utc_now_iso(),
        "fields": merged_fields,
        "documents": merged_docs,
    }


def merge_case_metadata_files(
    src_folder: str | Path,
    dst_folder: str | Path,
    *,
    filename_map: Mapping[str, str] | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> bool:
    """Merges `src_folder/.case.json` into `dst_folder/.case.json` and deletes the source file.

    Returns True as a no-op if `src_folder/.case.json` does not exist.
    """
    src_p = _validate_case_dir(src_folder, allowed_roots=allowed_roots)
    dst_p = _validate_case_dir(dst_folder, allowed_roots=allowed_roots)
    if src_p is None or dst_p is None or not dst_p.is_dir():
        return False
    if src_p == dst_p:
        return True

    src_case_path = src_p / CASE_META_FILENAME
    dst_case_path = dst_p / CASE_META_FILENAME

    with _CASE_META_LOCK:
        try:
            src_exists, src_raw = _read_json_with_retry(src_case_path)
        except OSError as e:
            logger.error("[CaseMeta] Read lock prevented reading source %s: %s", src_case_path, e)
            return False
        if not src_exists:
            return True

        if src_raw is None:
            try:
                src_case_path.unlink(missing_ok=True)
            except OSError:
                pass
            return True

        try:
            dst_payload = _load_for_write(dst_case_path)
        except OSError as e:
            logger.error("[CaseMeta] Read lock prevented reading target %s: %s", dst_case_path, e)
            return False

        src_payload = _normalize_case_payload(src_raw)
        merged = _merge_two_payloads(src_payload, dst_payload, filename_map=filename_map)
        if not _atomic_write_json(dst_case_path, merged):
            return False

        try:
            src_case_path.unlink(missing_ok=True)
        except OSError as e:
            logger.debug("[CaseMeta] Could not remove merged source %s: %s", src_case_path, e)
        return True


def mark_case_skill_executed(
    folder_path: str | Path,
    filename: str,
    skill_id: str,
    *,
    seed_executed_skills: list[str] | None = None,
    seed_history: Mapping[str, Any] | None = None,
    document_type: str | None = None,
    allowed_roots: Sequence[str | Path] | None = None,
) -> bool:
    """Idempotently records skill execution for `filename` inside `<folder_path>/.case.json`."""
    if not filename or not skill_id:
        return False
    folder_p = _validate_case_dir(folder_path, allowed_roots=allowed_roots)
    if folder_p is None or not folder_p.is_dir():
        return False
    case_path = folder_p / CASE_META_FILENAME

    with _CASE_META_LOCK:
        try:
            payload = _load_for_write(case_path)
        except OSError as e:
            logger.error("[CaseMeta] Read lock prevented marking skill in %s: %s", case_path, e)
            return False

        docs: dict[str, Any] = payload["documents"]
        entry = docs.get(filename)
        if not isinstance(entry, dict):
            entry = {
                "document_type": str(document_type or "UNKNOWN").strip() or "UNKNOWN",
                "fields": {},
                "routed_at": _utc_now_iso(),
                "executed_skills": dedupe_skill_list(seed_executed_skills),
                "skill_execution_history": normalize_history(seed_history),
            }
        else:
            if seed_executed_skills:
                entry["executed_skills"] = union_skills(entry.get("executed_skills", []), seed_executed_skills)
            if seed_history:
                entry["skill_execution_history"] = merge_history(entry.get("skill_execution_history", {}), seed_history)
            if document_type and entry.get("document_type", "UNKNOWN").upper() == "UNKNOWN":
                entry["document_type"] = str(document_type).strip() or "UNKNOWN"

        entry["executed_skills"] = union_skills(entry.get("executed_skills", []), [skill_id])
        history = normalize_history(entry.get("skill_execution_history", {}))
        history[skill_id] = time.time()
        entry["skill_execution_history"] = history

        docs[filename] = entry
        payload["updated_at"] = _utc_now_iso()
        return _atomic_write_json(case_path, payload)


def cascade_skill_rename_in_case_metadata(
    folder_path: str | Path,
    old_name: str,
    new_name: str,
    *,
    allowed_roots: Sequence[str | Path] | None = None,
) -> bool:
    """Renames references to `old_name` to `new_name` in `<folder_path>/.case.json`, deduplicating."""
    if not old_name or not new_name or old_name == new_name:
        return False
    folder_p = _validate_case_dir(folder_path, allowed_roots=allowed_roots)
    if folder_p is None:
        return False
    case_path = folder_p / CASE_META_FILENAME

    with _CASE_META_LOCK:
        try:
            exists, raw = _read_json_with_retry(case_path)
        except OSError as e:
            logger.debug("[CaseMeta] Could not read %s during skill rename cascade: %s", case_path, e)
            return False
        if not exists or raw is None:
            return False

        payload = _normalize_case_payload(raw)
        modified = False
        for entry in payload["documents"].values():
            executed = entry.get("executed_skills", [])
            if isinstance(executed, list) and old_name in executed:
                entry["executed_skills"] = dedupe_skill_list(
                    [new_name if sid == old_name else sid for sid in executed]
                )
                modified = True

            history = entry.get("skill_execution_history", {})
            if isinstance(history, dict) and old_name in history:
                old_ts = history.pop(old_name)
                prev_new = history.get(new_name)
                if prev_new is None or (isinstance(old_ts, (int, float)) and old_ts > prev_new):
                    history[new_name] = float(old_ts)
                entry["skill_execution_history"] = history
                modified = True

        if not modified:
            return False

        payload["updated_at"] = _utc_now_iso()
        return _atomic_write_json(case_path, payload)


__all__ = [
    "CASE_META_FILENAME",
    "CASE_META_SCHEMA_VERSION",
    "build_case_file_meta_response",
    "build_export_context",
    "cascade_skill_rename_in_case_metadata",
    "extract_doc_type_from_legacy_meta",
    "extract_fields_from_legacy_meta",
    "load_case_metadata",
    "mark_case_skill_executed",
    "merge_case_metadata_files",
    "merge_fields",
    "move_case_document",
    "remove_case_document",
    "sanitize_extracted_fields",
    "update_case_fields",
    "upsert_case_document",
]
