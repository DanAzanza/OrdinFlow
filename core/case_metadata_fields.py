"""Pure field sanitization, merging, legacy `.meta` unpacking, and export context precedence."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Any

from core.utils import is_missing_value

CASE_META_SCHEMA_VERSION = 1

_EXCLUDED_META_KEYS: frozenset[str] = frozenset(
    {
        "pages",
        "page_results",
        "images",
        "raw_images",
        "_img",
        "raw",
        "vision_description",
        "b64_img",
        "raw_text",
        "status",
        "reason",
        "grund",
        "zeit",
        "timestamp",
        "filename",
        "dateiname",
        "abgearbeitet",
        "source_mtime",
        "source_size",
        "target_files",
        "executed_skills",
        "skill_execution_history",
        "extracted",
        "inherited_fields",
        "inherited_from",
        "move",
        "folder_name",
        "case_folder",
        "folder_path",
        "document",
        "dokument",
        "documenttype",
        "document_type",
        "doc_type",
        "document_fullpath",
        "document_filename",
        "document_name",
        "matching_files",
    }
)


def dedupe_skill_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        sid = str(item).strip() if item is not None else ""
        if sid and sid not in seen:
            seen.add(sid)
            result.append(sid)
    return result


def normalize_history(raw: Any) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, float] = {}
    for k, v in raw.items():
        sid = str(k).strip() if k is not None else ""
        if not sid:
            continue
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
            result[sid] = float(v)
    return result


def union_skills(first: Iterable[str], second: Iterable[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for source in (first, second):
        for item in source:
            sid = str(item).strip()
            if sid and sid not in seen:
                seen.add(sid)
                merged.append(sid)
    return merged


def merge_history(first: Mapping[str, Any], second: Mapping[str, Any]) -> dict[str, float]:
    merged = normalize_history(first)
    for sid, ts in normalize_history(second).items():
        prev = merged.get(sid)
        if prev is None or ts > prev:
            merged[sid] = ts
    return merged


def _sanitize_scalar(value: Any) -> Any | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        cleaned = value.replace("\x00", "").strip()
        if is_missing_value(cleaned):
            return None
        return cleaned
    return None


def sanitize_extracted_fields(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Filters internal/blob keys and missing placeholders while preserving valid scalars."""
    if not isinstance(raw, Mapping):
        return {}

    cleaned: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        k = key.strip()
        if not k or k.startswith("_") or k.lower() in _EXCLUDED_META_KEYS:
            continue

        if isinstance(value, (list, tuple, set)):
            items = [s for item in value if (s := _sanitize_scalar(item)) is not None]
            if items:
                cleaned[k] = items
            continue

        scalar = _sanitize_scalar(value)
        if scalar is not None:
            cleaned[k] = scalar

    return cleaned


