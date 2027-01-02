"""Case folder routing, document filtering, and .meta sidecar tracking for RPA export skills."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path, PurePath, PureWindowsPath
import time
from typing import Any

from core.case_metadata import (
    CASE_META_FILENAME,
    build_case_file_meta_response,
    build_export_context,
    extract_doc_type_from_legacy_meta,
    load_case_metadata,
    mark_case_skill_executed,
    merge_fields,
)
from core.routing import parse_folder_name
from core.utils import clean_path_component, is_within_allowed_roots, sanitize_safe_path

logger = logging.getLogger(__name__)


def _read_legacy_meta(meta_path: Path) -> dict[str, Any] | None:
    if not meta_path.is_file():
        return None
    try:
        with meta_path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
            return loaded if isinstance(loaded, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


def _infer_doc_type_from_filename(fname: str, delimiter: str) -> str:
    if delimiter and delimiter in fname:
        parts = fname.split(delimiter)
        if parts and parts[0]:
            return parts[0]
    if "__" in fname:
        parts = fname.split("__")
        if parts and parts[0]:
            return parts[0]
    return "UNKNOWN"


def collect_case_fields(
    folder_path: str,
    matching_files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collects merged case-level fields from `.case.json`, or legacy `.pdf.meta` files."""
    case_meta = load_case_metadata(folder_path)
    merged: dict[str, Any] = {}
    if case_meta and isinstance(case_meta.get("fields"), dict):
        merged = merge_fields(merged, case_meta["fields"])
    if not merged and matching_files:
        for mf in matching_files:
            doc_fields = mf.get("fields")
            if isinstance(doc_fields, dict):
                merged = merge_fields(merged, doc_fields)
    return merged


