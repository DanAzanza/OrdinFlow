"""
OrdinFlow — File Service Module
Handles all filesystem operations, sidecar metadata, target directory determination, and PDF splitting.
"""

import datetime
import json
import logging
import os
import re
import time
from typing import Any
import uuid

logger = logging.getLogger(__name__)

try:
    import fitz
except ImportError:
    fitz = None

from core.case_metadata import (
    CASE_META_FILENAME,
    merge_case_metadata_files,
    upsert_case_document,
)
from core.config import AppConfig
from core.routing import render_filename, render_folder_name
from core.utils import (
    MISSING_PLACEHOLDER,
    clean_path_component,
    deduplicate_path,
    is_missing_value,
    remove_source_with_meta,
    safe_copy,
    safe_move,
)


def _clean_folder_match_name(name: str) -> str:
    if not name:
        return ""
    name = re.sub(r"[\s_\-\+\.,;]+", " ", name)
    return name.lower().strip()


def _count_missing_placeholders(path_or_name: str) -> int:
    """Counts MISSING and ---- placeholder occurrences in a folder name or path."""
    b = os.path.basename(path_or_name)
    return b.upper().count("MISSING") + b.count("----")


def _compile_keyword_patterns(valid_keywords: list[str]) -> list[re.Pattern[str]]:
    """Compiles word-boundary regex patterns for cleaned non-empty keywords."""
    cleaned_kw = [_clean_folder_match_name(kw) for kw in valid_keywords if _clean_folder_match_name(kw)]
    return [re.compile(rf"(?<!\w){re.escape(kw_clean)}(?!\w)") for kw_clean in cleaned_kw]


def _matches_compiled_patterns(item_name: str, patterns: list[re.Pattern[str]]) -> bool:
    """Checks whether an item_name matches all pre-compiled keyword patterns."""
    if not item_name or not patterns:
        return False
    item_clean = _clean_folder_match_name(item_name)
    if not item_clean:
        return False
    return all(p.search(item_clean) is not None for p in patterns)


def matches_folder_keywords(item_name: str, valid_keywords: list[str]) -> bool:
    """Checks whether an item_name contains all valid_keywords using word boundaries."""
    if not item_name or not valid_keywords:
        return False
    patterns = _compile_keyword_patterns(valid_keywords)
    return _matches_compiled_patterns(item_name, patterns)


def is_file_processed_and_fresh(filepath: str) -> bool:
    """Checks whether a file has already been processed and its .meta sidecar is fresh."""
    meta_path = filepath + ".meta"
    if not os.path.isfile(meta_path):
        return False
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, dict):
            return False
        is_processed = (meta.get("status") == "processed") or bool(meta.get("abgearbeitet"))
        if not is_processed:
            return False

        # Freshness check: if source file has been modified or resized since processing, it is NOT considered fresh
        if os.path.exists(filepath):
            curr_stat = os.stat(filepath)
            stored_mtime = meta.get("source_mtime", 0.0)
            stored_size = meta.get("source_size", 0)
            # If file was modified (> 1.5s delta to absorb filesystem timestamp jitter) or size changed:
            if curr_stat.st_mtime > stored_mtime + 1.5 or (stored_size > 0 and curr_stat.st_size != stored_size):
                return False
        return True
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError, TypeError):
        return False


def load_meta_sidecar(filepath: str) -> dict[str, Any] | None:
    """Reads and parses the accompanying .meta JSON sidecar file if present."""
    meta_path = filepath if filepath.endswith(".meta") else filepath + ".meta"
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError) as e:
            logger.debug("[FileService] Could not load sidecar %s: %s", meta_path, e)
    return None


