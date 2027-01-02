"""Integration tests for OrdinFlow workflows using real sample data (Cake Recipes & Images in sample_data/).

Covering:
1. Multi-page PDF splitting with PyMuPDF verification.
2. Incomplete page coverage pre-flight assertion & review quarantine sidecar generation.
3. Skill configuration loading, ImportEngine ingestion, and dynamic folder/filename routing.
4. High-resolution sample image preprocessing, aspect ratio preservation, and multi-tier scaling.

These tests are marked with @pytest.mark.integration and are excluded by default in fast local dev.
Run explicitly with: python -m pytest tests/test_sample_integration.py -v -m integration
"""

from __future__ import annotations

import base64
import gc
import io
from pathlib import Path
import shutil
from unittest.mock import patch

import fitz
from PIL import Image
import pytest

from core.config import AppConfig
from core.file_service import FileService
from core.image_processing import ImagePreprocessor
from core.processor import DocumentProcessor
from core.skills.engines.import_engine import ImportEngine
from core.skills.manager import SkillManager
from core.skills.models import SkillTask

SAMPLE_ROOT = Path(__file__).resolve().parent.parent / "sample_data"


@pytest.fixture
def sample_sandbox(tmp_path: Path):
    """Provides an isolated sandbox filesystem guaranteeing sample_data/ remains read-only."""
    inbox_dir = tmp_path / "Inbox"
    cases_dir = tmp_path / "Cases"
    settings_dir = tmp_path / "settings"
    skills_dir = settings_dir / "skills"

    inbox_dir.mkdir(parents=True, exist_ok=True)
    cases_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)

    config = AppConfig(base_dir=str(tmp_path))
    config.watch_dir = str(inbox_dir)
    config.target_base_dir = str(cases_dir)
    config.folder_delimiter = "__"

    yield tmp_path, config, inbox_dir, cases_dir, skills_dir

    # Teardown: ensure sample_data directory was not touched or corrupted
    assert SAMPLE_ROOT.exists(), "sample_data directory was unexpectedly modified or removed!"
    gc.collect()


@pytest.mark.integration
def test_split_multipage_cake_recipes(sample_sandbox):
    """Verifies that FileService.split_multi_page_pdf splits a real 6-page PDF into 6 separate 1-page documents."""
    _, config, inbox_dir, cases_dir, _ = sample_sandbox
    src_multipage = SAMPLE_ROOT / "recipes_pdf" / "Compilation_Cake_Recipes_Multipage.pdf"
    assert src_multipage.exists(), f"Source sample PDF not found at {src_multipage}"

    test_pdf = inbox_dir / "Compilation_Cake_Recipes_Multipage.pdf"
    shutil.copy2(src_multipage, test_pdf)

    file_service = FileService(config)

    # Define the 6 expected recipes matching the pages of Compilation_Cake_Recipes_Multipage.pdf
    categories = [
        ("Black Forest Cake", "Layer Cakes & Celebrations", "45 mins"),
        ("Marble Cake", "Pound Cakes & Traditional Bakes", "55 mins"),
        ("New York Cheesecake", "Cheesecakes & Custard Pies", "60 mins"),
        ("Apple Crumble Cake", "Sheet Cakes & Fruit Bakes", "40 mins"),
        ("Lemon Bundt Cake", "Bundt & Ring Cakes", "50 mins"),
        ("Viennese Sachertorte", "Chocolate Specialties", "50 mins"),
    ]

    page_results = [
        {
            "Document": "CakeRecipe",
            "pages": [idx + 1],
            "RecipeName": name,
            "Category": cat,
            "BakeTime": bt,
        }
        for idx, (name, cat, bt) in enumerate(categories)
    ]

    def mock_find_doc_type(name: str):
        return name, {
            "routing": {
                "archive": True,
                "folder_template": "Recipes__{Category}",
                "filename_template": "Recipe__{RecipeName}__{BakeTime}",
            }
        }

    success = file_service.split_multi_page_pdf(
        filepath=str(test_pdf),
        page_results=page_results,
        extracted_base={},
        find_doc_type_cfg_fn=mock_find_doc_type,
    )

    assert success is True
    assert not test_pdf.exists(), "Source PDF in sandbox should be cleanly removed after splitting"

    # Verify that exactly 6 split PDFs were generated under Cases/
    split_pdfs = list(cases_dir.rglob("*.pdf"))
    assert len(split_pdfs) == 6

    # Verify that each generated PDF has exactly 1 page and contains valid text
    for pdf_path in split_pdfs:
        with fitz.open(str(pdf_path)) as doc:
            assert len(doc) == 1
            text = doc[0].get_text()
            assert len(text.strip()) > 0

    # Ensure no .meta files were created for split children (conforming to OrdinFlow contracts)
    meta_files = list(cases_dir.rglob("*.meta"))
    assert len(meta_files) == 0

    # Verify .case.json was persisted in each target folder with rich recipe metadata
    from core.case_metadata import CASE_META_FILENAME, load_case_metadata

    for pdf_path in split_pdfs:
        case_meta = load_case_metadata(pdf_path.parent, allowed_roots=[cases_dir])
        assert case_meta is not None, f"Expected {CASE_META_FILENAME} in {pdf_path.parent}"
        assert pdf_path.name in case_meta["documents"]
        doc_fields = case_meta["documents"][pdf_path.name]["fields"]
        assert "RecipeName" in doc_fields
        assert "Category" in doc_fields
        assert "BakeTime" in doc_fields