def filter_matching_files(
    folder_path: str,
    allowed_types: list[str] | None = None,
    delimiter: str = "__",
) -> list[dict[str, Any]]:
    """Filters PDF files in a case folder according to allowed document types and loads sidecar metadata."""
    matching_files: list[dict[str, Any]] = []
    if not folder_path or not isinstance(folder_path, str):
        return matching_files

    is_safe, clean_folder = sanitize_safe_path(folder_path)
    if not is_safe or not clean_folder or not is_within_allowed_roots(clean_folder):
        return matching_files

    folder_p = Path(clean_folder).resolve()
    if not folder_p.is_dir():
        return matching_files

    if not allowed_types or "*" in allowed_types or "ALL" in [t.upper() for t in allowed_types]:
        allowed_types_clean = None
    else:
        allowed_types_clean = [t.strip().lower() for t in allowed_types if t.strip()]

    try:
        entries = sorted(folder_p.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return matching_files

    case_meta = load_case_metadata(folder_p)
    case_fields = dict(case_meta.get("fields", {})) if case_meta else {}

    for entry in entries:
        if entry.is_file() and entry.name.lower().endswith(".pdf"):
            fname = entry.name
            full_path = str(entry)
            legacy_meta = _read_legacy_meta(Path(str(entry) + ".meta"))
            fallback_dt = _infer_doc_type_from_filename(fname, delimiter)
            resolved = build_case_file_meta_response(
                case_meta, fname, legacy_meta=legacy_meta, fallback_doc_type=fallback_dt
            )

            if resolved is not None:
                doc_type = str(resolved.get("document_type") or fallback_dt)
                doc_fields = dict(resolved.get("fields") or {})
                executed_skills = resolved.get("executed_skills", [])
                if not isinstance(executed_skills, list):
                    executed_skills = []
                meta_payload = dict(doc_fields)
                if doc_type != "UNKNOWN":
                    meta_payload["Document"] = doc_type
                meta_payload["executed_skills"] = list(executed_skills)
            else:
                doc_type = fallback_dt
                doc_fields = {}
                executed_skills = []
                meta_payload = {}

            if allowed_types_clean is None:
                is_match = True
            else:
                doc_subtypes = [t.strip().lower() for t in doc_type.split("+") if t.strip()]
                is_match = any(st in allowed_types_clean for st in doc_subtypes)

            if is_match:
                matching_files.append(
                    {
                        "filename": fname,
                        "fullpath": full_path,
                        "document_type": doc_type,
                        "fields": doc_fields,
                        "case_fields": case_fields,
                        "meta": meta_payload,
                        "executed_skills": executed_skills,
                    }
                )

    return matching_files


def extract_folder_metadata(
    folder_path_or_name: str,
    folder_structure: list[str] | None = None,
    delimiter: str | None = None,
) -> dict[str, Any]:
    """Extracts normalized, unbraced case metadata from a folder name or path."""
    from core.state import DashboardState

    raw = str(folder_path_or_name or "").strip()
    if not raw:
        return {}

    norm_path = PureWindowsPath(raw) if ("\\" in raw or ":" in raw) else PurePath(raw)
    folder_name = norm_path.name or raw

    active_delim = delimiter
    if not active_delim:
        if DashboardState.config and DashboardState.config.folder_delimiter:
            active_delim = DashboardState.config.folder_delimiter
        elif "__" in folder_name:
            active_delim = "__"
        elif "--" in folder_name:
            active_delim = "--"
        else:
            active_delim = "__"

    parsed = parse_folder_name(folder_name, folder_structure=folder_structure, delimiter=active_delim)
    clean_meta: dict[str, Any] = {}
    for k, v in parsed.items():
        if k in ("parts", "display_title"):
            continue
        clean_k = str(k).strip("{} ")
        if clean_k:
            if isinstance(v, str):
                clean_meta[clean_k] = clean_path_component(v) if v.strip() else ""
            else:
                clean_meta[clean_k] = v

    # Derive person sub-fields (Vorname, Nachname)
    person_val = str(
        clean_meta.get("Person")
        or clean_meta.get("person")
        or clean_meta.get("Patient")
        or clean_meta.get("patient")
        or ""
    ).strip()
    if person_val and "," in person_val:
        parts = person_val.split(",", 1)
        clean_meta.setdefault("Nachname", parts[0].strip())
        clean_meta.setdefault("Vorname", parts[1].strip())

    clean_meta["folder_name"] = folder_name
    clean_meta["case_folder"] = folder_name
    return clean_meta


def find_pending_cases(
    target_base_dir: str,
    skill_id: str,
    allowed_types: list[str] | None = None,
    folder_structure: list[str] | None = None,
    delimiter: str = "__",
) -> list[dict[str, Any]]:
    """Finds all approved case folders with unprocessed files matching the skill's document types."""
    if not os.path.exists(target_base_dir):
        return []

    types_to_match = allowed_types or ["*"]
    pending_cases: list[dict[str, Any]] = []

    for folder_name in sorted(os.listdir(target_base_dir)):
        folder_path = os.path.join(target_base_dir, folder_name)
        if not os.path.isdir(folder_path):
            continue
        if not os.path.exists(os.path.join(folder_path, ".approved")):
            continue

        matching = filter_matching_files(folder_path, types_to_match, delimiter=delimiter)
        unprocessed_files = [f for f in matching if skill_id not in f.get("executed_skills", [])]

        if unprocessed_files:
            folder_meta = extract_folder_metadata(
                folder_name,
                folder_structure=folder_structure,
                delimiter=delimiter,
            )
            case_fields = collect_case_fields(folder_path, matching)
            parsed_meta = build_export_context(folder_meta, case_fields=case_fields)

            pending_cases.append(
                {
                    "folder_name": folder_name,
                    "folder_path": folder_path,
                    "matching_files": unprocessed_files,
                    "unprocessed_count": len(unprocessed_files),
                    "case_fields": case_fields,
                    "parsed_metadata": parsed_meta,
                }
            )

    return pending_cases


def extract_all_skill_document_types(skill_def: dict[str, Any]) -> list[str]:
    """Recursively extracts all document types from top-level and nested FOR_EACH_DOCUMENT actions."""
    if not isinstance(skill_def, dict):
        return ["*"]

    collected: list[str] = []
    top_types = skill_def.get("document_types") or skill_def.get("suggested_document_types") or []
    if isinstance(top_types, dict):
        collected.extend([str(k).strip() for k in top_types.keys() if str(k).strip()])
    elif isinstance(top_types, list):
        collected.extend([str(t).strip() for t in top_types if str(t).strip()])
    elif isinstance(top_types, str) and top_types.strip():
        collected.append(top_types.strip())

    def _walk_actions(actions: list[dict[str, Any]]) -> None:
        for act in actions:
            if not isinstance(act, dict):
                continue
            act_type = str(act.get("action_type") or act.get("type", "")).upper()
            if act_type == "FOR_EACH_DOCUMENT":
                inner_types = act.get("document_types") or act.get("allowed_types") or []
                if isinstance(inner_types, list):
                    collected.extend([str(t).strip() for t in inner_types if str(t).strip()])
                elif isinstance(inner_types, str) and inner_types.strip():
                    collected.append(inner_types.strip())
                if isinstance(act.get("actions"), list):
                    _walk_actions(act["actions"])
            elif act_type in ("BRANCH", "IF_CONDITION"):
                if isinstance(act.get("then_actions"), list):
                    _walk_actions(act["then_actions"])
                if isinstance(act.get("else_actions"), list):
                    _walk_actions(act["else_actions"])
            elif act_type in ("FOR_EACH", "WHILE_LOOP"):
                if isinstance(act.get("actions"), list):
                    _walk_actions(act["actions"])

    for task in skill_def.get("tasks", []):
        if isinstance(task, dict) and isinstance(task.get("actions"), list):
            _walk_actions(task["actions"])

    for step in skill_def.get("steps", []) + skill_def.get("actions", []):
        if isinstance(step, dict):
            _walk_actions([step])

    unique_types: list[str] = []
    for t in collected:
        if t not in unique_types:
            unique_types.append(t)

    if not unique_types or "*" in unique_types or "ALL" in [t.upper() for t in unique_types]:
        return ["*"]
    return unique_types


def mark_file_skill_executed(filepath: str, skill_id: str) -> bool:
    """Marks a file as executed in `.case.json` when present, else falls back to legacy `.pdf.meta`."""
    if not filepath or not isinstance(filepath, str):
        return False
    is_safe, clean_fp = sanitize_safe_path(filepath)
    if not is_safe or not clean_fp or not is_within_allowed_roots(clean_fp):
        return False

    fp = Path(clean_fp).resolve()
    case_meta_p = fp.parent / CASE_META_FILENAME
    meta_p = Path(str(fp) + ".meta")

    if case_meta_p.is_file():
        legacy = _read_legacy_meta(meta_p)
        seed_skills: list[str] | None = None
        seed_history: dict[str, Any] | None = None
        legacy_doc_type: str | None = None
        if legacy is not None:
            raw_sk = legacy.get("executed_skills")
            if isinstance(raw_sk, list):
                seed_skills = [str(s) for s in raw_sk]
            raw_hist = legacy.get("skill_execution_history")
            if isinstance(raw_hist, dict):
                seed_history = dict(raw_hist)
            dt = extract_doc_type_from_legacy_meta(legacy)
            if dt != "UNKNOWN":
                legacy_doc_type = dt
        ok = mark_case_skill_executed(
            fp.parent,
            fp.name,
            skill_id,
            seed_executed_skills=seed_skills,
            seed_history=seed_history,
            document_type=legacy_doc_type,
        )
        if ok:
            logger.info("[CaseRouter] Marked '%s' as executed by '%s' in %s", filepath, skill_id, CASE_META_FILENAME)
        return ok

    data: dict[str, Any] = _read_legacy_meta(meta_p) or {}
    if meta_p.is_file() and not data:
        data = {}

    executed = data.get("executed_skills", [])
    if not isinstance(executed, list):
        executed = []
    if skill_id not in executed:
        executed.append(skill_id)
    data["executed_skills"] = executed

    history = data.get("skill_execution_history", {})
    if not isinstance(history, dict):
        history = {}
    history[skill_id] = time.time()
    data["skill_execution_history"] = history

    tmp_p = Path(f"{meta_p}.tmp_{os.getpid()}_{int(time.time() * 1000)}")
    last_err: Exception | None = None

    for attempt in range(5):
        try:
            with tmp_p.open("w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            tmp_p.replace(meta_p)
            logger.info("[CaseRouter] Marked '%s' as executed by '%s'", filepath, skill_id)
            return True
        except OSError as e:
            last_err = e
            time.sleep(0.05 * (attempt + 1))

    # Clean up orphaned tmp file if present
    if tmp_p.is_file():
        try:
            tmp_p.unlink(missing_ok=True)
        except OSError:
            pass

    logger.error("[CaseRouter] Failed writing metadata to %s after 5 attempts: %s", meta_p, last_err)
    return False