class FileService:
    """Encapsulates filesystem operations, sidecar creation, PDF splitting, and routing."""

    def __init__(self, config: AppConfig):
        self.config = config
        self.can_split_pdf = fitz is not None

    def _allowed_roots(self) -> list[str] | None:
        target_base = getattr(self.config, "target_base_dir", "") or ""
        return [target_base] if target_base else None

    def _migrate_folder_contents(self, src_dir: str, dst_dir: str) -> None:
        """Moves files from src_dir to dst_dir while merging `.case.json` and `.approved`."""
        os.makedirs(dst_dir, exist_ok=True)
        filename_map: dict[str, str] = {}
        for item in os.listdir(src_dir):
            if item == CASE_META_FILENAME:
                continue
            s_path = os.path.join(src_dir, item)
            if item == ".approved":
                dst_approved = os.path.join(dst_dir, ".approved")
                if os.path.exists(dst_approved):
                    os.remove(s_path)
                else:
                    safe_move(s_path, dst_approved)
                continue
            d_path = deduplicate_path(os.path.join(dst_dir, item))
            safe_move(s_path, d_path)
            filename_map[item] = os.path.basename(d_path)
        if os.path.isfile(os.path.join(src_dir, CASE_META_FILENAME)):
            merge_case_metadata_files(
                src_dir,
                dst_dir,
                filename_map=filename_map,
                allowed_roots=self._allowed_roots(),
            )
        try:
            os.rmdir(src_dir)
        except OSError as rm_err:
            logger.debug("Could not remove empty case folder %s: %s", src_dir, rm_err)

    def _persist_case_doc_safe(
        self, target_dir: str, filename: str, doc_type: str, extracted: dict[str, Any] | None
    ) -> None:
        """Non-fatally persists routed document metadata into `<target_dir>/.case.json`."""
        if not extracted:
            return
        try:
            if not upsert_case_document(
                target_dir, filename, doc_type, extracted, allowed_roots=self._allowed_roots()
            ):
                logger.warning("[FileService] Could not persist .case.json for '%s'.", filename)
        except Exception as e:
            logger.warning("[FileService] Error persisting .case.json for '%s': %s", filename, e)

    def find_all_matching_folders_by_keywords(
        self, base_dir: str, keywords: list[str]
    ) -> list[str]:
        """Searches base directory for all folders matching all valid keywords with word boundary awareness."""
        if not os.path.exists(base_dir) or not keywords:
            return []
        valid_kw = [clean_path_component(str(k)).strip() for k in keywords if k and not is_missing_value(k)]
        valid_kw = [k for k in valid_kw if k]
        if not valid_kw:
            return []

        patterns = _compile_keyword_patterns(valid_kw)
        if not patterns:
            return []

        matches: list[str] = []
        try:
            with os.scandir(base_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir() and _matches_compiled_patterns(entry.name, patterns):
                            matches.append(entry.path)
                    except OSError:
                        continue
        except OSError as e:
            logger.debug("[FileService] Error reading base_dir '%s': %s", base_dir, e)
            return []

        matches.sort(key=lambda p: os.path.basename(p))
        return matches

    def find_existing_folder_by_keywords(self, base_dir: str, keywords: list[str]) -> str | None:
        """Searches base directory for a matching folder based on a list of keywords."""
        matches = self.find_all_matching_folders_by_keywords(base_dir, keywords)
        if not matches:
            return None

        matches.sort(key=_count_missing_placeholders)
        return matches[0]

    def determine_target_directory(
        self,
        extracted: dict[str, Any],
        routing_cfg: dict[str, Any] | None = None,
        optional_fields: set | None = None,
    ) -> str:
        """Determines or creates the target directory for a document based on extraction data."""
        routing_cfg = routing_cfg or {}
        optional_fields = optional_fields or set()

        raw_match = routing_cfg.get("match_folder_by") or getattr(self.config, "match_folder_by", None) or []
        if isinstance(raw_match, str):
            match_folder_by = [s.strip().strip("{}") for s in raw_match.split(",") if s.strip().strip("{}")]
        elif isinstance(raw_match, (list, tuple)):
            match_folder_by = [str(s).strip().strip("{}") for s in raw_match if str(s).strip().strip("{}")]
        else:
            match_folder_by = []

        existing_folder: str | None = None
        other_matching_folders: list[str] = []
        if match_folder_by:
            opt_lower = {str(f).lower() for f in optional_fields}
            required_match_keys = [k for k in match_folder_by if k.lower() not in opt_lower]
            all_required_present = all(
                not is_missing_value(extracted.get(k)) for k in required_match_keys
            )
            if all_required_present:
                match_keywords = [
                    clean_path_component(str(extracted.get(k, ""))).strip()
                    for k in match_folder_by
                    if not is_missing_value(extracted.get(k))
                ]
                if match_keywords:
                    all_matches = self.find_all_matching_folders_by_keywords(
                        self.config.target_base_dir, match_keywords
                    )
                    if all_matches:
                        all_matches.sort(key=_count_missing_placeholders)
                        existing_folder = all_matches[0]
                        other_matching_folders = all_matches[1:]

        target_folder_name = render_folder_name(
            extracted,
            routing_cfg=routing_cfg,
            optional_fields=optional_fields,
            folder_structure=getattr(self.config, "folder_structure", None),
            delimiter=getattr(self.config, "folder_delimiter", "--"),
        )

        target_dir = os.path.join(self.config.target_base_dir, target_folder_name)
        active_target: str = target_dir

        if existing_folder:
            existing_folder_name = os.path.basename(existing_folder)
            existing_missing_count = _count_missing_placeholders(existing_folder)
            target_missing_count = _count_missing_placeholders(target_folder_name)

            if target_missing_count < existing_missing_count and os.path.abspath(existing_folder) != os.path.abspath(
                target_dir
            ):
                renamed = False
                if not os.path.exists(target_dir):
                    # Try direct atomic directory rename with retries for transient locks
                    for attempt in range(3):
                        try:
                            logger.info("[+] Renaming existing case folder to complete metadata.")
                            logger.debug(
                                "[+] Renaming existing case folder: '%s' -> '%s'",
                                existing_folder_name,
                                target_folder_name,
                            )
                            os.rename(existing_folder, target_dir)
                            renamed = True
                            active_target = target_dir
                            break
                        except OSError as e:
                            if attempt < 2:
                                time.sleep(0.5)
                            else:
                                logger.warning(
                                    f"[!] Direct rename of case folder failed: {e}. Falling back to file migration."
                                )

                if not renamed:
                    # Target directory already exists or direct rename failed -> migrate files safely
                    try:
                        self._migrate_folder_contents(existing_folder, target_dir)
                        logger.info("[+] Migrated contents of incomplete case folder.")
                        logger.debug(
                            "[+] Migrated contents of case folder: '%s' -> '%s'",
                            existing_folder_name,
                            target_folder_name,
                        )
                        active_target = target_dir
                    except Exception as e:
                        logger.warning(f"[!] Migration of case folder failed: {e}")
                        active_target = existing_folder
            else:
                logger.info("[*] Using existing case folder.")
                logger.debug("[*] Using existing case folder: '%s'", existing_folder_name)
                active_target = existing_folder
        else:
            logger.info("[+] Creating new case folder.")
            logger.debug("[+] Creating new case folder: '%s'", target_folder_name)
            os.makedirs(target_dir, exist_ok=True)
            active_target = target_dir

        # Consolidate any remaining orphaned incomplete folders for the same match keywords
        for orphan in other_matching_folders:
            if os.path.exists(orphan) and os.path.abspath(orphan) != os.path.abspath(active_target):
                orphan_missing = _count_missing_placeholders(orphan)
                if orphan_missing > 0:
                    orphan_name = os.path.basename(orphan)
                    try:
                        logger.info("[+] Consolidating orphaned incomplete case folder.")
                        logger.debug(
                            "[+] Consolidating orphaned incomplete folder '%s' -> '%s'",
                            orphan_name,
                            os.path.basename(active_target),
                        )
                        self._migrate_folder_contents(orphan, active_target)
                    except Exception as e:
                        logger.warning("[!] Consolidation of orphan folder failed: %s", e)

        return active_target

    def move_file(self, filepath: str, target_dir: str, target_filename: str) -> str:
        """Safely moves a file into the target directory."""
        target_filepath = deduplicate_path(os.path.join(target_dir, target_filename))
        logger.info(f"[+] Moving file '{os.path.basename(filepath)}' -> [case archive]")
        logger.debug("[+] Moving file '%s' -> '%s'", os.path.basename(filepath), target_filepath)
        safe_move(filepath, target_filepath)
        return target_filepath

    def copy_file(self, filepath: str, target_dir: str, target_filename: str) -> str:
        """Safely copies a file into the target directory."""
        target_filepath = deduplicate_path(os.path.join(target_dir, target_filename))
        logger.info(f"[+] Copying file '{os.path.basename(filepath)}' -> [case archive]")
        logger.debug("[+] Copying file '%s' -> '%s'", os.path.basename(filepath), target_filepath)
        safe_copy(filepath, target_filepath)
        return target_filepath

    def mark_for_review(
        self,
        filepath: str,
        reason: str = "Extraction failed",
        extracted: dict[str, Any] | None = None,
    ) -> None:
        """Creates a sidecar .meta JSON file to flag documents requiring manual review."""
        meta_path = filepath + ".meta"
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        meta: dict[str, Any] = {
            "status": "review",
            "reason": reason,
            "grund": reason,  # Backward compatibility alias
            "zeit": now_iso,
            "timestamp": now_iso,
            "filename": os.path.basename(filepath),
            "dateiname": os.path.basename(filepath),
        }
        if extracted:
            extracted_raw = {}
            for k, v in extracted.items():
                if k == "page_results" and isinstance(v, list):
                    clean_page_results = []
                    for pr in v:
                        if isinstance(pr, dict):
                            clean_pr = {}
                            for pr_k, pr_v in pr.items():
                                if pr_k not in ["images", "raw_images", "_img", "raw"]:
                                    if isinstance(pr_v, str):
                                        clean_pr[pr_k] = clean_path_component(pr_v)
                                    elif isinstance(pr_v, (set, tuple)):
                                        clean_pr[pr_k] = list(pr_v)
                                    else:
                                        clean_pr[pr_k] = pr_v
                            clean_page_results.append(clean_pr)
                    extracted_raw["page_results"] = clean_page_results
                elif k not in ["images", "raw_images", "_img", "raw"]:
                    if isinstance(v, str):
                        extracted_raw[k] = clean_path_component(v)
                    elif isinstance(v, (set, tuple)):
                        extracted_raw[k] = list(v)
                    else:
                        extracted_raw[k] = v
            meta["extracted"] = extracted_raw
            if "_inherited_fields" in extracted:
                meta["inherited_fields"] = extracted["_inherited_fields"]
            if "_inherited_from" in extracted:
                meta["inherited_from"] = extracted["_inherited_from"]

        # If existing .meta exists, preserve user-added metadata / fields
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if isinstance(existing, dict):
                    merged = dict(existing)
                    merged.update(meta)
                    meta = merged
            except Exception as e:
                logger.debug("[FileService] Could not read existing .meta '%s': %s", meta_path, e)

        # Write to unique temp file ending with .tmp.meta (to satisfy inbox scanner and folder cleanup)
        tmp_path = f"{filepath}.{uuid.uuid4().hex}.tmp.meta"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)

            delays = [0.05, 0.1, 0.25, 0.5]
            replaced = False
            for attempt, delay in enumerate(delays, start=1):
                try:
                    os.replace(tmp_path, meta_path)
                    replaced = True
                    break
                except OSError:
                    if attempt == len(delays):
                        raise
                    time.sleep(delay)

            if replaced:
                logger.info("[*] Marked file for review: '%s' (Reason: %s)", os.path.basename(filepath), reason)
        except (OSError, TypeError, ValueError) as e:
            logger.error(f"[!] Error writing sidecar file '{meta_path}': {e}")
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def mark_as_processed(
        self,
        filepath: str,
        extracted: dict[str, Any] | None = None,
        routed_paths: list[str] | None = None,
    ) -> bool:
        """Creates or updates a sidecar .meta JSON file to flag documents as processed."""
        meta_path = filepath + ".meta"
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        stat = None
        if os.path.exists(filepath):
            try:
                stat = os.stat(filepath)
            except OSError:
                stat = None

        meta: dict[str, Any] = {
            "status": "processed",
            "abgearbeitet": True,
            "zeit": now_iso,
            "timestamp": now_iso,
            "filename": os.path.basename(filepath),
            "dateiname": os.path.basename(filepath),
            "source_mtime": stat.st_mtime if stat else 0.0,
            "source_size": stat.st_size if stat else 0,
        }
        if routed_paths:
            meta["target_files"] = list(routed_paths)

        if extracted:
            extracted_raw = {}
            for k, v in extracted.items():
                if k == "page_results" and isinstance(v, list):
                    clean_page_results = []
                    for pr in v:
                        if isinstance(pr, dict):
                            clean_pr = {}
                            for pr_k, pr_v in pr.items():
                                if pr_k not in ["images", "raw_images", "_img", "raw"]:
                                    if isinstance(pr_v, str):
                                        clean_pr[pr_k] = clean_path_component(pr_v)
                                    elif isinstance(pr_v, (set, tuple)):
                                        clean_pr[pr_k] = list(pr_v)
                                    else:
                                        clean_pr[pr_k] = pr_v
                            clean_page_results.append(clean_pr)
                    extracted_raw["page_results"] = clean_page_results
                elif k not in ["images", "raw_images", "_img", "raw"]:
                    if isinstance(v, str):
                        extracted_raw[k] = clean_path_component(v)
                    elif isinstance(v, (set, tuple)):
                        extracted_raw[k] = list(v)
                    else:
                        extracted_raw[k] = v
            meta["extracted"] = extracted_raw
            if "_inherited_fields" in extracted:
                meta["inherited_fields"] = extracted["_inherited_fields"]
            if "_inherited_from" in extracted:
                meta["inherited_from"] = extracted["_inherited_from"]

        # If existing .meta exists, preserve user-added metadata / fields but clear review markers
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if isinstance(existing, dict):
                    merged = dict(existing)
                    merged.update(meta)
                    merged.pop("grund", None)
                    merged.pop("reason", None)
                    meta = merged
            except Exception as e:
                logger.debug("[FileService] Could not read existing .meta '%s': %s", meta_path, e)

        # Write to unique temp file ending with .tmp.meta (atomic replace with retry)
        tmp_path = f"{filepath}.{uuid.uuid4().hex}.tmp.meta"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)

            delays = [0.05, 0.1, 0.25, 0.5, 1.0]
            replaced = False
            for attempt, delay in enumerate(delays, start=1):
                try:
                    os.replace(tmp_path, meta_path)
                    replaced = True
                    break
                except OSError:
                    if attempt == len(delays):
                        raise
                    time.sleep(delay)

            if replaced:
                logger.info("[*] Marked file as processed: '%s'", os.path.basename(filepath))
                return True
            return False
        except (OSError, TypeError, ValueError) as e:
            logger.error(f"[!] Error writing sidecar file '{meta_path}': {e}")
            return False
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def is_file_processed(self, filepath: str) -> bool:
        """Checks whether a file has already been processed and its .meta sidecar is fresh."""
        return is_file_processed_and_fresh(filepath)

    def split_multi_page_pdf(
        self,
        filepath: str,
        page_results: list[dict[str, Any]],
        extracted_base: dict[str, Any],
        find_doc_type_cfg_fn: Any,
        optional_fields: set | None = None,
        save_empty_pages: bool = False,
        keep_source: bool = False,
    ) -> bool:
        """Splits a batch PDF into multiple partial PDFs based on page groups."""
        if not self.can_split_pdf:
            logger.error("[!] PyMuPDF ('fitz') is missing. Cannot split batch PDF!")
            return False

        filename = os.path.basename(filepath)
        if not page_results:
            logger.warning(f"[!] No page results provided to split '{filepath}'. Aborting without deleting source.")
            return False

        logger.info(f"[*] Splitting batch PDF '{filename}' into {len(page_results)} separate files...")
        optional_fields = optional_fields or set()
        saved_files: list[str] = []
        routed_entries: list[tuple[str, str, str, dict[str, Any]]] = []

        try:
            with fitz.open(filepath) as doc:  # type: ignore[assignment]
                # Pre-flight page coverage assertion to prevent silent data loss
                total_doc_pages = set(range(1, len(doc) + 1))
                covered_pages: set[int] = set()
                for group_res in page_results:
                    for p in group_res.get("pages", []):
                        if isinstance(p, int):
                            covered_pages.add(p)

                uncovered_pages = total_doc_pages - covered_pages
                if uncovered_pages:
                    logger.error(
                        f"[!] PDF Split Pre-Flight Check failed for '{filename}': Missing coverage for pages "
                        f"{sorted(uncovered_pages)} of {len(doc)}. Aborting split to prevent data loss."
                    )
                    self.mark_for_review(
                        filepath,
                        reason=f"Incomplete page coverage during split (uncovered pages {sorted(uncovered_pages)})",
                        extracted=extracted_base,
                    )
                    return False

                for group_res in page_results:
                    g_type = group_res.get("Document", "UNKNOWN")
                    g_pages = group_res.get("pages", [])

                    if g_type.upper() in ("LEER", "BLANK") and not save_empty_pages:
                        logger.info(f"[-] Skipping empty/blank pages {g_pages} in split output.")
                        continue

                    part_extracted = dict(group_res)
                    part_extracted["Document"] = g_type

                    for k, v in extracted_base.items():
                        if k not in {
                            "Document",
                            "pages",
                            "page_results",
                            "vision_description",
                        } and (
                            k not in part_extracted or not part_extracted[k] or part_extracted[k] == MISSING_PLACEHOLDER
                        ):
                            part_extracted[k] = v

                    _, g_info = find_doc_type_cfg_fn(g_type)
                    g_routing = g_info.get("routing") or {} if g_info else {}
                    g_val = g_info.get("validation") or {} if g_info else {}
                    g_opt = set(g_val.get("optional_fields", []))

                    g_is_dependent = bool(g_info.get("dependent", False)) if g_info else False
                    if g_is_dependent:
                        g_opt = g_opt | optional_fields

                    target_dir = self.determine_target_directory(
                        extracted=part_extracted,
                        routing_cfg=g_routing,
                        optional_fields=g_opt,
                    )

                    _, orig_ext = os.path.splitext(filepath.lower())
                    target_filename = render_filename(
                        part_extracted,
                        routing_cfg=g_routing,
                        ext=orig_ext,
                        optional_fields=g_opt,
                        fallbacks={"Document": g_type},
                    )

                    with fitz.open() as new_doc:  # type: ignore[assignment]
                        for p_idx in g_pages:
                            new_doc.insert_pdf(doc, from_page=p_idx - 1, to_page=p_idx - 1)

                        target_filepath = deduplicate_path(os.path.join(target_dir, target_filename))
                        new_doc.save(target_filepath, garbage=4, deflate=True, clean=True)
                        saved_files.append(target_filepath)
                        routed_entries.append((target_dir, os.path.basename(target_filepath), g_type, part_extracted))

                    logger.info(f"[+] Partial PDF (pages {g_pages}) saved successfully.")
                    logger.debug("[+] Partial PDF '%s' (pages %s) saved successfully.", target_filepath, g_pages)

            if keep_source:
                marked = self.mark_as_processed(
                    filepath, extracted=extracted_base, routed_paths=saved_files
                )
                if not marked:
                    logger.error(
                        f"[!] Failed to mark source file '{filepath}' as processed after split. Rolling back output files."
                    )
                    for sf in saved_files:
                        try:
                            if os.path.exists(sf):
                                os.remove(sf)
                        except OSError:
                            pass
                    self.mark_for_review(
                        filepath,
                        reason="Failed to write processed .meta sidecar after split",
                        extracted=extracted_base,
                    )
                    return False
            else:
                remove_source_with_meta(filepath)
        except Exception as e:
            logger.error(f"[!] Error reading or splitting '{filepath}': {e}")
            for sf in saved_files:
                try:
                    if os.path.exists(sf):
                        os.remove(sf)
                except OSError:
                    pass
            self.mark_for_review(filepath, reason=f"PDF splitting error: {e}", extracted=extracted_base)
            return False

        # Persist case metadata strictly outside the rollback try block so a sidecar error
        # can never delete already-committed split PDFs.
        for r_dir, r_name, r_type, r_data in routed_entries:
            self._persist_case_doc_safe(r_dir, r_name, r_type, r_data)
        return True

    def save_filtered_pdf(
        self,
        src_path: str,
        dst_path: str,
        kept_pages: list[int],
        keep_source: bool = False,
        extracted: dict[str, Any] | None = None,
        doc_type: str = "UNKNOWN",
    ) -> str | None:
        """Saves a PDF without empty pages. Returns target_filepath on success, None on failure."""
        if not self.can_split_pdf:
            logger.error("[FileService] PyMuPDF is not installed. Cannot filter PDF pages.")
            return None
        if not os.path.exists(src_path):
            logger.warning(f"[!] Source file '{src_path}' no longer exists for filtering.")
            return None
        if not kept_pages:
            logger.warning(f"[!] No pages provided to keep for '{src_path}'.")
            return None

        # Pre-flight guard against in-place self-overwrite
        try:
            if os.path.exists(dst_path) and os.path.samefile(src_path, dst_path):
                logger.error("[!] Source and destination resolve to the same file: %s", src_path)
                return None
        except OSError:
            pass

        target_filepath = deduplicate_path(dst_path)
        try:
            target_dir = os.path.dirname(target_filepath)
            if target_dir:
                os.makedirs(target_dir, exist_ok=True)
            with fitz.open(src_path) as doc:  # type: ignore[assignment]
                with fitz.open() as new_doc:  # type: ignore[assignment]
                    for p_idx in kept_pages:
                        new_doc.insert_pdf(doc, from_page=p_idx - 1, to_page=p_idx - 1)
                    new_doc.save(target_filepath, garbage=4, deflate=True, clean=True)

            if keep_source:
                marked = self.mark_as_processed(src_path, extracted=extracted, routed_paths=[target_filepath])
                if not marked:
                    logger.error(
                        "[!] Failed to mark source file '%s' as processed after saving filtered PDF. Cleaning up output to prevent duplicate processing.",
                        src_path,
                    )
                    try:
                        if os.path.exists(target_filepath):
                            os.remove(target_filepath)
                    except OSError:
                        pass
                    return None
            else:
                removed = remove_source_with_meta(src_path)
                if not removed and os.path.exists(src_path):
                    logger.error(
                        "[!] Failed to remove source file '%s' after saving filtered PDF. Cleaning up output to prevent duplicate processing.",
                        src_path,
                    )
                    try:
                        if os.path.exists(target_filepath):
                            os.remove(target_filepath)
                    except OSError:
                        pass
                    return None
        except Exception as e:
            logger.error(f"[!] Error saving filtered PDF for '{src_path}': {e}")
            try:
                if os.path.exists(target_filepath):
                    os.remove(target_filepath)
            except OSError:
                pass
            return None

        self._persist_case_doc_safe(
            os.path.dirname(target_filepath),
            os.path.basename(target_filepath),
            doc_type,
            extracted,
        )
        return target_filepath