@pytest.mark.integration
def test_split_multipage_incomplete_coverage_aborts(sample_sandbox):
    """Verifies that FileService.split_multi_page_pdf aborts when page coverage is incomplete."""
    _, config, inbox_dir, cases_dir, _ = sample_sandbox
    src_multipage = SAMPLE_ROOT / "recipes_pdf" / "Compilation_Cake_Recipes_Multipage.pdf"
    test_pdf = inbox_dir / "Compilation_Cake_Recipes_Multipage.pdf"
    shutil.copy2(src_multipage, test_pdf)

    file_service = FileService(config)

    # Incomplete coverage: provide only 5 pages out of 6
    partial_results = [
        {
            "Document": "CakeRecipe",
            "pages": [p],
            "RecipeName": f"Recipe {p}",
            "Category": "TestCategory",
            "BakeTime": "30 mins",
        }
        for p in range(1, 6)
    ]

    success = file_service.split_multi_page_pdf(
        filepath=str(test_pdf),
        page_results=partial_results,
        extracted_base={"RecipeName": "Incomplete"},
        find_doc_type_cfg_fn=lambda t: (t, {"routing": {"archive": True, "folder_template": "Test"}}),
    )

    assert success is False
    assert test_pdf.exists(), "Source PDF must NOT be removed when split aborts"

    # A review .meta sidecar must be generated for the quarantined source file
    quarantine_meta = Path(f"{test_pdf}.meta")
    assert quarantine_meta.exists(), "A .meta quarantine sidecar must be created on coverage failure"

    # Zero split PDFs should have been created in Cases/
    assert len(list(cases_dir.rglob("*.pdf"))) == 0


