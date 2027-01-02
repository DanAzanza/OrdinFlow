"""Comprehensive unit, negative, boundary, and API tests for `.case.json` case metadata."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from core.case_metadata import (
    CASE_META_FILENAME,
    build_export_context,
    cascade_skill_rename_in_case_metadata,
    extract_fields_from_legacy_meta,
    load_case_metadata,
    merge_case_metadata_files,
    merge_fields,
    sanitize_extracted_fields,
    upsert_case_document,
)
from core.config import AppConfig
from core.file_service import FileService
from core.processor import DocumentProcessor
from core.skills.case_router import filter_matching_files, mark_file_skill_executed
from core.skills.engines.export_engine import ExportEngine
from core.skills.engines.gdt_engine import GDTEngine
from core.skills.loop_runner import execute_for_each_document
from core.skills.manager import SkillManager
from core.skills.models import SkillTask
from core.utils import cleanup_empty_folder
from routes.state import DashboardState

MINIMAL_1PAGE_PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R/Resources<<>>>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
    b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n190\n%%EOF\n"
)


# ── Sanitization, Merge & Priority ──


def test_sanitize_preserves_valid_scalars_and_drops_blobs_and_missing():
    raw = {
        "PatientID": "P-100",
        "Befundzeit": "14:30",
        "Diagnose": "Z.n. OP / St.p. Fraktur",
        "CountZero": 0,
        "ScoreZero": 0.0,
        "Signed": False,
        "MissingDash": "----",
        "MissingTag": "[MISSING]",
        "Empty": "   ",
        "NaNVal": float("nan"),
        "InfVal": float("inf"),
        "page_results": [{"pages": [1]}],
        "images": [b"raw"],
        "folder_name": "should_be_dropped",
        "Document": "Arztbrief",
        "_confidence": {"PatientID": 1.0},
        "Tags": ["A", "----", "", "B"],
    }
    cleaned = sanitize_extracted_fields(raw)
    assert cleaned == {
        "PatientID": "P-100",
        "Befundzeit": "14:30",
        "Diagnose": "Z.n. OP / St.p. Fraktur",
        "CountZero": 0,
        "ScoreZero": 0.0,
        "Signed": False,
        "Tags": ["A", "B"],
    }


def test_merge_fields_never_overwrites_valid_with_missing_and_updates_case_insensitively():
    existing = {"Nachname": "Mustermann", "PatientID": "P123", "Versichertennummer": "A123456789"}
    incoming = {
        "nachname": "----",
        "patientid": "P999",
        "Versichertennummer": "[MISSING]",
        "ICD10": "M54.5",
        "KassenIK": "",
    }
    merged = merge_fields(existing, incoming)
    assert merged == {
        "Nachname": "Mustermann",
        "PatientID": "P999",
        "Versichertennummer": "A123456789",
        "ICD10": "M54.5",
    }


def test_build_export_context_strict_case_insensitive_priority():
    folder_meta = {"Nachname": "FolderName", "PatientID": "FOLDER_ID", "Datum": "2026-01-01"}
    case_fields = {"patientid": "CASE_ID", "Versichertennummer": "CASE_VNR", "Befund": "CASE_BEF"}
    doc_fields = {"Befund": "DOC_BEF", "Diagnose": "DOC_DIAG"}
    explicit_ctx = {"PatientID": "EXPLICIT_ID", "Custom": "YES"}

    ctx = build_export_context(
        folder_meta=folder_meta,
        case_fields=case_fields,
        doc_fields=doc_fields,
        explicit_context=explicit_ctx,
    )
    assert ctx["Nachname"] == "FolderName"
    assert ctx["Datum"] == "2026-01-01"
    assert ctx["PatientID"] == "EXPLICIT_ID"
    assert ctx["Versichertennummer"] == "CASE_VNR"
    assert ctx["Befund"] == "DOC_BEF"
    assert ctx["Diagnose"] == "DOC_DIAG"
    assert ctx["Custom"] == "YES"


def test_extract_fields_from_legacy_meta_unpacks_extracted_and_top_level():
    legacy = {
        "status": "processed",
        "extracted": {"PatientID": "P-1", "Diagnose": "Grippe", "Missing": "----"},
        "ICD10": "J11",
        "Diagnose": "Akute Grippe",
        "executed_skills": ["s1"],
    }
    unpacked = extract_fields_from_legacy_meta(legacy)
    assert unpacked == {"PatientID": "P-1", "Diagnose": "Akute Grippe", "ICD10": "J11"}


# ── Windows Lock Resilience & Security Guards ──


def test_atomic_write_retries_on_transient_windows_lock(tmp_path: Path):
    case_dir = tmp_path / "case_retry"
    case_dir.mkdir()
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError(32, "Sharing violation")
        real_replace(src, dst)

    with (
        patch("core.case_metadata.os.replace", side_effect=flaky_replace),
        patch("core.case_metadata.time.sleep", return_value=None),
    ):
        ok = upsert_case_document(
            case_dir, "doc.pdf", "Arztbrief", {"PatientID": "P42"}, allowed_roots=[tmp_path]
        )

    assert ok is True
    assert attempts["count"] == 3
    loaded = load_case_metadata(case_dir, allowed_roots=[tmp_path])
    assert loaded is not None
    assert loaded["fields"]["PatientID"] == "P42"
    assert not list(case_dir.glob(".case.json.*.tmp"))


def test_persistent_read_lock_fails_closed_without_wiping_existing_case_json(tmp_path: Path):
    case_dir = tmp_path / "case_locked"
    case_dir.mkdir()
    assert upsert_case_document(
        case_dir, "doc1.pdf", "Arztbrief", {"PatientID": "P-KEEP"}, allowed_roots=[tmp_path]
    )
    case_path = case_dir / CASE_META_FILENAME
    before = case_path.read_text(encoding="utf-8")

    with (
        patch.object(Path, "open", side_effect=PermissionError(32, "Locked")),
        patch("core.case_metadata.time.sleep", return_value=None),
    ):
        ok = upsert_case_document(
            case_dir, "doc2.pdf", "Rezept", {"Diagnose": "New"}, allowed_roots=[tmp_path]
        )

    assert ok is False
    assert case_path.read_text(encoding="utf-8") == before


def test_security_guards_block_traversal_outside_root_and_symlink(tmp_path: Path):
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    case_dir = allowed / "case_1"
    case_dir.mkdir()

    # Path traversal
    assert upsert_case_document(str(case_dir / ".."), "a.pdf", "Doc", {"X": "1"}, allowed_roots=[allowed]) is False
    assert load_case_metadata(str(case_dir / "\x00bad"), allowed_roots=[allowed]) is None
    # Outside allowed_roots
    assert upsert_case_document(outside, "a.pdf", "Doc", {"X": "1"}, allowed_roots=[allowed]) is False
    assert load_case_metadata(outside, allowed_roots=[allowed]) is None

    # Symlink rejection (when OS permits creating symlinks)
    target = outside / "secret.json"
    target.write_text('{"fields": {"Secret": "LEAK"}}', encoding="utf-8")
    symlink_path = case_dir / CASE_META_FILENAME
    try:
        symlink_path.symlink_to(target)
    except (OSError, NotImplementedError):
        return
    assert load_case_metadata(case_dir, allowed_roots=[allowed]) is None
    assert upsert_case_document(case_dir, "a.pdf", "Doc", {"X": "1"}, allowed_roots=[allowed]) is False


# ── Raw Value Preservation Through DocumentProcessor ──


def test_processor_persists_unmangled_values_in_case_json(tmp_path: Path):
    config = AppConfig(base_dir=str(tmp_path))
    config.watch_dir = str(tmp_path / "Inbox")
    config.target_base_dir = str(tmp_path / "Cases")
    config.folder_delimiter = "__"
    config.folder_structure = ["{Datum}", "{Nachname}"]
    config.document_types = {
        "Arztbrief": {
            "extraction_fields": {
                "Datum": "Date",
                "Nachname": "Last name",
                "Befundzeit": "Time",
                "Diagnose": "Diagnosis",
                "ICD10": "ICD-10",
                "PatientID": "Patient ID",
            },
            "routing": {"archive": True, "filename_template": "Arztbrief__{Nachname}"},
        }
    }
    config.setup_paths()
    processor = DocumentProcessor(config)

    inbox_pdf = Path(config.watch_dir) / "scan.pdf"
    inbox_pdf.write_bytes(MINIMAL_1PAGE_PDF_BYTES)

    mock_extracted = {
        "Document": "Arztbrief",
        "Datum": "15-03-2026",
        "Nachname": "Mustermann",
        "Befundzeit": "14:30",
        "Diagnose": "Z.n. OP / Lumbalgie",
        "ICD10": "M54.5",
        "PatientID": "P-777",
    }

    with patch.object(processor, "extract_hybrid_voting", return_value=mock_extracted):
        assert processor.process_and_route_file(str(inbox_pdf)) is True

    case_dir = Path(config.target_base_dir) / "15-03-2026__Mustermann"
    meta = load_case_metadata(case_dir, allowed_roots=[config.target_base_dir])
    assert meta is not None
    assert meta["fields"]["Befundzeit"] == "14:30"
    assert meta["fields"]["Diagnose"] == "Z.n. OP / Lumbalgie"
    assert meta["fields"]["ICD10"] == "M54.5"
    assert meta["fields"]["PatientID"] == "P-777"
    assert list(case_dir.glob("*.meta")) == []


# ── Folder Consolidation & Cleanup ──


def test_folder_consolidation_merges_case_json_and_approved_without_dedup(tmp_path: Path):
    cases_dir = tmp_path / "Cases"
    cases_dir.mkdir()
    config = AppConfig(base_dir=str(tmp_path))
    config.target_base_dir = str(cases_dir)
    config.folder_structure = ["{Datum}", "{Produkt}", "{Nachname}", "{Vorname}"]
    config.folder_delimiter = "__"
    config.match_folder_by = ["Nachname", "Vorname"]
    fs = FileService(config)

    orphan = cases_dir / "----__----__Blumenau__Klaus"
    orphan.mkdir()
    (orphan / ".approved").write_text("approved orphan", encoding="utf-8")
    (orphan / "doc.pdf").write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    (orphan / CASE_META_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "updated_at": "2026-03-01T10:00:00+00:00",
                "fields": {"PatientID": "P-OLD", "KassenIK": "104212059", "Diagnose": "Old"},
                "documents": {
                    "doc.pdf": {
                        "document_type": "Rezept",
                        "fields": {"Diagnose": "Old"},
                        "routed_at": "2026-03-01T10:00:00+00:00",
                        "executed_skills": ["skill_a"],
                        "skill_execution_history": {"skill_a": 100.0},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    target = cases_dir / "13-03-2026__Einlagen__Blumenau__Klaus"
    target.mkdir()
    (target / ".approved").write_text("approved target", encoding="utf-8")
    (target / "doc.pdf").write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    (target / CASE_META_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "updated_at": "2026-03-13T10:00:00+00:00",
                "fields": {"PatientID": "P-NEW", "KassenIK": "----", "ICD10": "M21.4"},
                "documents": {
                    "doc.pdf": {
                        "document_type": "Einlagen",
                        "fields": {"ICD10": "M21.4"},
                        "routed_at": "2026-03-13T10:00:00+00:00",
                        "executed_skills": ["skill_b"],
                        "skill_execution_history": {"skill_b": 200.0},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    resolved = fs.determine_target_directory(
        {"Datum": "13-03-2026", "Produkt": "Einlagen", "Nachname": "Blumenau", "Vorname": "Klaus"}
    )
    assert Path(resolved).resolve() == target.resolve()
    assert not orphan.exists()
    # Must NOT have created .approved_<ts>
    approved_files = [p.name for p in target.iterdir() if "approved" in p.name]
    assert approved_files == [".approved"]

    merged = load_case_metadata(target, allowed_roots=[cases_dir])
    assert merged is not None
    # Newer target wins for PatientID, orphan KassenIK preserved (not overwritten by "----")
    assert merged["fields"]["PatientID"] == "P-NEW"
    assert merged["fields"]["KassenIK"] == "104212059"
    assert merged["fields"]["ICD10"] == "M21.4"
    # Both original and deduplicated doc entries must be present
    assert "doc.pdf" in merged["documents"]
    assert merged["documents"]["doc.pdf"]["executed_skills"] == ["skill_b"]
    other_keys = [k for k in merged["documents"] if k != "doc.pdf"]
    assert len(other_keys) == 1
    assert merged["documents"][other_keys[0]]["executed_skills"] == ["skill_a"]


def test_merge_case_metadata_noop_when_source_missing(tmp_path: Path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    assert merge_case_metadata_files(src, dst, allowed_roots=[tmp_path]) is True
    assert not (dst / CASE_META_FILENAME).exists()


def test_cleanup_empty_folder_removes_auxiliary_case_files(tmp_path: Path):
    cases_dir = tmp_path / "Cases"
    empty_case = cases_dir / "CaseEmpty"
    empty_case.mkdir(parents=True)
    (empty_case / CASE_META_FILENAME).write_text("{}", encoding="utf-8")
    (empty_case / ".approved").write_text("ok", encoding="utf-8")
    (empty_case / ".case.json.deadbeef.tmp").write_text("tmp", encoding="utf-8")
    cleanup_empty_folder(str(empty_case), stop_at=str(cases_dir))
    assert not empty_case.exists()


# ── Legacy Coexistence, Idempotency & Skill Rename Cascade ──


def test_mixed_case_json_and_legacy_meta_coexistence_and_idempotency(tmp_path: Path):
    case_dir = tmp_path / "CaseMixed"
    case_dir.mkdir()
    doc1 = case_dir / "Arztbrief__1.pdf"
    doc2 = case_dir / "Rezept__2.pdf"
    doc1.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    doc2.write_bytes(MINIMAL_1PAGE_PDF_BYTES)

    # Legacy doc1 has nested extracted block + executed skill_A
    (Path(str(doc1) + ".meta")).write_text(
        json.dumps(
            {
                "status": "processed",
                "extracted": {"Document": "Arztbrief", "PatientID": "P-LEG", "ICD10": "E11"},
                "executed_skills": ["skill_A"],
                "skill_execution_history": {"skill_A": 123.0},
            }
        ),
        encoding="utf-8",
    )
    # New doc2 created .case.json
    assert upsert_case_document(case_dir, doc2.name, "Rezept", {"Diagnose": "Diabetes"}, allowed_roots=[tmp_path])

    # Reader merges per-file fallback seamlessly
    matched = filter_matching_files(str(case_dir))
    by_name = {m["filename"]: m for m in matched}
    assert by_name[doc1.name]["fields"]["ICD10"] == "E11"
    assert by_name[doc1.name]["executed_skills"] == ["skill_A"]
    assert by_name[doc2.name]["fields"]["Diagnose"] == "Diabetes"

    # Marking skill_B on doc1 seeds skill_A into .case.json without creating new .meta
    assert mark_file_skill_executed(str(doc1), "skill_B") is True
    assert mark_file_skill_executed(str(doc1), "skill_B") is True
    meta = load_case_metadata(case_dir, allowed_roots=[tmp_path])
    assert meta is not None
    assert meta["documents"][doc1.name]["executed_skills"] == ["skill_A", "skill_B"]
    assert not Path(str(doc2) + ".meta").exists()


def test_skill_rename_cascades_into_case_json_and_deduplicates(tmp_path: Path):
    skills_dir = tmp_path / "skills"
    cases_dir = tmp_path / "Cases"
    skills_dir.mkdir()
    case_dir = cases_dir / "Case1"
    case_dir.mkdir(parents=True)

    upsert_case_document(
        case_dir,
        "a.pdf",
        "Arztbrief",
        {"PatientID": "P1"},
        executed_skills=["Old Export", "New Export"],
        skill_execution_history={"Old Export": 500.0, "New Export": 200.0},
        allowed_roots=[cases_dir],
    )
    assert cascade_skill_rename_in_case_metadata(case_dir, "Old Export", "New Export", allowed_roots=[cases_dir])
    meta = load_case_metadata(case_dir, allowed_roots=[cases_dir])
    assert meta is not None
    assert meta["documents"]["a.pdf"]["executed_skills"] == ["New Export"]
    assert meta["documents"]["a.pdf"]["skill_execution_history"]["New Export"] == 500.0

    # Also test via SkillManager.rename_skill
    orig_cfg = DashboardState.config
    cfg = AppConfig(base_dir=str(tmp_path))
    cfg.target_base_dir = str(cases_dir)
    DashboardState.config = cfg
    try:
        mgr = SkillManager(skills_dir=str(skills_dir))
        mgr.save_skill({"name": "New Export", "type": "export", "tasks": []})
        mgr.rename_skill("New Export", "Final Export")
        meta2 = load_case_metadata(case_dir, allowed_roots=[cases_dir])
        assert meta2 is not None
        assert meta2["documents"]["a.pdf"]["executed_skills"] == ["Final Export"]
    finally:
        DashboardState.config = orig_cfg


# ── Loop Runner Isolation & ExportEngine Case-Centric Context ──


def test_loop_runner_does_not_leak_doc1_fields_into_doc2_including_retry(tmp_path: Path):
    case_dir = tmp_path / "CaseLoop"
    case_dir.mkdir()
    doc1 = case_dir / "Arztbrief__1.pdf"
    doc2 = case_dir / "Rezept__2.pdf"
    doc1.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    doc2.write_bytes(MINIMAL_1PAGE_PDF_BYTES)

    # Shared case-level field in `.case.json["fields"]`, distinct per-doc fields in `documents[...]["fields"]`
    (case_dir / CASE_META_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "updated_at": "2026-03-15T10:00:00+00:00",
                "fields": {"PatientID": "P10"},
                "documents": {
                    doc1.name: {
                        "document_type": "Arztbrief",
                        "fields": {"OnlyDoc1": "SECRET_1"},
                        "routed_at": "2026-03-15T10:00:00+00:00",
                        "executed_skills": [],
                        "skill_execution_history": {},
                    },
                    doc2.name: {
                        "document_type": "Rezept",
                        "fields": {"OnlyDoc2": "VAL_2"},
                        "routed_at": "2026-03-15T10:00:00+00:00",
                        "executed_skills": [],
                        "skill_execution_history": {},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    seen_contexts: list[dict] = []
    calls = {"n": 0}

    def sub_exec(actions, ctx, depth):
        calls["n"] += 1
        seen_contexts.append(dict(ctx))
        ctx["runtime_var"] = f"run_{calls['n']}"
        if calls["n"] == 1:
            return False  # Trigger RETRY for doc1
        return True

    outer_ctx = {"folder_path": str(case_dir)}
    with patch("core.skills.loop_runner.time.sleep", return_value=None):
        ok = execute_for_each_document(
            step={"id": "loop", "action_type": "FOR_EACH_DOCUMENT", "document_types": ["*"], "on_item_error": "RETRY", "actions": [{"id": "a"}]},
            skill_id="loop_skill",
            context=outer_ctx,
            sub_executor_fn=sub_exec,
        )

    assert ok is True
    assert len(seen_contexts) == 3  # doc1 fail, doc1 retry ok, doc2 ok
    assert seen_contexts[0]["PatientID"] == "P10"
    assert seen_contexts[0]["OnlyDoc1"] == "SECRET_1"
    assert "OnlyDoc2" not in seen_contexts[0]
    assert seen_contexts[1]["OnlyDoc1"] == "SECRET_1"
    assert "OnlyDoc2" not in seen_contexts[1]
    assert seen_contexts[2]["PatientID"] == "P10"
    assert seen_contexts[2]["OnlyDoc2"] == "VAL_2"
    assert "OnlyDoc1" not in seen_contexts[2]
    # Runtime mutation propagated, doc-specific category did NOT leak
    assert outer_ctx["runtime_var"] == "run_3"
    assert "category" not in outer_ctx


def test_export_engine_case_centric_exposes_all_merged_case_fields(tmp_path: Path):
    cases_dir = tmp_path / "Cases"
    case_dir = cases_dir / "2026-03-15__Mustermann"
    case_dir.mkdir(parents=True)
    (case_dir / ".approved").write_text("ok", encoding="utf-8")
    d1 = case_dir / "Arztbrief__1.pdf"
    d2 = case_dir / "Labor__2.pdf"
    d1.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    d2.write_bytes(MINIMAL_1PAGE_PDF_BYTES)

    upsert_case_document(case_dir, d1.name, "Arztbrief", {"PatientID": "P-55"}, allowed_roots=[cases_dir])
    upsert_case_document(case_dir, d2.name, "Labor", {"Versichertennummer": "V-999", "ICD10": "E11"}, allowed_roots=[cases_dir])

    captured: dict = {}

    class InspectEngine(ExportEngine):
        def execute_steps(self, context, reporter=None, depth=0):
            captured.update(context)
            return True

    skill_def = {
        "id": "case_skill",
        "name": "Case Skill",
        "type": "export",
        "tasks": [
            {
                "id": "t1",
                "actions": [{"id": "l1", "action_type": "FOR_EACH_DOCUMENT", "document_types": ["*"], "actions": []}],
            }
        ],
    }
    engine = InspectEngine(skill_def)
    assert engine.execute_skill_for_folder(str(case_dir), context={"patientid": "OVERRIDE"}) is True
    assert captured["PatientID"] == "OVERRIDE"
    assert captured["Versichertennummer"] == "V-999"
    assert captured["ICD10"] == "E11"


# ── GDTEngine Folder & Batch Modes + Queue API ──


def test_gdt_engine_folder_and_batch_mode_reads_case_json(tmp_path: Path):
    cases_dir = tmp_path / "Cases"
    gdt_out = tmp_path / "PVS_Out"
    case_dir = cases_dir / "2026-03-15__Mustermann"
    case_dir.mkdir(parents=True)
    (case_dir / ".approved").write_text("ok", encoding="utf-8")
    pdf = case_dir / "Arztbrief__Mustermann.pdf"
    pdf.write_bytes(MINIMAL_1PAGE_PDF_BYTES)

    upsert_case_document(
        case_dir,
        pdf.name,
        "Arztbrief",
        {
            "PatientID": "P-888",
            "Nachname": "Mustermann",
            "Vorname": "Max",
            "Geburtsdatum": "15.03.1980",
            "Versichertennummer": "A123456789",
            "Befundzeit": "14:30",
            "Befund": "Unauffälliger Befund.",
        },
        allowed_roots=[cases_dir],
    )

    orig_cfg = DashboardState.config
    cfg = AppConfig(base_dir=str(tmp_path))
    cfg.target_base_dir = str(cases_dir)
    cfg.folder_structure = ["{Datum}", "{Nachname}"]
    cfg.folder_delimiter = "__"
    DashboardState.config = cfg
    try:
        gdt_engine = GDTEngine(
            {
                "id": "gdt_batch",
                "name": "GDT Batch",
                "type": "gdt",
                "target_dir": str(gdt_out),
                "document_types": {"Arztbrief": {"target_category": "Befund"}},
            }
        )
        pending = gdt_engine.find_pending_cases(str(cases_dir))
        assert len(pending) == 1
        assert pending[0]["case_fields"]["PatientID"] == "P-888"

        res = gdt_engine.execute(
            SkillTask(id="t_gdt", skill_id="gdt_batch", skill_name="GDT Batch", skill_type="gdt", context={})
        )
        assert res.success is True
        gdt_files = res.data["gdt_files"]
        assert len(gdt_files) == 1
        raw_gdt = Path(gdt_files[0]).read_bytes().decode("cp437")
        assert "3000P-888" in raw_gdt
        assert "3105A123456789" in raw_gdt
        assert "6201143000" in raw_gdt
        # Marked executed in .case.json, no .pdf.meta created
        meta = load_case_metadata(case_dir, allowed_roots=[cases_dir])
        assert meta is not None
        assert meta["documents"][pdf.name]["executed_skills"] == ["gdt_batch"]
        assert not Path(str(pdf) + ".meta").exists()
        assert gdt_engine.find_pending_cases(str(cases_dir)) == []
    finally:
        DashboardState.config = orig_cfg


# ── API Route Integration Tests ──


def test_api_case_metadata_lifecycle_endpoints(client, tmp_path: Path):
    orig_target = DashboardState.config.target_base_dir
    orig_watch = DashboardState.config.watch_dir
    orig_struct = DashboardState.config.folder_structure
    orig_delim = DashboardState.config.folder_delimiter
    orig_types = DashboardState.config.document_types
    orig_keep = DashboardState.config.keep_inbox_files

    inbox = tmp_path / "Inbox"
    cases = tmp_path / "Cases"
    inbox.mkdir()
    cases.mkdir()
    DashboardState.config.watch_dir = str(inbox)
    DashboardState.config.target_base_dir = str(cases)
    DashboardState.config.folder_structure = ["{Datum}", "{Nachname}"]
    DashboardState.config.folder_delimiter = "__"
    DashboardState.config.keep_inbox_files = False
    DashboardState.config.document_types = {
        "Arztbrief": {"routing": {"filename_template": "Arztbrief__{Nachname}__{Datum}"}}
    }

    try:
        # 1. auto_assign with delimiter filename ALSO preserves rich inbox .meta fields
        src_pdf = inbox / "Arztbrief__2026-03-15__Mustermann.pdf"
        src_pdf.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
        Path(str(src_pdf) + ".meta").write_text(
            json.dumps({"status": "review", "extracted": {"PatientID": "P-API", "ICD10": "M54.5"}}),
            encoding="utf-8",
        )
        res = client.post(f"/api/inbox/{src_pdf.name}/auto_assign")
        assert res.status_code == 200
        case_folder = cases / "2026-03-15__Mustermann"
        routed_pdf = case_folder / "Arztbrief__Mustermann__2026-03-15.pdf"
        assert routed_pdf.is_file()

        # 2. GET /api/file/meta/cases/... returns Inspector-compatible extracted object
        meta_res = client.get(f"/api/file/meta/cases/{case_folder.name}/{routed_pdf.name}")
        assert meta_res.status_code == 200
        payload = meta_res.get_json()
        assert payload["extracted"]["PatientID"] == "P-API"
        assert payload["extracted"]["ICD10"] == "M54.5"
        assert payload["extracted"]["Document"] == "Arztbrief"

        # 3. In-place edit (same folder/filename) updates .case.json WITHOUT renaming PDF
        edit_res = client.post(
            f"/api/cases/{case_folder.name}/{routed_pdf.name}/edit",
            json={
                "document": "Arztbrief",
                "Datum": "2026-03-15",
                "Nachname": "Mustermann",
                "Diagnose": "Updated Diagnosis",
                "move": False,
            },
        )
        assert edit_res.status_code == 200
        assert edit_res.get_json()["file"] == routed_pdf.name
        assert routed_pdf.is_file()
        meta_after = load_case_metadata(case_folder, allowed_roots=[cases])
        assert meta_after is not None
        assert meta_after["documents"][routed_pdf.name]["fields"]["Diagnose"] == "Updated Diagnosis"

        # 4. PUT /api/cases/<folder> with unchanged folder name persists updated fields
        put_res = client.put(
            f"/api/cases/{case_folder.name}",
            json={"Datum": "2026-03-15", "Nachname": "Mustermann", "KassenIK": "999999999"},
        )
        assert put_res.status_code == 200
        meta_put = load_case_metadata(case_folder, allowed_roots=[cases])
        assert meta_put is not None
        assert meta_put["fields"]["KassenIK"] == "999999999"
        assert "folder_name" not in meta_put["fields"]

        # 5. DELETE file removes entry from .case.json and cleans empty folder
        del_res = client.delete(f"/api/cases/{case_folder.name}/{routed_pdf.name}")
        assert del_res.status_code == 200
        assert not case_folder.exists()

        # 6. Manual assign preserves rich inbox .meta fields into .case.json
        assign_src = inbox / "raw_scan.pdf"
        assign_src.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
        Path(str(assign_src) + ".meta").write_text(
            json.dumps({"status": "review", "extracted": {"PatientID": "P-ASS", "Befundzeit": "11:45"}}),
            encoding="utf-8",
        )
        assign_res = client.post(
            f"/api/inbox/{assign_src.name}/assign",
            json={"document": "Arztbrief", "Datum": "2026-04-01", "Nachname": "Assigner"},
        )
        assert assign_res.status_code == 200
        assign_folder = cases / assign_res.get_json()["folder"]
        assign_meta = load_case_metadata(assign_folder, allowed_roots=[cases])
        assert assign_meta is not None
        assert assign_meta["fields"]["PatientID"] == "P-ASS"
        assert assign_meta["fields"]["Befundzeit"] == "11:45"

        # 7. Split inspector in cases context: multi-doc split must NOT copy executed_skills to new children
        import fitz

        multi_pdf = assign_folder / "Multi__Assigner.pdf"
        with fitz.open() as doc:
            doc.new_page()
            doc.new_page()
            doc.save(str(multi_pdf))
        upsert_case_document(
            assign_folder,
            multi_pdf.name,
            "Arztbrief",
            {"PatientID": "P-ASS", "Versichertennummer": "V-SPLIT"},
            executed_skills=["already_exported"],
            skill_execution_history={"already_exported": 111.0},
            allowed_roots=[cases],
        )
        split_res = client.post(
            "/api/split_inspector/submit",
            json={
                "context": "cases",
                "folder": assign_folder.name,
                "filename": multi_pdf.name,
                "documents": [
                    {"document": "Arztbrief", "pages": "1", "Datum": "2026-04-01", "Nachname": "SplitA"},
                    {"document": "Rezept", "pages": "2", "Datum": "2026-04-01", "Nachname": "SplitB"},
                ],
            },
        )
        assert split_res.status_code == 200
        split_results = split_res.get_json()["results"]
        assert len(split_results) == 2
        for entry in split_results:
            out_dir = cases / entry["folder"]
            out_meta = load_case_metadata(out_dir, allowed_roots=[cases])
            assert out_meta is not None
            assert out_meta["documents"][entry["file"]]["executed_skills"] == []
            assert out_meta["documents"][entry["file"]]["fields"]["Versichertennummer"] == "V-SPLIT"
        # Old multi_pdf entry removed from source .case.json
        src_after_split = load_case_metadata(assign_folder, allowed_roots=[cases])
        assert src_after_split is not None
        assert multi_pdf.name not in src_after_split["documents"]
    finally:
        DashboardState.config.target_base_dir = orig_target
        DashboardState.config.watch_dir = orig_watch
        DashboardState.config.folder_structure = orig_struct
        DashboardState.config.folder_delimiter = orig_delim
        DashboardState.config.document_types = orig_types
        DashboardState.config.keep_inbox_files = orig_keep
