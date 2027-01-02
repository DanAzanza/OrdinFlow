"""Negative, failure-preservation, and boundary tests for `.case.json` contracts."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import fitz

from core.case_metadata import (
    load_case_metadata,
    move_case_document,
    remove_case_document,
    upsert_case_document,
)
from core.config import AppConfig
from core.skills.engines.gdt_engine import GDTEngine
from core.skills.models import SkillTask
from routes.state import DashboardState

MINIMAL_1PAGE_PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/MediaBox[0 0 612 792]/Parent 2 0 R/Resources<<>>>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n"
    b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n190\n%%EOF\n"
)


def test_remove_case_document_returns_none_when_write_fails(tmp_path: Path):
    case_dir = tmp_path / "case_rm"
    case_dir.mkdir()
    assert upsert_case_document(case_dir, "a.pdf", "Arztbrief", {"PatientID": "P-1"}, allowed_roots=[tmp_path])

    with patch("core.case_metadata._atomic_write_json", return_value=False):
        assert remove_case_document(case_dir, "a.pdf", allowed_roots=[tmp_path]) is None

    loaded = load_case_metadata(case_dir, allowed_roots=[tmp_path])
    assert loaded is not None
    assert "a.pdf" in loaded["documents"]


def test_move_case_document_preserves_source_when_dst_write_fails(tmp_path: Path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    assert upsert_case_document(
        src,
        "a.pdf",
        "Arztbrief",
        {"PatientID": "P-KEEP", "ICD10": "M54.5"},
        executed_skills=["skill_1"],
        skill_execution_history={"skill_1": 100.0},
        allowed_roots=[tmp_path],
    )

    with patch("core.case_metadata.upsert_case_document", return_value=False):
        ok = move_case_document(src, "a.pdf", dst, "b.pdf", allowed_roots=[tmp_path])

    assert ok is False
    src_meta = load_case_metadata(src, allowed_roots=[tmp_path])
    assert src_meta is not None
    assert "a.pdf" in src_meta["documents"]
    assert src_meta["documents"]["a.pdf"]["executed_skills"] == ["skill_1"]
    assert load_case_metadata(dst, allowed_roots=[tmp_path]) is None


def test_move_case_document_carries_case_level_fields_and_skills(tmp_path: Path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    assert upsert_case_document(
        src,
        "a.pdf",
        "Arztbrief",
        {"PatientID": "P-1"},
        executed_skills=["skill_1"],
        allowed_roots=[tmp_path],
    )
    from core.case_metadata import update_case_fields

    assert update_case_fields(src, {"KassenIK": "109999999"}, allowed_roots=[tmp_path])

    assert move_case_document(
        src, "a.pdf", dst, "renamed.pdf", updated_fields={"Diagnose": "Neu"}, allowed_roots=[tmp_path]
    )
    src_meta = load_case_metadata(src, allowed_roots=[tmp_path])
    assert src_meta is not None
    assert "a.pdf" not in src_meta["documents"]

    dst_meta = load_case_metadata(dst, allowed_roots=[tmp_path])
    assert dst_meta is not None
    assert dst_meta["documents"]["renamed.pdf"]["fields"]["KassenIK"] == "109999999"
    assert dst_meta["documents"]["renamed.pdf"]["fields"]["Diagnose"] == "Neu"
    assert dst_meta["documents"]["renamed.pdf"]["executed_skills"] == ["skill_1"]


def test_gdt_engine_folder_mode_and_path_traversal_rejection(tmp_path: Path):
    cases_dir = tmp_path / "Cases"
    outside_dir = tmp_path / "Outside"
    gdt_out = tmp_path / "PVS_Out"
    case_dir = cases_dir / "2026-03-15__Weber"
    case_dir.mkdir(parents=True)
    outside_dir.mkdir()
    (case_dir / ".approved").write_text("ok", encoding="utf-8")
    pdf = case_dir / "Arztbrief__Weber.pdf"
    pdf.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    assert upsert_case_document(
        case_dir, pdf.name, "Arztbrief", {"PatientID": "P-FLD", "Nachname": "Weber"}, allowed_roots=[cases_dir]
    )

    orig_cfg = DashboardState.config
    cfg = AppConfig(base_dir=str(tmp_path))
    cfg.target_base_dir = str(cases_dir)
    DashboardState.config = cfg
    try:
        engine = GDTEngine({"id": "gdt_fld", "name": "GDT Folder", "type": "gdt", "target_dir": str(gdt_out)})

        # Traversal via folder_name must fail closed
        bad_name = engine.execute(
            SkillTask(
                id="t_bad_name",
                skill_id="gdt_fld",
                skill_name="GDT Folder",
                skill_type="gdt",
                context={"folder_name": "../Outside"},
            )
        )
        assert bad_name.success is False

        # Traversal via folder_path must fail closed
        bad_path = engine.execute(
            SkillTask(
                id="t_bad_path",
                skill_id="gdt_fld",
                skill_name="GDT Folder",
                skill_type="gdt",
                context={"folder_path": str(case_dir / ".." / "Outside")},
            )
        )
        assert bad_path.success is False

        # Valid folder_name succeeds and marks executed in .case.json
        good = engine.execute(
            SkillTask(
                id="t_good",
                skill_id="gdt_fld",
                skill_name="GDT Folder",
                skill_type="gdt",
                context={"folder_name": case_dir.name},
            )
        )
        assert good.success is True
        assert len(good.data["gdt_files"]) == 1
        meta = load_case_metadata(case_dir, allowed_roots=[cases_dir])
        assert meta is not None
        assert meta["documents"][pdf.name]["executed_skills"] == ["gdt_fld"]
    finally:
        DashboardState.config = orig_cfg


def test_api_edit_file_move_and_split_inspector_single_and_failure(client, tmp_path: Path):
    orig_target = DashboardState.config.target_base_dir
    orig_struct = DashboardState.config.folder_structure
    orig_delim = DashboardState.config.folder_delimiter
    orig_types = DashboardState.config.document_types

    cases = tmp_path / "Cases"
    cases.mkdir()
    DashboardState.config.target_base_dir = str(cases)
    DashboardState.config.folder_structure = ["{Datum}", "{Nachname}"]
    DashboardState.config.folder_delimiter = "__"
    DashboardState.config.document_types = {
        "Arztbrief": {"routing": {"filename_template": "Arztbrief__{Nachname}__{Datum}"}}
    }

    try:
        # 1. Cross-folder move via api_cases_edit_file preserves fields & executed_skills
        src = cases / "2026-01-01__Alt"
        src.mkdir()
        pdf = src / "Arztbrief__Alt__2026-01-01.pdf"
        pdf.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
        upsert_case_document(
            src,
            pdf.name,
            "Arztbrief",
            {"PatientID": "P-MV", "ICD10": "M54.5"},
            executed_skills=["s_done"],
            allowed_roots=[cases],
        )
        res = client.post(
            f"/api/cases/{src.name}/{pdf.name}/edit",
            json={"document": "Arztbrief", "Datum": "2026-02-02", "Nachname": "Neu", "move": True},
        )
        assert res.status_code == 200
        dst = cases / res.get_json()["folder"]
        dst_file = res.get_json()["file"]
        dst_meta = load_case_metadata(dst, allowed_roots=[cases])
        assert dst_meta is not None
        assert dst_meta["documents"][dst_file]["fields"]["PatientID"] == "P-MV"
        assert dst_meta["documents"][dst_file]["executed_skills"] == ["s_done"]
        assert not src.exists()

        # 2. Single-doc split_inspector in cases context carries executed_skills
        single_pdf = dst / "Single.pdf"
        with fitz.open() as d:
            d.new_page()
            d.save(str(single_pdf))
        upsert_case_document(
            dst,
            single_pdf.name,
            "Arztbrief",
            {"PatientID": "P-MV"},
            executed_skills=["s_keep"],
            skill_execution_history={"s_keep": 222.0},
            allowed_roots=[cases],
        )
        sp_res = client.post(
            "/api/split_inspector/submit",
            json={
                "context": "cases",
                "folder": dst.name,
                "filename": single_pdf.name,
                "documents": [{"document": "Arztbrief", "pages": "all", "Datum": "2026-03-03", "Nachname": "Kept"}],
            },
        )
        assert sp_res.status_code == 200
        kept_entry = sp_res.get_json()["results"][0]
        kept_meta = load_case_metadata(cases / kept_entry["folder"], allowed_roots=[cases])
        assert kept_meta is not None
        assert kept_meta["documents"][kept_entry["file"]]["executed_skills"] == ["s_keep"]

        # 3. Failed upsert_case_document during split_inspector preserves source .case.json entry
        fail_folder = cases / "2026-04-04__FailKeep"
        fail_folder.mkdir()
        fail_pdf = fail_folder / "KeepMe.pdf"
        with fitz.open() as d:
            d.new_page()
            d.save(str(fail_pdf))
        upsert_case_document(
            fail_folder,
            fail_pdf.name,
            "Arztbrief",
            {"PatientID": "P-FAIL"},
            executed_skills=["s_preserve"],
            allowed_roots=[cases],
        )
        with patch("routes.api.split_api.upsert_case_document", return_value=False):
            fail_res = client.post(
                "/api/split_inspector/submit",
                json={
                    "context": "cases",
                    "folder": fail_folder.name,
                    "filename": fail_pdf.name,
                    "documents": [{"document": "Arztbrief", "pages": "all", "Datum": "2026-05-05", "Nachname": "Other"}],
                },
            )
        assert fail_res.status_code == 200
        preserved_meta = load_case_metadata(fail_folder, allowed_roots=[cases])
        assert preserved_meta is not None
        assert fail_pdf.name in preserved_meta["documents"]
    finally:
        DashboardState.config.target_base_dir = orig_target
        DashboardState.config.folder_structure = orig_struct
        DashboardState.config.folder_delimiter = orig_delim
        DashboardState.config.document_types = orig_types


def test_move_case_document_isolates_cross_patient_fields_in_multi_doc_folder(tmp_path: Path):
    src = tmp_path / "PatientA"
    dst = tmp_path / "PatientB"
    src.mkdir()
    dst.mkdir()

    assert upsert_case_document(
        src,
        "patient_a_letter.pdf",
        "Arztbrief",
        {"PatientID": "P-A", "Versichertennummer": "A111111111", "KassenIK": "101111111"},
        allowed_roots=[tmp_path],
    )
    assert upsert_case_document(
        src,
        "patient_b_lab.pdf",
        "Laborbefund",
        {"PatientID": "P-B", "Befund": "CRP normal"},
        allowed_roots=[tmp_path],
    )

    assert move_case_document(
        src,
        "patient_b_lab.pdf",
        dst,
        "patient_b_lab.pdf",
        updated_fields={"Nachname": "Beta"},
        allowed_roots=[tmp_path],
    )

    dst_meta = load_case_metadata(dst, allowed_roots=[tmp_path])
    assert dst_meta is not None
    doc_b = dst_meta["documents"]["patient_b_lab.pdf"]
    assert doc_b["fields"]["PatientID"] == "P-B"
    assert doc_b["fields"]["Befund"] == "CRP normal"
    assert doc_b["fields"]["Nachname"] == "Beta"
    assert "Versichertennummer" not in doc_b["fields"]
    assert "KassenIK" not in doc_b["fields"]
    assert "Versichertennummer" not in dst_meta["fields"]
    assert "KassenIK" not in dst_meta["fields"]

    # Source retains only Patient A and recomputes its case.fields without Patient B's data
    src_meta = load_case_metadata(src, allowed_roots=[tmp_path])
    assert src_meta is not None
    assert list(src_meta["documents"].keys()) == ["patient_a_letter.pdf"]
    assert src_meta["fields"]["PatientID"] == "P-A"
    assert "Befund" not in src_meta["fields"]


def test_split_api_isolates_cross_patient_fields_in_multi_doc_folder(client, tmp_path: Path):
    orig_target = DashboardState.config.target_base_dir
    orig_struct = DashboardState.config.folder_structure
    orig_delim = DashboardState.config.folder_delimiter
    orig_types = DashboardState.config.document_types

    cases = tmp_path / "Cases"
    cases.mkdir()
    DashboardState.config.target_base_dir = str(cases)
    DashboardState.config.folder_structure = ["{Datum}", "{Nachname}"]
    DashboardState.config.folder_delimiter = "__"
    DashboardState.config.document_types = {
        "Arztbrief": {"routing": {"filename_template": "Arztbrief__{Nachname}__{Datum}"}},
        "Laborbefund": {"routing": {"filename_template": "Laborbefund__{Nachname}__{Datum}"}},
    }

    try:
        src = cases / "2026-01-10__Alpha"
        src.mkdir()
        pdf_a = src / "Arztbrief__Alpha.pdf"
        pdf_b = src / "Laborbefund__Beta.pdf"
        for p in (pdf_a, pdf_b):
            with fitz.open() as d:
                d.new_page()
                d.save(str(p))

        assert upsert_case_document(
            src,
            pdf_a.name,
            "Arztbrief",
            {"PatientID": "P-ALPHA", "Versichertennummer": "A999999999", "KassenIK": "109999999"},
            allowed_roots=[cases],
        )
        assert upsert_case_document(
            src,
            pdf_b.name,
            "Laborbefund",
            {"PatientID": "P-BETA", "Befund": "TSH ok"},
            allowed_roots=[cases],
        )

        # Multi-document source: moving pdf_b must NOT carry Patient A's case.fields
        res_multi = client.post(
            "/api/split_inspector/submit",
            json={
                "context": "cases",
                "folder": src.name,
                "filename": pdf_b.name,
                "documents": [{"document": "Laborbefund", "pages": "all", "Datum": "2026-02-20", "Nachname": "Beta"}],
            },
        )
        assert res_multi.status_code == 200
        out_multi = res_multi.get_json()["results"][0]
        beta_meta = load_case_metadata(cases / out_multi["folder"], allowed_roots=[cases])
        assert beta_meta is not None
        beta_fields = beta_meta["documents"][out_multi["file"]]["fields"]
        assert beta_fields["PatientID"] == "P-BETA"
        assert beta_fields["Befund"] == "TSH ok"
        assert "Versichertennummer" not in beta_fields
        assert "KassenIK" not in beta_fields

        # Single-document source: moving pdf_a (now sole doc) DOES inherit case-level fields
        from core.case_metadata import update_case_fields

        assert update_case_fields(src, {"CaseOnlyTag": "KEEP-ME"}, allowed_roots=[cases])
        res_single = client.post(
            "/api/split_inspector/submit",
            json={
                "context": "cases",
                "folder": src.name,
                "filename": pdf_a.name,
                "documents": [{"document": "Arztbrief", "pages": "all", "Datum": "2026-03-01", "Nachname": "AlphaNew"}],
            },
        )
        assert res_single.status_code == 200
        out_single = res_single.get_json()["results"][0]
        alpha_meta = load_case_metadata(cases / out_single["folder"], allowed_roots=[cases])
        assert alpha_meta is not None
        assert alpha_meta["documents"][out_single["file"]]["fields"]["CaseOnlyTag"] == "KEEP-ME"
    finally:
        DashboardState.config.target_base_dir = orig_target
        DashboardState.config.folder_structure = orig_struct
        DashboardState.config.folder_delimiter = orig_delim
        DashboardState.config.document_types = orig_types


def test_remove_case_document_recomputes_fields_chronologically(tmp_path: Path):
    case_dir = tmp_path / "case_recompute"
    case_dir.mkdir()
    case_json = case_dir / ".case.json"
    case_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "updated_at": "2026-03-01T12:00:00+00:00",
                "fields": {"PatientID": "P-WRONG", "Diagnose": "Fehldiagnose", "WrongOnly": "DROP"},
                "documents": {
                    "old.pdf": {
                        "document_type": "Arztbrief",
                        "fields": {"PatientID": "P-OLD", "Nachname": "Muster"},
                        "routed_at": "2026-01-01T10:00:00+00:00",
                        "executed_skills": [],
                        "skill_execution_history": {},
                    },
                    "new.pdf": {
                        "document_type": "Laborbefund",
                        "fields": {"PatientID": "P-NEW", "Befund": "Normal"},
                        "routed_at": "2026-02-01T10:00:00+00:00",
                        "executed_skills": [],
                        "skill_execution_history": {},
                    },
                    "wrong.pdf": {
                        "document_type": "Arztbrief",
                        "fields": {"PatientID": "P-WRONG", "WrongOnly": "DROP"},
                        "routed_at": "2026-03-01T10:00:00+00:00",
                        "executed_skills": [],
                        "skill_execution_history": {},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    assert remove_case_document(case_dir, "wrong.pdf", allowed_roots=[tmp_path]) is not None
    after = load_case_metadata(case_dir, allowed_roots=[tmp_path])
    assert after is not None
    assert after["fields"] == {"PatientID": "P-NEW", "Nachname": "Muster", "Befund": "Normal"}

    # Removing remaining documents leaves empty fields dict
    assert remove_case_document(case_dir, "new.pdf", allowed_roots=[tmp_path]) is not None
    assert remove_case_document(case_dir, "old.pdf", allowed_roots=[tmp_path]) is not None
    empty_meta = load_case_metadata(case_dir, allowed_roots=[tmp_path])
    assert empty_meta is not None
    assert empty_meta["fields"] == {}


def test_script_runner_exports_case_meta_path_and_list_json(tmp_path: Path):
    from core.skills.script_runner import execute_script_step

    case_dir = tmp_path / "case_script"
    case_dir.mkdir()
    doc_path = case_dir / "doc.pdf"
    doc_path.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    assert upsert_case_document(case_dir, doc_path.name, "Arztbrief", {"PatientID": "P-1"}, allowed_roots=[tmp_path])
    meta_path = (case_dir / ".case.json").resolve()

    captured_envs: list[dict[str, str]] = []

    class _FakeProc:
        returncode = 0

        def communicate(self, timeout=None):
            return ("ok", "")

    def _fake_popen(args, **kwargs):
        captured_envs.append(dict(kwargs["env"]))
        return _FakeProc()

    step = {"id": "sc_1", "command": f'"{sys.executable}" -c "pass"', "shell": "cli"}

    # 1. Valid folder_path + list fields (including NUL byte & >8192 cap)
    huge_list = ["item_" + str(i) for i in range(1500)]
    with patch("core.skills.script_runner.subprocess.Popen", side_effect=_fake_popen):
        ok = execute_script_step(
            step,
            {
                "folder_path": str(case_dir),
                "matching_files": [str(doc_path)],
                "tags": ["alpha\x00", "beta"],
                "huge": huge_list,
            },
            lambda s, _: s,
        )
    assert ok is True
    env1 = captured_envs[-1]
    assert env1["ORDINFLOW_CASE_META_PATH"] == str(meta_path)
    assert json.loads(env1["ORDINFLOW_MATCHING_FILES"]) == [str(doc_path)]
    assert "\x00" not in env1["ORDINFLOW_TAGS"]
    assert json.loads(env1["ORDINFLOW_TAGS"]) == ["alpha", "beta"]
    assert len(env1["ORDINFLOW_HUGE"]) == 8192

    # 2. Resolved via document_fullpath when folder_path is absent
    with patch("core.skills.script_runner.subprocess.Popen", side_effect=_fake_popen):
        assert execute_script_step(step, {"document_fullpath": str(doc_path)}, lambda s, _: s) is True
    assert captured_envs[-1]["ORDINFLOW_CASE_META_PATH"] == str(meta_path)

    # 3. Rejected when outside allowed_roots
    outside_dir = Path("C:/Windows/System32") if sys.platform == "win32" else Path("/etc")
    with (
        patch("core.skills.script_runner.is_within_allowed_roots", return_value=False),
        patch("core.skills.script_runner.subprocess.Popen", side_effect=_fake_popen),
    ):
        assert execute_script_step(step, {"folder_path": str(outside_dir)}, lambda s, _: s) is True
    assert "ORDINFLOW_CASE_META_PATH" not in captured_envs[-1]

    # 4. Rejected when `.case.json` is a symlink (if OS allows symlink creation)
    sym_dir = tmp_path / "sym_case"
    sym_dir.mkdir()
    sym_target = tmp_path / "real.json"
    sym_target.write_text("{}", encoding="utf-8")
    sym_meta = sym_dir / ".case.json"
    try:
        sym_meta.symlink_to(sym_target)
    except OSError:
        return
    with patch("core.skills.script_runner.subprocess.Popen", side_effect=_fake_popen):
        assert execute_script_step(step, {"folder_path": str(sym_dir)}, lambda s, _: s) is True
    assert "ORDINFLOW_CASE_META_PATH" not in captured_envs[-1]


def test_gdt_engine_overwrites_prefilled_document_fullpath_per_doc(tmp_path: Path):
    cases_dir = tmp_path / "Cases"
    gdt_out = tmp_path / "PVS_Out"
    case_dir = cases_dir / "2026-04-01__Multi"
    case_dir.mkdir(parents=True)
    (case_dir / ".approved").write_text("ok", encoding="utf-8")

    pdf1 = case_dir / "Arztbrief__Multi.pdf"
    pdf2 = case_dir / "Laborbefund__Multi.pdf"
    pdf1.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    pdf2.write_bytes(MINIMAL_1PAGE_PDF_BYTES)
    assert upsert_case_document(
        case_dir, pdf1.name, "Arztbrief", {"PatientID": "P-M1", "Nachname": "Multi"}, allowed_roots=[cases_dir]
    )
    assert upsert_case_document(
        case_dir, pdf2.name, "Laborbefund", {"PatientID": "P-M1", "Nachname": "Multi"}, allowed_roots=[cases_dir]
    )

    orig_cfg = DashboardState.config
    cfg = AppConfig(base_dir=str(tmp_path))
    cfg.target_base_dir = str(cases_dir)
    DashboardState.config = cfg
    try:
        engine = GDTEngine({"id": "gdt_multi", "name": "GDT Multi", "type": "gdt", "target_dir": str(gdt_out)})
        stale_pdf = str(case_dir / "STALE_WRONG.pdf")
        ok, gdt_files, err = engine.execute_skill_for_folder(
            str(case_dir),
            {"document_fullpath": stale_pdf, "PDFPath": stale_pdf},
        )
        assert ok is True and err is None
        assert len(gdt_files) == 2

        tag_6227s: set[str] = set()
        tag_6228s: set[str] = set()
        for gdt_file in gdt_files:
            content = Path(gdt_file).read_bytes().decode("cp437")
            for line in content.splitlines():
                if line[3:7] == "6227":
                    tag_6227s.add(line[7:])
                elif line[3:7] == "6228":
                    tag_6228s.add(line[7:])

        assert tag_6227s == {str(pdf1), str(pdf2)}
        assert tag_6228s == {pdf1.name, pdf2.name}
    finally:
        DashboardState.config = orig_cfg