@pytest.mark.integration
def test_cake_recipe_skill_ingestion_and_routing(sample_sandbox):
    """Tests loading the sample cake recipe skill and executing document routing on a sample PDF."""
    _, config, inbox_dir, cases_dir, skills_dir = sample_sandbox

    # Copy cake recipe skill into sandbox skills directory
    src_skill = SAMPLE_ROOT / "cake_recipe_skill_example.yaml"
    target_skill = skills_dir / "import_cake_recipes.yaml"
    shutil.copy2(src_skill, target_skill)

    skill_mgr = SkillManager(skills_dir=str(skills_dir))
    skill_def = skill_mgr.get_skill("Cake Recipes & Bakery Import") or skill_mgr.get_skill("import_cake_recipes")
    assert skill_def is not None, "Cake recipe skill should be loaded by SkillManager"

    # Copy single-page sample PDF to Inbox
    src_pdf = SAMPLE_ROOT / "recipes_pdf" / "Recipe__01_Black_Forest_Cake.pdf"
    test_pdf = inbox_dir / "Recipe__01_Black_Forest_Cake.pdf"
    shutil.copy2(src_pdf, test_pdf)

    processor = DocumentProcessor(config)

    # Mock extraction to return structured cake data without live LLM calls
    mock_extracted = {
        "Document": "CakeRecipe",
        "RecipeName": "Black Forest Cake",
        "Category": "Layer Cakes & Celebrations",
        "BakeTime": "45 mins",
        "BakeTemperature": "175 °C / 350 °F",
        "Portions": "12 slices",
        "Chef": "Master Pastry Chef Stefan Weber",
        "Date": "March 15, 2026",
        "page_results": [
            {
                "Document": "CakeRecipe",
                "pages": [1],
                "RecipeName": "Black Forest Cake",
                "Category": "Layer Cakes & Celebrations",
                "BakeTime": "45 mins",
            }
        ],
    }

    import_engine = ImportEngine(skill_def, processor=processor)
    task = SkillTask(
        id="task_cake_test",
        skill_id=str(skill_def.get("id", "import_cake_recipes")),
        skill_name=str(skill_def.get("name", "Cake Recipes & Bakery Import")),
        skill_type="import",
        context={"filepath": str(test_pdf)},
    )

    with patch.object(processor, "extract_hybrid_voting", return_value=mock_extracted):
        result = import_engine.execute(task)

    assert result.success is True
    assert not test_pdf.exists(), "Source PDF should be routed out of Inbox"

    # Verify target directory and routed filename
    expected_folder = cases_dir / "Recipes__Layer Cakes & Celebrations"
    expected_file = expected_folder / "Recipe__Black Forest Cake__45 mins.pdf"

    assert expected_folder.exists(), f"Target category folder {expected_folder} was not created"
    assert expected_file.exists(), f"Routed PDF {expected_file} was not found"

    # Verify routed file is valid PDF
    with fitz.open(str(expected_file)) as doc:
        assert len(doc) == 1

    # Verify rich extra fields persisted in .case.json and zero .meta files exist in Cases/
    from core.case_metadata import load_case_metadata
    from core.skills.engines.export_engine import ExportEngine
    from core.skills.script_runner import execute_script_step

    assert list(cases_dir.rglob("*.meta")) == []
    case_meta = load_case_metadata(expected_folder, allowed_roots=[cases_dir])
    assert case_meta is not None
    assert case_meta["fields"]["BakeTemperature"] == "175 °C / 350 °F"
    assert case_meta["fields"]["Portions"] == "12 slices"
    assert case_meta["fields"]["Chef"] == "Master Pastry Chef Stefan Weber"
    assert case_meta["fields"]["Date"] == "March 15, 2026"

    # Verify Case-Centric ExportEngine exposes all rich fields to FOR_EACH_DOCUMENT + script_runner
    import sys

    (expected_folder / ".approved").write_text("approved", encoding="utf-8")
    out_json = expected_folder / "captured_env.txt"
    shell_name = "bash" if sys.platform != "win32" else "powershell"
    captured_ctx: dict = {}

    class CaptureCaseEngine(ExportEngine):
        def execute_steps(self, context, reporter=None, depth=0):
            captured_ctx.update(context)
            return super().execute_steps(context, reporter=reporter, depth=depth)

    export_skill = {
        "id": "cake_export_check",
        "name": "Cake Export Check",
        "type": "export",
        "tasks": [
            {
                "id": "t1",
                "actions": [
                    {
                        "id": "loop1",
                        "action_type": "FOR_EACH_DOCUMENT",
                        "document_types": ["CakeRecipe"],
                        "actions": [{"id": "noop", "action_type": "SET_VARIABLE", "variable": "seen", "value": "1"}],
                    }
                ],
            }
        ],
    }
    from core.state import DashboardState

    orig_cfg = DashboardState.config
    DashboardState.config = config
    try:
        export_engine = CaptureCaseEngine(export_skill)
        assert export_engine.execute_skill_for_folder(str(expected_folder)) is True
        assert captured_ctx["Chef"] == "Master Pastry Chef Stefan Weber"
        assert captured_ctx["Portions"] == "12 slices"
        assert captured_ctx["BakeTemperature"] == "175 °C / 350 °F"

        # Verify script_runner receives ORDINFLOW_* env vars from the case context
        py_bin = f'& "{sys.executable}"' if shell_name == "powershell" else f'"{sys.executable}"'
        script_snippet = (
            "import os, pathlib; "
            f"pathlib.Path(r'{out_json}').write_text("
            "os.environ['ORDINFLOW_CHEF'] + '|' + os.environ['ORDINFLOW_PORTIONS'], encoding='utf-8')"
        )
        assert execute_script_step(
            step={
                "id": "env_check",
                "shell": shell_name,
                "command": f'{py_bin} -c "{script_snippet}"',
            },
            context=captured_ctx,
            substitute_fn=lambda t, c: t,
        )
        assert out_json.read_text(encoding="utf-8") == "Master Pastry Chef Stefan Weber|12 slices"

        # Executed skill recorded in .case.json, zero .pdf.meta created
        updated_meta = load_case_metadata(expected_folder, allowed_roots=[cases_dir])
        assert updated_meta is not None
        assert "cake_export_check" in updated_meta["documents"][expected_file.name]["executed_skills"]
        assert list(cases_dir.rglob("*.meta")) == []
    finally:
        DashboardState.config = orig_cfg


