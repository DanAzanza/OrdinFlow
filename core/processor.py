"""
OrdinFlow — Document Processor Orchestrator Module
Lean main orchestrator for classification, extraction, routing, and thread lifecycle control.
"""

import copy
import gc
import logging
import os
import threading
import time
from typing import Any

from core.config import AppConfig
from core.extraction_pipeline import ExtractionPipeline
from core.file_service import FileService, is_file_processed_and_fresh
from core.image_processing import ImagePreprocessor
from core.routing import render_filename
from core.utils import (
    MISSING_PLACEHOLDER,
    clean_path_component,
    cleanup_empty_folder,
    format_result,
    is_missing_value,
    trash_source_with_meta,
    wait_until_unlocked,
)
from core.vision import LLMExtractor

logger = logging.getLogger(__name__)


class AllPagesEmptyError(Exception):
    """Raised when a document consists entirely of empty/blank pages."""


class DocumentProcessor:
    """Central orchestrator for document processing by combining specialized services."""

    def __init__(
        self,
        config: AppConfig,
        image_preprocessor: ImagePreprocessor | None = None,
        llm_extractor: LLMExtractor | None = None,
        file_service: FileService | None = None,
        extraction_pipeline: ExtractionPipeline | None = None,
    ):
        self.config = config
        self.image_preprocessor = image_preprocessor or ImagePreprocessor(config)
        self.llm_extractor = llm_extractor or LLMExtractor(config)
        self.file_service = file_service or FileService(config)
        self.extraction_pipeline = extraction_pipeline or ExtractionPipeline(
            config, self.image_preprocessor, self.llm_extractor
        )

        # Processing locks & thread control
        self.processing_lock = threading.Lock()
        self.processing_files: set = set()
        self.can_split_pdf = self.file_service.can_split_pdf

        # Pause/Resume event
        self._active_event = threading.Event()
        self._active_event.set()

        # Thread-safe statistics counters
        self._stats_lock = threading.Lock()
        self.stats_total = 0
        self.stats_success = 0
        self.stats_failed = 0
        self.stats_skipped = 0
        self.stats_total_duration = 0.0
        self._queue_size_cache_dir: str | None = None
        self._queue_size_cache_ts: float = 0.0
        self._cached_queue_size: int = 0

        # Document context for inherited data across multi-part files
        self.last_context: dict = {}
        self.last_optional_fields: set = set()
        self.last_extraction_fields: set = set()
        self.last_context_dir: str | None = None
        self.last_context_time: float = 0.0
        self.last_context_filename: str = ""

    def reset_context(self) -> None:
        """Resets inter-document context memory to prevent data leakage across distinct batches."""
        self.last_context = {}
        self.last_optional_fields = set()
        self.last_extraction_fields = set()
        self.last_context_dir = None
        self.last_context_time = 0.0
        self.last_context_filename = ""

    # --- Pause/Resume Control ---
    def pause(self):
        """Pauses document processing."""
        self._active_event.clear()
        logger.info("[*] Processing PAUSED.")

    def resume(self):
        """Resumes document processing."""
        self._active_event.set()
        logger.info("[*] Processing RESUMED.")

    def is_paused(self) -> bool:
        """Returns True if processing is paused."""
        return not self._active_event.is_set()

    def wait_if_paused(self):
        """Blocks while processing is paused."""
        self._active_event.wait()

    # --- Statistics ---
    def get_stats(self) -> dict[str, Any]:
        """Returns a thread-safe snapshot of processing statistics."""
        with self._stats_lock:
            total = self.stats_total
            success = self.stats_success
            failed = self.stats_failed
            skipped = self.stats_skipped
            duration = self.stats_total_duration

        avg = (duration / total) if total > 0 else 0.0
        now = time.time()
        watch_dir = getattr(self.config, "watch_dir", "") or ""
        with self._stats_lock:
            if self._queue_size_cache_dir == watch_dir and (now - self._queue_size_cache_ts) < 2.0:
                queue_count = self._cached_queue_size
            else:
                queue_count = -1

        if queue_count < 0:
            queue_count = 0
            try:
                if watch_dir and os.path.exists(watch_dir):
                    valid_exts = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}
                    queue_count = sum(
                        1
                        for root, _, files in os.walk(watch_dir)
                        for f in files
                        if os.path.splitext(f.lower())[1] in valid_exts
                        and not os.path.exists(os.path.join(root, f + ".meta"))
                    )
            except (OSError, ValueError) as e:
                logger.debug("Error retrieving queue size: %s", e)
            with self._stats_lock:
                self._queue_size_cache_dir = watch_dir
                self._queue_size_cache_ts = now
                self._cached_queue_size = queue_count

        return {
            "total": total,
            "success": success,
            "failed": failed,
            "skipped": skipped,
            "avg_duration": round(avg, 1),
            "paused": self.is_paused(),
            "queue_size": queue_count,
        }

    def log_stats(self):
        """Logs processing statistics."""
        stats = self.get_stats()
        logger.info("=" * 60)
        logger.info(
            f"[*] STATS: {stats['total']} processed, "
            f"{stats['success']} successful, "
            f"Ø {stats['avg_duration']:.1f}s per file"
        )
        logger.info("=" * 60)

    # --- Delegated helper methods for backward compatibility & tests ---
    def _classify_single_page(self, raw_img: Any, idx: int, pdf_path: str | None = None) -> dict[str, Any]:
        return self.extraction_pipeline.classify_single_page(raw_img, idx, pdf_path=pdf_path)

    def _process_page_group(self, doc_type: str, group_pages: list) -> dict | None:
        res = self._process_document_pages(group_pages)
        if res:
            res["Document"] = doc_type
        return res

    def _process_document_pages(self, document_pages: list) -> dict | None:
        return self.extraction_pipeline.process_document_pages(document_pages)

    def _validate_extracted_data(self, extracted: dict[str, Any] | None) -> tuple[bool, str]:
        return self.extraction_pipeline.validate_extracted_data(extracted)

    def _determine_target_directory(
        self,
        extracted: dict[str, Any],
        routing_cfg: dict[str, Any] | None = None,
        optional_fields: set | None = None,
        extraction_fields: set | None = None,
    ) -> str:
        return self.file_service.determine_target_directory(extracted, routing_cfg, optional_fields)

    def _move_and_compress_file(self, filepath: str, target_dir: str, target_filename: str) -> str:
        return self.file_service.move_file(filepath, target_dir, target_filename)

    def _copy_file(self, filepath: str, target_dir: str, target_filename: str) -> str:
        return self.file_service.copy_file(filepath, target_dir, target_filename)

    def _transfer_and_mark_routed_file(
        self,
        filepath: str,
        target_dir: str,
        target_filename: str,
        extracted: dict[str, Any],
        keep_source: bool,
        raw_extracted: dict[str, Any] | None = None,
        doc_type: str = "UNKNOWN",
    ) -> bool:
        """Transfers file to destination, writes sidecar metadata, and rolls back on failure."""
        effective_case_data = raw_extracted if raw_extracted is not None else extracted
        if keep_source:
            target_fp = self._copy_file(filepath, target_dir, target_filename)
            marked = self.file_service.mark_as_processed(
                filepath, extracted=effective_case_data, routed_paths=[target_fp]
            )
            if not marked:
                try:
                    if os.path.exists(target_fp):
                        os.remove(target_fp)
                except OSError:
                    pass
                self._mark_for_review(filepath, "Failed to write processed .meta sidecar", effective_case_data)
                return False
            self.file_service._persist_case_doc_safe(
                target_dir, os.path.basename(target_fp), doc_type, effective_case_data
            )
            return True
        else:
            target_fp = self._move_and_compress_file(filepath, target_dir, target_filename)
            self.file_service._persist_case_doc_safe(
                target_dir, os.path.basename(target_fp), doc_type, effective_case_data
            )
            return True

    def _mark_for_review(
        self,
        filepath: str,
        reason: str = "Extraction failed",
        extracted: dict[str, Any] | None = None,
    ) -> None:
        self.file_service.mark_for_review(filepath, reason, extracted)

    # --- Extraction & Hybrid Voting ---
    def extract_hybrid_voting(self, filepath: str, save_empty_pages: bool = False) -> dict[str, Any] | None:
        """Analyses and extracts data across all pages of a document."""
        raw_images = self.image_preprocessor.create_raw_source_images(filepath)
        if not raw_images:
            return None

        classified_pages = [
            self._classify_single_page(raw_img, idx, pdf_path=filepath) for idx, raw_img in enumerate(raw_images)
        ]
        for p in classified_pages:
            p["initial_matched_name"] = p.get("matched_name", "")

        is_all_empty = all(p["matched_name"].upper() == "LEER" for p in classified_pages)
        if is_all_empty and not save_empty_pages:
            raise AllPagesEmptyError("Document consists entirely of empty pages")

        if save_empty_pages:
            non_empty_pages = classified_pages
        else:
            non_empty_pages = [p for p in classified_pages if p["matched_name"].upper() != "LEER"]

        if not non_empty_pages:
            return None

        # 1. Group pages by document type for routing and optional PDF splitting
        groups = []
        current_group = []
        current_type = None
        for p in non_empty_pages:
            t = p["initial_matched_name"]
            if save_empty_pages and t.upper() == "LEER" and current_type is not None:
                t = current_type
                p = dict(p)
                p["matched_name"] = current_type
                p["initial_matched_name"] = current_type
            if current_type is None:
                current_type = t
                current_group.append(p)
            elif t == current_type:
                current_group.append(p)
            else:
                groups.append((current_type, current_group))
                current_type = t
                current_group = [p]
        if current_group:
            groups.append((current_type, current_group))

        if not groups:
            return None

        # Combine unioned field schemas across all detected doc_type groups in the PDF
        detected_types: list[str] = []
        for g_type, _ in groups:
            if not is_missing_value(g_type) and g_type.upper() not in ("LEER", "UNKNOWN") and g_type not in detected_types:
                detected_types.append(g_type)

        if len(detected_types) > 1:
            compound_doc_type = "+".join(detected_types)
            _, unioned_info = self.llm_extractor.find_doc_type_config(compound_doc_type)
            # Propagate unioned schema to valid non-empty pages so all extraction tiers query the unioned schema
            for p in non_empty_pages:
                if p.get("initial_matched_name", "").upper() not in ("LEER", "UNKNOWN"):
                    p["matched_name"] = compound_doc_type
                    p["matched_info"] = unioned_info

        # 2. Unified Tiered Extraction across ALL pages in one shared PDF pool
        doc_res = self._process_document_pages(non_empty_pages)
        if not doc_res:
            logger.warning(f"[-] No valid extraction results for '{os.path.basename(filepath)}'.")
            return None

        # 3. Build page_results for each split group with the shared PDF-wide metadata
        page_results = []
        for doc_type, group_pages in groups:
            g_nums = [p["page_num"] for p in group_pages]
            g_res = dict(doc_res)
            g_res["Document"] = doc_type
            g_res["pages"] = g_nums
            _, g_info = self.llm_extractor.find_doc_type_config(doc_type)
            if g_info.get("validation", {}).get("signature_required", False):
                page_sigs = doc_res.get("_page_signatures", {})
                if page_sigs:
                    g_res["Signed"] = any(page_sigs.get(pn, False) for pn in g_nums)
                else:
                    g_res["Signed"] = doc_res.get("Signed", False)
            else:
                g_res["Signed"] = False
            page_results.append(g_res)

        # Include empty pages in page_results if present, ensuring complete page coverage for splitting
        if not save_empty_pages:
            empty_page_nums = [p["page_num"] for p in classified_pages if p.get("initial_matched_name", "").upper() == "LEER"]
            if empty_page_nums:
                page_results.append({
                    "Document": "LEER",
                    "pages": empty_page_nums,
                })

        final_doc = dict(doc_res)
        doc_types = [g[0] for g in groups if not is_missing_value(g[0]) and g[0].upper() not in ("LEER", "UNKNOWN")]
        final_doc["Document"] = "+".join(doc_types) if doc_types else (groups[0][0] if groups else MISSING_PLACEHOLDER)
        final_doc["page_results"] = page_results

        logger.debug(f"[+] Consolidated final result: {format_result(final_doc)}")
        doc_type = final_doc.get("Document", "Unknown")
        extracted_fields_count = len([
            k for k in final_doc.keys()
            if k not in ("page_results", "Document", "description", "vision_description")
        ])
        logger.info(
            f"[+] Extraction complete for document: type='{doc_type}', {extracted_fields_count} fields extracted"
        )
        return final_doc

    # --- Main Processing Logic ---
    def process_and_route_file(
        self,
        filepath: str,
        split_multi_documents: bool = True,
        save_empty_pages: bool = False,
        force: bool = False,
        doc_types_override: dict[str, Any] | None = None,
    ) -> bool:
        """Classifies, extracts, and routes a document."""
        start_time = time.time()
        filename = os.path.basename(filepath)
        if not os.path.exists(filepath):
            logger.warning(f"[!] File '{filename}' no longer exists.")
            return False

        if not force and is_file_processed_and_fresh(filepath):
            logger.info(f"[*] File '{filename}' is already processed and marked as done. Skipping.")
            return True

        with self.processing_lock:
            if filepath in self.processing_files:
                logger.warning(f"[!] File '{filename}' is already being processed. Skipping duplicate invocation.")
                return False
            self.processing_files.add(filepath)

        stats_recorded = False

        def _record_stat(status: str, duration: float = 0.0) -> None:
            nonlocal stats_recorded
            if stats_recorded:
                return
            with self._stats_lock:
                self.stats_total += 1
                if status == "success":
                    self.stats_success += 1
                elif status == "failed":
                    self.stats_failed += 1
                elif status == "skipped":
                    self.stats_skipped += 1
                self.stats_total_duration += duration
                self._queue_size_cache_ts = 0.0
            stats_recorded = True

        try:
            self.wait_if_paused()
            logger.info(f"======== Processing: {filename} ========")
            if not wait_until_unlocked(filepath, retries=5, delay=1.0):
                logger.warning(f"[!] File '{filename}' remained locked after 5 attempts.")
                _record_stat("failed", time.time() - start_time)
                return False

            extracted = self.extract_hybrid_voting(filepath, save_empty_pages=save_empty_pages)

            is_dependent_doc = False
            routing_cfg = {}
            optional_fields = set()
            extraction_fields = set()
            is_valid, reason = False, "No data extracted"
            matched_type = ""
            raw_doc_type = ""
            raw_extracted: dict[str, Any] | None = None

            if extracted:
                raw_doc_type = clean_path_component(extracted.get("Document", ""))
                matched_type, matched_info = self.llm_extractor.find_doc_type_config(
                    raw_doc_type, doc_types_override=doc_types_override
                )

                if matched_info:
                    routing_cfg = matched_info.get("routing") or {}
                    validation_cfg = matched_info.get("validation") or {}
                    optional_fields = set(validation_cfg.get("optional_fields", []))
                    extraction_fields = set(matched_info.get("extraction_fields", {}).keys())

                if not routing_cfg.get("archive", True):
                    logger.warning(f"[-] '{matched_type}' has archive=False and will not be archived.")
                    self._mark_for_review(filepath, f"{matched_type} – manual assignment required")
                    _record_stat("skipped", time.time() - start_time)
                    return False

                is_dependent_doc = bool(matched_info.get("dependent", False))
                curr_dir = os.path.dirname(os.path.abspath(filepath))
                is_context_fresh = (
                    bool(self.last_context)
                    and (self.last_context_dir is None or self.last_context_dir == curr_dir)
                    and (self.last_context_time == 0.0 or (time.time() - self.last_context_time <= 60.0))
                )

                inherited_fields: dict[str, Any] = {}
                if is_dependent_doc and is_context_fresh:
                    for k, v in self.last_context.items():
                        if is_missing_value(extracted.get(k)):
                            extracted[k] = v
                            inherited_fields[k] = v
                    if inherited_fields:
                        extracted["_inherited_fields"] = list(inherited_fields.keys())
                        if self.last_context_filename:
                            extracted["_inherited_from"] = self.last_context_filename
                        logger.info(
                            f"[*] Dependent document '{filename}' inherited fields {list(inherited_fields.keys())} from '{self.last_context_filename}'."
                        )
                    optional_fields = optional_fields | self.last_optional_fields
                    extraction_fields = extraction_fields | self.last_extraction_fields

                    # By default in medical/sensitive contexts, dependent documents inheriting fields require
                    # human confirmation in review, unless explicitly configured with review_on_inheritance: false
                    if matched_info.get("review_on_inheritance", True) and inherited_fields:
                        logger.warning(
                            f"[!] Dependent document '{filename}' requires confirmation on inheritance. Routing to review."
                        )
                        self._mark_for_review(
                            filepath,
                            f"Dependent document inherited {list(inherited_fields.keys())} from '{self.last_context_filename}' – confirmation required",
                            extracted=extracted,
                        )
                        _record_stat("skipped", time.time() - start_time)
                        return False
                elif is_dependent_doc and not is_context_fresh:
                    logger.info(
                        f"[*] Dependent document '{filename}' has no fresh parent context in '{curr_dir}'. Routing independently."
                    )

                raw_extracted = copy.deepcopy(extracted)
                for k, v in list(extracted.items()):
                    if isinstance(v, str) and not is_missing_value(v):
                        extracted[k] = clean_path_component(v).strip()

                if not is_dependent_doc:
                    self.last_context = dict(extracted)
                    self.last_optional_fields = set(optional_fields)
                    self.last_extraction_fields = set(extraction_fields)
                    self.last_context_dir = curr_dir
                    self.last_context_time = time.time()
                    self.last_context_filename = filename

                is_valid, reason = self._validate_extracted_data(extracted)

            if not os.path.exists(filepath):
                logger.warning(f"[!] File '{filename}' was removed or moved during processing. Skipping routing.")
                _record_stat("skipped", time.time() - start_time)
                return False

            if is_valid and extracted:
                _, orig_ext = os.path.splitext(filepath.lower())

                def _route_single_file() -> tuple[str, str]:
                    td = self._determine_target_directory(
                        extracted=extracted,
                        routing_cfg=routing_cfg,
                        optional_fields=optional_fields,
                    )
                    tf = render_filename(
                        extracted,
                        routing_cfg=routing_cfg,
                        ext=orig_ext,
                        optional_fields=optional_fields,
                        fallbacks={"Document": matched_type if matched_type else raw_doc_type},
                    )
                    return td, tf

                keep_source = bool(getattr(self.config, "keep_inbox_files", False))
                resolved_doc_type = matched_type if matched_type else raw_doc_type
                page_results = extracted.get("page_results", [])
                non_empty_doc_results = [
                    pr for pr in page_results if pr.get("Document", "").upper() not in ("LEER", "BLANK")
                ]
                if split_multi_documents and len(non_empty_doc_results) > 1:
                    success = self.file_service.split_multi_page_pdf(
                        filepath=filepath,
                        page_results=page_results,
                        extracted_base=raw_extracted or extracted,
                        find_doc_type_cfg_fn=self.llm_extractor.find_doc_type_config,
                        optional_fields=optional_fields,
                        save_empty_pages=save_empty_pages,
                        keep_source=keep_source,
                    )
                    if not success:
                        if not os.path.exists(filepath) or os.path.exists(f"{filepath}.meta"):
                            _record_stat("failed", time.time() - start_time)
                            return False
                        target_dir, target_filename = _route_single_file()
                        if not self._transfer_and_mark_routed_file(
                            filepath,
                            target_dir,
                            target_filename,
                            extracted,
                            keep_source,
                            raw_extracted=raw_extracted,
                            doc_type=resolved_doc_type,
                        ):
                            _record_stat("failed", time.time() - start_time)
                            return False
                else:
                    target_dir, target_filename = _route_single_file()
                    target_filepath = os.path.join(target_dir, target_filename)

                    kept_pages = []
                    doc_len = 0
                    if self.can_split_pdf and os.path.exists(filepath):
                        try:
                            import fitz

                            with fitz.open(filepath) as doc:
                                doc_len = len(doc)
                            for pr in page_results:
                                if pr.get("Document", "").upper() not in (
                                    "LEER",
                                    "BLANK",
                                ):
                                    kept_pages.extend(pr.get("pages", []))
                            kept_pages = sorted(set(kept_pages))
                        except (AttributeError, OSError, RuntimeError, ValueError):
                            logger.debug("Unable to determine PDF page list", exc_info=True)

                    if self.can_split_pdf and doc_len > 0 and len(kept_pages) < doc_len:
                        logger.info(f"[*] Saving PDF without empty pages. Keeping pages {kept_pages} of {doc_len}.")
                        saved_path = self.file_service.save_filtered_pdf(
                            filepath,
                            target_filepath,
                            kept_pages,
                            keep_source=keep_source,
                            extracted=raw_extracted or extracted,
                            doc_type=resolved_doc_type,
                        )
                        if not saved_path:
                            logger.warning(
                                "[!] Filtering empty pages failed for '%s'. Falling back to full document move.",
                                filename,
                            )
                            if not self._transfer_and_mark_routed_file(
                                filepath,
                                target_dir,
                                target_filename,
                                extracted,
                                keep_source,
                                raw_extracted=raw_extracted,
                                doc_type=resolved_doc_type,
                            ):
                                _record_stat("failed", time.time() - start_time)
                                return False
                    else:
                        if not self._transfer_and_mark_routed_file(
                            filepath,
                            target_dir,
                            target_filename,
                            extracted,
                            keep_source,
                            raw_extracted=raw_extracted,
                            doc_type=resolved_doc_type,
                        ):
                            _record_stat("failed", time.time() - start_time)
                            return False

                duration = time.time() - start_time
                _record_stat("success", duration)
                logger.info(f"[+] Processing of '{filename}' completed successfully after {duration:.2f} seconds.")
                return True
            else:
                if not os.path.exists(filepath):
                    logger.warning(f"[!] File '{filename}' no longer exists. Skipping sidecar creation.")
                    _record_stat("skipped", time.time() - start_time)
                    return False
                self._mark_for_review(filepath, reason, extracted)

                duration = time.time() - start_time
                _record_stat("failed", duration)
                logger.warning(f"[-] Processing of '{filename}' incomplete ({duration:.2f}s) — Reason: {reason}.")
                if extracted:
                    logger.debug(f"[-] Raw extracted data: {format_result(extracted)}")
                return False
        except AllPagesEmptyError:
            duration = time.time() - start_time
            logger.info(f"[-] '{filename}' consists only of empty pages and will be moved to trash.")
            trash_source_with_meta(filepath)
            _record_stat("skipped", duration)
            return True
        except FileNotFoundError:
            duration = time.time() - start_time
            logger.warning(f"[!] File '{filename}' was deleted during processing.")
            _record_stat("skipped", duration)
            return False
        except Exception as e:
            duration = time.time() - start_time
            logger.exception(f"[!] Error: {e}")
            _record_stat("failed", duration)
            if os.path.exists(filepath) and not os.path.exists(f"{filepath}.meta"):
                self._mark_for_review(filepath, f"Unhandled error: {type(e).__name__}: {e}")
            logger.error(f"[-] Processing of '{filename}' aborted due to error after {duration:.2f} seconds.")
            return False
        finally:
            with self.processing_lock:
                self.processing_files.discard(filepath)
            cleanup_empty_folder(os.path.dirname(filepath), stop_at=self.config.watch_dir)
            gc.collect()