def merge_fields(existing: Mapping[str, Any] | None, incoming: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merges incoming fields into existing fields case-insensitively.

    Valid incoming values update matching keys; missing/invalid values never overwrite
    existing valid values.
    """
    result: dict[str, Any] = {}
    lower_to_key: dict[str, str] = {}

    for k, v in sanitize_extracted_fields(existing).items():
        result[k] = v
        lower_to_key[k.lower()] = k

    for k, v in sanitize_extracted_fields(incoming).items():
        k_low = k.lower()
        target_key = lower_to_key.get(k_low, k)
        result[target_key] = v
        lower_to_key[k_low] = target_key

    return result


def _pick_doc_type(mapping: Mapping[str, Any]) -> str | None:
    for key in ("Document", "Dokument", "document_type", "DocumentType", "document", "dokument"):
        val = mapping.get(key)
        if isinstance(val, str):
            cleaned = val.replace("\x00", "").strip()
            if cleaned and not is_missing_value(cleaned) and cleaned.upper() != "UNKNOWN":
                return cleaned
    return None


def extract_doc_type_from_legacy_meta(meta: Mapping[str, Any] | None) -> str:
    """Extracts document type from top-level or nested `extracted` fields in legacy `.meta`."""
    if not isinstance(meta, Mapping):
        return "UNKNOWN"
    top = _pick_doc_type(meta)
    if top:
        return top
    nested = meta.get("extracted")
    if isinstance(nested, Mapping):
        found = _pick_doc_type(nested)
        if found:
            return found
    return "UNKNOWN"


def extract_fields_from_legacy_meta(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """Unpacks legacy `.pdf.meta`, merging nested `extracted` with valid top-level fields."""
    if not isinstance(meta, Mapping):
        return {}
    nested = meta.get("extracted")
    nested_fields = sanitize_extracted_fields(nested) if isinstance(nested, Mapping) else {}
    return merge_fields(nested_fields, meta)


def _overlay_case_insensitive(
    target: dict[str, Any],
    lower_to_key: dict[str, str],
    layer: Mapping[str, Any],
) -> None:
    for raw_key, val in layer.items():
        key = str(raw_key).strip("{} ")
        if not key:
            continue
        k_low = key.lower()
        existing_key = lower_to_key.get(k_low, key)
        target[existing_key] = val
        lower_to_key[k_low] = existing_key


def build_export_context(
    folder_meta: Mapping[str, Any],
    case_fields: Mapping[str, Any] | None = None,
    doc_fields: Mapping[str, Any] | None = None,
    explicit_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Builds export context with strict case-insensitive precedence.

    Priority (lowest -> highest):
      folder_meta < case_fields < doc_fields < explicit_context
    """
    result: dict[str, Any] = {}
    lower_to_key: dict[str, str] = {}

    _overlay_case_insensitive(result, lower_to_key, folder_meta)
    if case_fields:
        _overlay_case_insensitive(result, lower_to_key, sanitize_extracted_fields(case_fields))
    if doc_fields:
        _overlay_case_insensitive(result, lower_to_key, sanitize_extracted_fields(doc_fields))
    if explicit_context:
        _overlay_case_insensitive(result, lower_to_key, explicit_context)

    return result


def build_case_file_meta_response(
    case_meta: Mapping[str, Any] | None,
    filename: str,
    legacy_meta: Mapping[str, Any] | None = None,
    fallback_doc_type: str = "UNKNOWN",
) -> dict[str, Any] | None:
    """Builds a normalized per-file metadata payload compatible with API and Document Inspector."""
    case_docs = case_meta.get("documents") if isinstance(case_meta, Mapping) else None
    case_doc = case_docs.get(filename) if isinstance(case_docs, Mapping) else None
    has_case_doc = isinstance(case_doc, Mapping)
    has_legacy = isinstance(legacy_meta, Mapping)

    if not has_case_doc and not has_legacy:
        return None

    case_fields = (
        case_meta.get("fields")
        if isinstance(case_meta, Mapping) and isinstance(case_meta.get("fields"), Mapping)
        else {}
    )
    legacy_fields = extract_fields_from_legacy_meta(legacy_meta) if has_legacy else {}
    doc_fields = case_doc.get("fields") if has_case_doc and isinstance(case_doc.get("fields"), Mapping) else {}

    merged_fields = merge_fields(case_fields, legacy_fields)
    merged_fields = merge_fields(merged_fields, doc_fields)

    doc_type = "UNKNOWN"
    if has_case_doc:
        candidate = str(case_doc.get("document_type") or "").strip()
        if candidate and candidate.upper() != "UNKNOWN":
            doc_type = candidate
    if doc_type == "UNKNOWN" and has_legacy:
        doc_type = extract_doc_type_from_legacy_meta(legacy_meta)
    if doc_type == "UNKNOWN" and fallback_doc_type:
        doc_type = fallback_doc_type

    legacy_skills = dedupe_skill_list(legacy_meta.get("executed_skills")) if has_legacy else []
    case_skills = dedupe_skill_list(case_doc.get("executed_skills")) if has_case_doc else []
    executed_skills = union_skills(legacy_skills, case_skills)

    legacy_history_raw = legacy_meta.get("skill_execution_history") if has_legacy else None
    legacy_history: Mapping[str, Any] = legacy_history_raw if isinstance(legacy_history_raw, Mapping) else {}
    case_history_raw = case_doc.get("skill_execution_history") if has_case_doc else None
    case_history: Mapping[str, Any] = case_history_raw if isinstance(case_history_raw, Mapping) else {}
    history = merge_history(legacy_history, case_history)

    extracted = dict(merged_fields)
    if doc_type and doc_type.upper() != "UNKNOWN":
        extracted["Document"] = doc_type

    response: dict[str, Any] = {
        "schema_version": CASE_META_SCHEMA_VERSION,
        "Document": doc_type,
        "document_type": doc_type,
        "fields": merged_fields,
        "extracted": extracted,
        "executed_skills": executed_skills,
        "skill_execution_history": history,
    }
    if has_case_doc and isinstance(case_doc.get("routed_at"), str):
        response["routed_at"] = case_doc["routed_at"]
    return response