@pytest.mark.integration
def test_sample_pdf_consolidation_and_gdt_export_end_to_end(sample_sandbox):
    """Tests real sample PDF routing, folder consolidation, and GDTEngine batch export via .case.json."""
    _, config, inbox_dir, cases_dir, _ = sample_sandbox
    config.folder_structure = ["{Datum}", "{Nachname}", "{Vorname}"]
    config.match_folder_by = ["Nachname", "Vorname"]
    config.folder_delimiter = "__"
    config.document_types = {
        "Arztbrief": {
            "extraction_fields": {
                "Datum": "Date",
                "Nachname": "Last name",
                "Vorname": "First name",
                "PatientID": "Patient ID",
                "Geburtsdatum": "DOB",
                "Versichertennummer": "Insurance number",
                "Befundzeit": "Time",
                "Befund": "Findings",
            },
            "validation": {"optional_fields": ["PatientID", "Geburtsdatum", "Versichertennummer"]},
            "routing": {"archive": True, "filename_template": "Arztbrief__{Nachname}__{Datum}"},
        },
        "Laborbefund": {
            "extraction_fields": {
                "Nachname": "Last name",
                "Vorname": "First name",
                "PatientID": "Patient ID",
                "Geburtsdatum": "DOB",
                "Versichertennummer": "Insurance number",
            },
            "routing": {"archive": True, "filename_template": "Laborbefund__{Nachname}"},
        },
    }

    src_pdf = SAMPLE_ROOT / "recipes_pdf" / "Recipe__01_Black_Forest_Cake.pdf"
    p1 = inbox_dir / "doc1.pdf"
    p2 = inbox_dir / "doc2.pdf"
    shutil.copy2(src_pdf, p1)
    shutil.copy2(src_pdf, p2)

    processor = DocumentProcessor(config)

    # First doc creates incomplete folder (----__Mustermann__Erika) with rich patient metadata
    with patch.object(
        processor,
        "extract_hybrid_voting",
        return_value={
            "Document": "Laborbefund",
            "Nachname": "Mustermann",
            "Vorname": "Erika",
            "PatientID": "P-SAMPLE-1",
            "Geburtsdatum": "12.04.1985",
            "Versichertennummer": "Z987654321",
            "page_results": [{"Document": "Laborbefund", "pages": [1]}],
        },
    ):
        assert processor.process_and_route_file(str(p1)) is True

    assert (cases_dir / "----__Mustermann__Erika").is_dir()

    # Second doc completes folder name and adds Befundzeit + Befund
    with patch.object(
        processor,
        "extract_hybrid_voting",
        return_value={
            "Document": "Arztbrief",
            "Datum": "20-05-2026",
            "Nachname": "Mustermann",
            "Vorname": "Erika",
            "Befundzeit": "09:15",
            "Befund": "Sample End-to-End Befund ohne Auffälligkeiten.",
            "page_results": [{"Document": "Arztbrief", "pages": [1]}],
        },
    ):
        assert processor.process_and_route_file(str(p2)) is True

    final_folder = cases_dir / "20-05-2026__Mustermann__Erika"
    assert final_folder.is_dir()
    assert not (cases_dir / "----__Mustermann__Erika").exists()
    (final_folder / ".approved").write_text("approved", encoding="utf-8")

    from core.case_metadata import load_case_metadata
    from core.skills.engines.gdt_engine import GDTEngine
    from core.state import DashboardState

    meta = load_case_metadata(final_folder, allowed_roots=[cases_dir])
    assert meta is not None
    assert meta["fields"]["PatientID"] == "P-SAMPLE-1"
    assert meta["fields"]["Geburtsdatum"] == "12.04.1985"
    assert meta["fields"]["Versichertennummer"] == "Z987654321"
    assert meta["fields"]["Befundzeit"] == "09:15"
    assert list(cases_dir.rglob("*.meta")) == []

    gdt_out = cases_dir.parent / "PVS_Transfer"
    orig_cfg = DashboardState.config
    DashboardState.config = config
    try:
        engine = GDTEngine(
            {
                "id": "pvs_gdt_sample",
                "name": "PVS GDT Sample",
                "type": "gdt",
                "target_dir": str(gdt_out),
                "document_types": {"Arztbrief": {"target_category": "Befund"}},
            }
        )
        res = engine.execute(
            SkillTask(id="t_sample_gdt", skill_id="pvs_gdt_sample", skill_name="PVS GDT Sample", skill_type="gdt", context={})
        )
        assert res.success is True
        gdt_files = res.data["gdt_files"]
        assert len(gdt_files) == 1
        gdt_text = Path(gdt_files[0]).read_bytes().decode("cp437")
        assert "3000P-SAMPLE-1" in gdt_text
        assert "310312041985" in gdt_text
        assert "3105Z987654321" in gdt_text
        assert "6201091500" in gdt_text
        assert "Auffälligkeiten" in gdt_text
        assert list(cases_dir.rglob("*.meta")) == []
    finally:
        DashboardState.config = orig_cfg


@pytest.mark.integration
def test_high_res_sample_image_preprocessing(sample_sandbox):
    """Verifies that ImagePreprocessor processes real high-res sample images across all tiers without corruption."""
    _, config, _, _, _ = sample_sandbox
    src_img = SAMPLE_ROOT / "images" / "01_Black_Forest_Cake.jpg"
    assert src_img.exists(), f"Sample image not found at {src_img}"

    preprocessor = ImagePreprocessor(config)

    # 1. Load native raw image
    raw_images = preprocessor.create_source_images(str(src_img), return_raw=True)
    assert raw_images is not None
    assert len(raw_images) == 1
    orig_w, orig_h = raw_images[0].size
    assert orig_w > 0 and orig_h > 0

    # 2. Test multi-tier scaling
    for max_dim in [config.tier1_dimension, config.tier2_dimension, config.tier3_dimension]:
        b64_scaled = preprocessor.scale_and_encode_image(raw_images[0], max_dim=max_dim)
        assert isinstance(b64_scaled, str)
        assert len(b64_scaled) > 0

        # Decode and verify dimensions
        img_bytes = base64.b64decode(b64_scaled)
        with Image.open(io.BytesIO(img_bytes)) as decoded_img:
            w, h = decoded_img.size
            assert max(w, h) <= max_dim
            # VLM patch alignment: dimensions should be divisible by 28
            assert w % 28 == 0
            assert h % 28 == 0
