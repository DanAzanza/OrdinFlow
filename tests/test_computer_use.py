"""Unit and boundary tests for the clean-slate `core/computer_use/` package."""

from __future__ import annotations

import ctypes
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image, ImageDraw

from core.computer_use.capture import ScreenSession
from core.computer_use.diff import (
    compute_frame_diff,
    compute_frame_fingerprint,
    prepare_vlm_crop,
)
from core.computer_use.grounding import UnifiedGrounder
from core.computer_use.input import (
    INPUT,
    normalize_virtual_coords,
    pack_wheel_delta,
)
from core.computer_use.models import CapturedFrame, DiffResult, OcrBox, Rect
from core.computer_use.recorder import build_recorded_locator
from core.computer_use.session import (
    ComputerUseSession,
    resolve_failure_policy,
    substitute_locator,
    validate_target_file_path,
)
from core.computer_use.vlm_grounding import (
    DIFF_EVAL_JSON_SCHEMA,
    GROUNDING_JSON_SCHEMA,
    build_zoom_rect,
    evaluate_diff_with_vlm,
    ground_with_vlm,
    parse_vlm_grounding_response,
    scale_normalized_bbox,
    scale_normalized_point,
)


def _make_frame(
    img: Image.Image,
    *,
    origin_x: int = 0,
    origin_y: int = 0,
    window_title: str = "TestApp",
) -> CapturedFrame:
    return CapturedFrame(
        image=img,
        origin_x=origin_x,
        origin_y=origin_y,
        width=img.width,
        height=img.height,
        timestamp=1.0,
        window_title=window_title,
        window_hwnd=1234,
        fingerprint=compute_frame_fingerprint(img),
    )


def _draw_solid(w: int, h: int, color: tuple[int, int, int] = (240, 240, 240)) -> Image.Image:
    return Image.new("RGB", (w, h), color)


# ---------------------------------------------------------------------------
# 1. Geometry (`Rect`)
# ---------------------------------------------------------------------------


def test_rect_pad_and_align_28px_and_clamping() -> None:
    bounds = Rect(0, 0, 800, 600)
    raw = Rect(100, 120, 150, 160)
    aligned = raw.pad_and_align(pad=28, align=28, bounds=bounds)
    assert aligned.width % 28 == 0
    assert aligned.height % 28 == 0
    assert aligned.left <= raw.left - 28
    assert aligned.top <= raw.top - 28
    assert aligned.right >= raw.right + 28
    assert aligned.bottom >= raw.bottom + 28

    # Edge rect must stay inside bounds after alignment expansion
    edge = Rect(0, 0, 35, 35).pad_and_align(pad=28, align=28, bounds=bounds)
    assert edge.left >= 0
    assert edge.top >= 0
    assert edge.right <= 800
    assert edge.bottom <= 600
    assert edge.width % 28 == 0
    assert edge.height % 28 == 0


def test_rect_union_clamp_and_intersects() -> None:
    a = Rect(10, 10, 50, 50)
    b = Rect(40, 40, 90, 80)
    empty = Rect(10, 10, 10, 20)
    assert a.intersects(b)
    assert not a.intersects(Rect(70, 70, 100, 100))
    assert a.intersects(Rect(55, 10, 80, 50), gap=5)
    assert a.union(b) == Rect(10, 10, 90, 80)
    assert a.union(empty) == a
    assert empty.union(a) == a
    assert Rect(-10, -5, 100, 100).clamp(Rect(0, 0, 80, 60)) == Rect(0, 0, 80, 60)


# ---------------------------------------------------------------------------
# 2. Perceptual Diffing, Caret Filtering & Exact CRC32 Fingerprinting
# ---------------------------------------------------------------------------


def test_compute_frame_diff_identical_and_caret_ignored() -> None:
    base = _draw_solid(640, 480)
    assert not compute_frame_diff(base, base.copy()).has_change

    # 2x18px blinking text caret must be eliminated by 3x3 morphological OPEN
    with_caret = base.copy()
    draw = ImageDraw.Draw(with_caret)
    draw.rectangle((120, 100, 121, 117), fill=(0, 0, 0))
    diff = compute_frame_diff(base, with_caret)
    assert not diff.has_change
    assert diff.regions == ()
    assert diff.merged_rect is None


def test_compute_frame_diff_isolates_localized_dropdown_with_28px_alignment() -> None:
    before = _draw_solid(800, 600)
    after = before.copy()
    draw = ImageDraw.Draw(after)
    draw.rectangle((300, 200, 460, 320), fill=(30, 60, 180))

    diff = compute_frame_diff(before, after)
    assert diff.has_change
    assert not diff.is_full_change
    assert diff.merged_rect is not None
    assert diff.merged_rect.left <= 300
    assert diff.merged_rect.top <= 200
    assert diff.merged_rect.right >= 460
    assert diff.merged_rect.bottom >= 320
    assert diff.merged_rect.width % 28 == 0
    assert diff.merged_rect.height % 28 == 0
    assert diff.merged_rect.area < (800 * 600) // 2


def test_compute_frame_diff_full_change_and_size_mismatch() -> None:
    before = _draw_solid(320, 240, (250, 250, 250))
    after_inverted = _draw_solid(320, 240, (20, 20, 20))
    diff_full = compute_frame_diff(before, after_inverted)
    assert diff_full.has_change
    assert diff_full.is_full_change
    assert diff_full.merged_rect == Rect(0, 0, 320, 240)

    diff_resize = compute_frame_diff(before, _draw_solid(400, 300))
    assert diff_resize.has_change
    assert diff_resize.is_full_change

    diff_none = compute_frame_diff(None, before)
    assert diff_none.has_change
    assert diff_none.is_full_change


def test_exact_crc32_fingerprint_detects_tiny_text_change() -> None:
    img_ok = _draw_solid(640, 480, (255, 255, 255))
    ImageDraw.Draw(img_ok).text((40, 40), "OK", fill=(0, 0, 0))
    img_err = _draw_solid(640, 480, (255, 255, 255))
    ImageDraw.Draw(img_err).text((40, 40), "Fehler", fill=(0, 0, 0))
    assert compute_frame_fingerprint(img_ok) != compute_frame_fingerprint(img_err)
    assert compute_frame_fingerprint(img_ok) == compute_frame_fingerprint(img_ok.copy())


def test_prepare_vlm_crop_direct_resize_28px_aligned_no_letterbox() -> None:
    img = _draw_solid(1920, 1080, (10, 120, 200))
    frame = _make_frame(img)
    crop, src, scale = prepare_vlm_crop(frame, max_dim=1120)
    assert src == Rect(0, 0, 1920, 1080)
    assert crop.width <= 1120
    assert crop.height <= 1120
    assert crop.width % 28 == 0
    assert crop.height % 28 == 0
    assert scale < 1.0
    # Verify no black letterbox borders were introduced
    assert crop.getpixel((0, 0)) == (10, 120, 200)
    assert crop.getpixel((crop.width - 1, crop.height - 1)) == (10, 120, 200)


# ---------------------------------------------------------------------------
# 3. Qwen3-VL `[0, 1000]` Grounding Parser, Schemas & Zoom Refinement
# ---------------------------------------------------------------------------


def test_vlm_schemas_are_flat_gbnf_safe() -> None:
    for schema in (GROUNDING_JSON_SCHEMA, DIFF_EVAL_JSON_SCHEMA):
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        for prop_def in schema["properties"].values():
            assert "anyOf" not in prop_def
            assert "oneOf" not in prop_def
            assert isinstance(prop_def["type"], str)


@pytest.mark.parametrize(
    ("raw", "expected_found", "expected_pt", "expected_bbox"),
    [
        (
            '<think>checking button</think>\n```json\n{"found": true, "x": 500, "y": 250, "x1": 450, "y1": 220, "x2": 550, "y2": 280, "reason": "Save"}\n```',
            True,
            (500.0, 250.0),
            (450.0, 220.0, 550.0, 280.0),
        ),
        (
            '{"point_2d": [1200, -5], "bbox_2d": [100, 200, 300, 400], "label": "OK"}',
            True,
            (1000.0, 0.0),
            (100.0, 200.0, 300.0, 400.0),
        ),
        (
            '{"bbox_2d": [200, 300, 400, 500]}',
            True,
            (300.0, 400.0),
            (200.0, 300.0, 400.0, 500.0),
        ),
        (
            '{"found": false, "x": 0, "y": 0, "x1": 0, "y1": 0, "x2": 0, "y2": 0, "reason": "Missing"}',
            False,
            None,
            None,
        ),
        ("not json at all", False, None, None),
    ],
)
def test_parse_vlm_grounding_response(
    raw: str,
    expected_found: bool,
    expected_pt: tuple[float, float] | None,
    expected_bbox: tuple[float, float, float, float] | None,
) -> None:
    found, pt, bbox, _ = parse_vlm_grounding_response(raw)
    assert found is expected_found
    assert pt == expected_pt
    assert bbox == expected_bbox


def test_scale_normalized_coords_and_zoom_rect() -> None:
    src = Rect(100, 200, 1100, 700)
    assert scale_normalized_point(0, 0, src) == (100, 200)
    assert scale_normalized_point(1000, 1000, src) == (1099, 699)
    assert scale_normalized_bbox((100, 200, 500, 600), src) == Rect(200, 300, 600, 500)

    bounds = Rect(0, 0, 1920, 1080)
    zoom = build_zoom_rect((50, 50), bounds, size=448)
    assert zoom.left >= 0 and zoom.top >= 0
    assert zoom.right <= 1920 and zoom.bottom <= 1080
    assert zoom.width % 28 == 0 and zoom.height % 28 == 0


def test_ground_with_vlm_single_image_and_zoom_refinement() -> None:
    frame = _make_frame(_draw_solid(1920, 1080), origin_x=100, origin_y=50)
    payloads: list[dict[str, object]] = []

    def fake_call(payload: dict[str, object]) -> str:
        payloads.append(payload)
        if len(payloads) == 1:
            # Small element (~3% of screen) triggers coarse-to-fine zoom pass
            return '{"found": true, "x": 500, "y": 500, "x1": 490, "y1": 490, "x2": 510, "y2": 510, "reason": "icon"}'
        return '{"found": true, "x": 500, "y": 500, "x1": 400, "y1": 400, "x2": 600, "y2": 600, "reason": "icon refined"}'

    extractor = MagicMock()
    extractor.call_vision_api_json.side_effect = fake_call

    match = ground_with_vlm(frame, "Tiny icon", extractor, used_diff_crop=False)
    assert match is not None
    assert match.tier == "vlm"
    assert len(payloads) == 2
    for p in payloads:
        msgs = p["messages"]
        assert isinstance(msgs, list)
        user_msg = msgs[1]
        assert len(user_msg["images"]) == 1  # Strictly max 1 image per VLM call
    assert match.x == 100 + 960
    assert match.y == 50 + 540


def test_evaluate_diff_with_vlm_sends_single_dirty_crop() -> None:
    frame = _make_frame(_draw_solid(1000, 800))
    no_diff = DiffResult(False, False, 0.0, (), None)
    extractor = MagicMock()
    ok_no, _ = evaluate_diff_with_vlm(frame, no_diff, "Dialog visible?", extractor)
    assert not ok_no
    extractor.call_vision_api_json.assert_not_called()

    local_diff = DiffResult(True, False, 0.1, (), Rect(200, 100, 480, 380))
    extractor.call_vision_api_json.return_value = '{"matches": true, "summary": "Dialog opened"}'
    ok, summary = evaluate_diff_with_vlm(frame, local_diff, "Dialog visible?", extractor)
    assert ok is True
    assert summary == "Dialog opened"
    sent_payload = extractor.call_vision_api_json.call_args.args[0]
    assert len(sent_payload["messages"][1]["images"]) == 1


# ---------------------------------------------------------------------------
# 4. UnifiedGrounder 4-Tier Cascade
# ---------------------------------------------------------------------------


def test_unified_grounder_cascade_and_ocr_cache_and_diff_gate() -> None:
    img = _draw_solid(800, 600)
    frame = _make_frame(img, origin_x=10, origin_y=20)
    session = ScreenSession()
    extractor = MagicMock()
    grounder = UnifiedGrounder(session=session, vision_extractor=extractor)

    # Tier 0: UIA wins immediately when criteria present
    uia_elem = {"center": (150, 250), "rect": {"left": 100, "top": 230, "right": 200, "bottom": 270}, "name": "Save"}
    with (
        patch("core.computer_use.grounding.sys.platform", "win32"),
        patch("core.computer_use.grounding.UIALocator.find_element", return_value=uia_elem),
    ):
        m0 = grounder.locate({"automation_id": "btnSave", "name": "Save"}, window_title="PVS")
    assert m0 is not None and m0.tier == "uia" and (m0.x, m0.y) == (150, 250)

    # Tier 1: OCR exact match beats contains, and second call hits exact CRC32 cache
    boxes = [
        OcrBox(text="Save As", rect=Rect(10, 10, 90, 40)),
        OcrBox(text="Save", rect=Rect(200, 300, 260, 330)),
    ]
    with patch("core.computer_use.capture._run_ocr_on_image", return_value=boxes) as mock_ocr:
        m1 = grounder.locate({"type": "ocr_contains", "prompt": "Save"}, window_title="PVS", reuse_frame=frame)
        m2 = grounder.locate({"type": "ocr_contains", "prompt": "Save"}, window_title="PVS", reuse_frame=frame)
    assert m1 is not None and m1.tier == "ocr"
    assert (m1.x, m1.y) == (10 + 230, 20 + 315)  # Exact "Save" won over "Save As"
    assert m2 is not None and (m2.x, m2.y) == (m1.x, m1.y)
    assert mock_ocr.call_count == 1  # Exact CRC32 cache hit

    # Tier 2: Diff-crop VLM skipped when dirty region area < 10_000
    session.last_diff = DiffResult(True, False, 0.01, (), Rect(0, 0, 50, 50))
    extractor.call_vision_api_json.return_value = '{"found": true, "x": 500, "y": 500, "x1": 400, "y1": 400, "x2": 600, "y2": 600, "reason": "btn"}'
    m3 = grounder.locate({"type": "vlm", "prompt": "Icon"}, window_title="PVS", prefer_diff=True, reuse_frame=frame)
    assert m3 is not None and m3.tier == "vlm" and not m3.used_diff_crop

    # Tier 2: Diff-crop VLM used when dirty region area >= 10_000
    session.last_diff = DiffResult(True, False, 0.2, (), Rect(100, 100, 300, 300))
    m4 = grounder.locate({"type": "vlm", "prompt": "Icon"}, window_title="PVS", prefer_diff=True, reuse_frame=frame)
    assert m4 is not None and m4.tier == "vlm_diff" and m4.used_diff_crop

    # Tier 3: rel_pos fallback when everything else misses
    extractor.call_vision_api_json.return_value = '{"found": false, "x": 0, "y": 0, "x1": 0, "y1": 0, "x2": 0, "y2": 0, "reason": ""}'
    m5 = grounder.locate(
        {"type": "auto", "prompt": "Unlabeled", "rel_pos": [0.5, 0.25]},
        window_title="PVS",
        reuse_frame=frame,
    )
    assert m5 is not None and m5.tier == "rel_pos"
    assert m5.x == 10 + int(round(0.5 * 799))
    assert m5.y == 20 + int(round(0.25 * 599))


# ---------------------------------------------------------------------------
# 5. ComputerUseSession Actions, Policies & Security Boundaries
# ---------------------------------------------------------------------------


def test_resolve_failure_policy_and_substitute_locator() -> None:
    assert resolve_failure_policy({}) == "stop"
    assert resolve_failure_policy({"on_error": "ABORT"}) == "stop"
    assert resolve_failure_policy({"on_error": {"action": "ignore"}}) == "continue"
    assert resolve_failure_policy({"on_error": "RETRY"}) == "retry"
    assert resolve_failure_policy({"on_failure": "run_skill"}) == "run_skill"

    orig = {"prompt": "Patient {name}", "rel_pos": [0.1, 0.2]}
    out = substitute_locator(orig, {"name": "Muster"}, lambda s, c: s.format(**c))
    assert out["prompt"] == "Patient Muster"
    assert orig["prompt"] == "Patient {name}"  # Input never mutated


def test_validate_target_file_path_rejects_traversal_reserved_and_outside() -> None:
    ok_trav, _, _ = validate_target_file_path("../../Windows/System32/cmd.exe", must_exist=False)
    assert not ok_trav

    with tempfile.TemporaryDirectory() as tmp:
        reserved = Path(tmp) / "CON.txt"
        ok_res, _, _ = validate_target_file_path(str(reserved), must_exist=False)
        assert not ok_res

        valid = Path(tmp) / "report.pdf"
        valid.write_bytes(b"%PDF-1.4")
        ok_valid, resolved, err = validate_target_file_path(str(valid), must_exist=True)
        assert ok_valid and err is None and Path(resolved) == valid.resolve()

    ok_sys, _, _ = validate_target_file_path("C:\\Windows\\notepad.exe", must_exist=True, allow_desktop=False)
    assert not ok_sys


def test_session_click_verify_change_wait_and_scroll() -> None:
    session = ComputerUseSession(vision_extractor=MagicMock())
    f1 = _make_frame(_draw_solid(600, 400, (240, 240, 240)))
    f2_img = _draw_solid(600, 400, (240, 240, 240))
    ImageDraw.Draw(f2_img).rectangle((100, 100, 300, 250), fill=(20, 40, 180))
    f2 = _make_frame(f2_img)

    match_obj = MagicMock(x=200, y=150, tier="ocr", label="Open")
    with (
        patch("core.computer_use.session.verify_and_ensure_focus", return_value=(True, None)),
        patch("core.computer_use.session.capture_window", return_value=f1),
        patch("core.computer_use.capture.capture_window", return_value=f2),
        patch.object(session.grounder, "locate", return_value=match_obj),
        patch("core.computer_use.session.send_click") as mock_click,
    ):
        outcome_ok = session.click(
            {"locator": {"prompt": "Open"}, "verify_change": True},
            "s1",
            "CLICK",
            {},
            "PVS",
            lambda s, _: s,
            lambda: True,
            lambda _: True,
        )
    assert outcome_ok.success and outcome_ok.changed
    mock_click.assert_called_once_with(200, 150)

    # Identical before/after fails verify_change
    with (
        patch("core.computer_use.session.verify_and_ensure_focus", return_value=(True, None)),
        patch("core.computer_use.session.capture_window", return_value=f1),
        patch("core.computer_use.capture.capture_window", return_value=f1),
        patch.object(session.grounder, "locate", return_value=match_obj),
        patch("core.computer_use.session.send_click"),
    ):
        outcome_fail = session.click(
            {"locator": {"prompt": "Open"}, "verify_change": True, "max_retries": 1},
            "s2",
            "CLICK",
            {},
            "PVS",
            lambda s, _: s,
            lambda: True,
            lambda _: True,
        )
    assert not outcome_fail.success and not outcome_fail.changed

    # SCROLL targets window center with signed wheel delta
    with (
        patch("core.computer_use.session.verify_and_ensure_focus", return_value=(True, None)),
        patch("core.computer_use.session.capture_window", return_value=f1),
        patch("core.computer_use.session.send_scroll", return_value=True) as mock_scroll,
    ):
        sc_ok = session.scroll(
            {"direction": "down", "clicks": 4},
            {},
            "PVS",
            lambda s, _: s,
        )
    assert sc_ok.success
    mock_scroll.assert_called_once_with(300, 200, delta=-480)

    # wait_for_element skips duplicate OCR/locate when fingerprint unchanged
    with (
        patch("core.computer_use.session.capture_window", side_effect=[f1, f1, f2]),
        patch.object(session.grounder, "locate", side_effect=[None, match_obj]) as mock_loc,
    ):
        found = session.wait_for_element(
            {"locator": {"prompt": "Loaded"}, "timeout_s": 2.0, "poll_interval_s": 0.01},
            {},
            "PVS",
            lambda s, _: s,
            lambda: True,
            lambda _: True,
        )
    assert found is True
    assert mock_loc.call_count == 2  # f1 checked once, duplicate f1 skipped, f2 checked


def test_session_wait_for_change_stable_and_verify_screen_diff() -> None:
    extractor = MagicMock()
    extractor.call_vision_api_json.return_value = '{"matches": true, "summary": "Saved toast visible"}'
    session = ComputerUseSession(vision_extractor=extractor)

    f1 = _make_frame(_draw_solid(500, 400, (240, 240, 240)))
    f2_img = _draw_solid(500, 400, (240, 240, 240))
    ImageDraw.Draw(f2_img).rectangle((50, 50, 250, 200), fill=(10, 150, 40))
    f2 = _make_frame(f2_img)

    with (
        patch("core.computer_use.session.capture_window", return_value=f1),
        patch("core.computer_use.capture.capture_window", side_effect=[f1, f2]),
    ):
        chg = session.wait_for_change(
            {"timeout_s": 2.0, "poll_interval_s": 0.01, "question": "Saved toast visible?"},
            {},
            "PVS",
            lambda s, _: s,
            lambda: True,
            lambda _: True,
        )
    assert chg.success and chg.changed

    with patch("core.computer_use.session.capture_window", return_value=f2):
        ok, summary = session.verify_screen(
            {"mode": "diff_vlm", "question": "Saved toast visible?"},
            {},
            "PVS",
            lambda s, _: s,
        )
    assert ok is True and summary == "Saved toast visible"

    # wait_for_stable succeeds once frames stop changing
    with patch("core.computer_use.session.capture_window", side_effect=[f1, f2, f2, f2]):
        st = session.wait_for_stable(
            {"timeout_s": 2.0, "stable_ms": 0, "poll_interval_s": 0.01},
            {},
            "PVS",
            lambda s, _: s,
            lambda: True,
            lambda _: True,
        )
    assert st.success and not st.changed


# ---------------------------------------------------------------------------
# 6. Win32 SendInput Struct & Virtual Desktop Normalization
# ---------------------------------------------------------------------------


def test_input_struct_size_and_virtual_coords_and_wheel_delta() -> None:
    if sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(INPUT) == 40

    # Negative secondary monitor origin left of primary
    nx0, ny0 = normalize_virtual_coords(-1920, 0, -1920, 0, 3840, 1080)
    assert 0 <= nx0 < 32
    assert 0 <= ny0 < 100

    nx_max, ny_max = normalize_virtual_coords(9999, 9999, -1920, 0, 3840, 1080)
    assert (nx_max, ny_max) == (65535, 65535)

    assert pack_wheel_delta(-120) == (0xFFFFFFFF - 119)
    assert pack_wheel_delta(120) == 120


# ---------------------------------------------------------------------------
# 7. Recorder `build_recorded_locator`
# ---------------------------------------------------------------------------


def test_build_recorded_locator_priority_tiers() -> None:
    loc_uia, desc_uia = build_recorded_locator(
        100,
        200,
        uia_elem={"automation_id": "btnOK", "name": "OK", "control_type_name": "Button"},
        ocr_text="OK",
        rel_pos=[0.5, 0.8],
    )
    assert loc_uia["type"] == "auto"
    assert loc_uia["automation_id"] == "btnOK"
    assert loc_uia["control_type"] == "button"
    assert loc_uia["rel_pos"] == [0.5, 0.8]
    assert "OK" in desc_uia

    # Passive Text UIA element falls through to OCR
    loc_ocr, _ = build_recorded_locator(
        100,
        200,
        uia_elem={"automation_id": "", "name": "Label", "control_type_name": "Text"},
        ocr_text="Speichern",
        rel_pos=[0.2, 0.3],
    )
    assert loc_ocr["type"] == "ocr_contains"
    assert loc_ocr["prompt"] == "Speichern"
    assert loc_ocr["rel_pos"] == [0.2, 0.3]

    # No UIA, no OCR -> VLM with rel_pos anchor
    loc_vlm, _ = build_recorded_locator(50, 60, uia_elem=None, ocr_text="", rel_pos=[0.1, 0.9])
    assert loc_vlm["type"] == "vlm"
    assert loc_vlm["rel_pos"] == [0.1, 0.9]


# ---------------------------------------------------------------------------
# 8. Negative & Boundary Regression Tests (Pre-Commit Audit Blocker #4)
# ---------------------------------------------------------------------------


def test_session_click_verify_change_retries_and_succeeds_on_attempt_2() -> None:
    session = ComputerUseSession(vision_extractor=MagicMock())
    f1 = _make_frame(_draw_solid(500, 400, (240, 240, 240)))
    f2_img = _draw_solid(500, 400, (240, 240, 240))
    ImageDraw.Draw(f2_img).rectangle((80, 80, 260, 220), fill=(15, 70, 200))
    f2 = _make_frame(f2_img)
    match_obj = MagicMock(x=120, y=140, tier="ocr", label="Submit")

    with (
        patch("core.computer_use.session.verify_and_ensure_focus", return_value=(True, None)),
        patch("core.computer_use.session.capture_window", return_value=f1),
        patch("core.computer_use.capture.capture_window", side_effect=[f1, f2]),
        patch.object(session.grounder, "locate", return_value=match_obj),
        patch("core.computer_use.session.send_click") as mock_click,
    ):
        outcome = session.click(
            {"locator": {"prompt": "Submit"}, "verify_change": True, "max_retries": 2},
            "retry_step",
            "CLICK",
            {},
            "PVS",
            lambda s, _: s,
            lambda: True,
            lambda _: True,
        )

    assert outcome.success and outcome.changed
    assert mock_click.call_count == 2


def test_recorder_start_recording_sanitizes_skill_id() -> None:
    from core.computer_use.recorder import SkillRecorder

    rec = SkillRecorder()
    fake_listener = MagicMock()
    with (
        patch("core.computer_use.recorder.PYNPUT_AVAILABLE", True),
        patch("core.computer_use.recorder.mouse") as mock_mouse,
        patch("core.computer_use.recorder.keyboard") as mock_keyboard,
        patch("core.computer_use.recorder.get_active_window_title", return_value="PVS"),
    ):
        mock_mouse.Listener.return_value = fake_listener
        mock_keyboard.Listener.return_value = fake_listener
        rec.start_recording("My Export Skill (v2) / Test!")
        try:
            assert re.fullmatch(r"rec_my_export_skill_v2_test_\d+", rec.skill_id), rec.skill_id
        finally:
            rec.stop_recording()


def test_paste_text_via_clipboard_restores_clears_and_cleans_up_on_error() -> None:
    from core.computer_use.input import paste_text_via_clipboard

    fake_u32 = MagicMock()
    fake_k32 = MagicMock()
    fake_windll = MagicMock(user32=fake_u32, kernel32=fake_k32)

    # Case 1: prev_text present -> restores prev_text and marks private formats on write
    set_calls: list[tuple[str, bool]] = []

    def fake_set(_u32: object, _k32: object, text: str, *, mark_private: bool = False) -> bool:
        set_calls.append((text, mark_private))
        return True

    with (
        patch("core.computer_use.input.sys.platform", "win32"),
        patch("core.computer_use.input.ctypes.windll", fake_windll, create=True),
        patch("core.computer_use.input._open_clipboard_with_retry", return_value=True),
        patch("core.computer_use.input._get_clipboard_unicode", return_value="previous-value"),
        patch("core.computer_use.input._set_clipboard_unicode", side_effect=fake_set),
        patch("core.computer_use.input.send_hotkey") as mock_hotkey,
        patch("core.computer_use.input.time.sleep"),
    ):
        assert paste_text_via_clipboard("secret-patient-name", press_enter=False) is True
    assert set_calls == [("secret-patient-name", True), ("previous-value", False)]
    mock_hotkey.assert_called_once_with(["ctrl", "v"])
    fake_u32.EmptyClipboard.assert_not_called()

    # Case 2: prev_text None and send_hotkey raises -> finally still calls EmptyClipboard()
    fake_u32.reset_mock()
    with (
        patch("core.computer_use.input.sys.platform", "win32"),
        patch("core.computer_use.input.ctypes.windll", fake_windll, create=True),
        patch("core.computer_use.input._open_clipboard_with_retry", return_value=True),
        patch("core.computer_use.input._get_clipboard_unicode", return_value=None),
        patch("core.computer_use.input._set_clipboard_unicode", return_value=True),
        patch("core.computer_use.input.send_hotkey", side_effect=RuntimeError("hotkey failed")),
        patch("core.computer_use.input.type_unicode_text"),
        patch("core.computer_use.input.time.sleep"),
    ):
        assert paste_text_via_clipboard("temporary-pii", press_enter=False) is False
    fake_u32.EmptyClipboard.assert_called_once()


def test_set_clipboard_unicode_sets_history_exclusion_formats() -> None:
    from core.computer_use.input import _set_clipboard_unicode

    fake_u32 = MagicMock()
    fake_k32 = MagicMock()
    fake_u32.SetClipboardData.return_value = 1
    fake_k32.GlobalAlloc.return_value = 1
    buf = ctypes.create_string_buffer(128)
    fake_k32.GlobalLock.return_value = ctypes.addressof(buf)

    with patch("core.computer_use.input._set_dword_clipboard_format") as mock_dword:
        assert _set_clipboard_unicode(fake_u32, fake_k32, "Alice", mark_private=True) is True

    mock_dword.assert_any_call(fake_u32, fake_k32, "CanIncludeInClipboardHistory", 0)
    mock_dword.assert_any_call(fake_u32, fake_k32, "ExcludeClipboardContentFromMonitorProcessing", 0)


def test_session_type_text_secret_masking_and_empty_placeholder(caplog: pytest.LogCaptureFixture) -> None:
    session = ComputerUseSession()
    secret_val = "SuperSecret!9988"

    with (
        caplog.at_level("INFO"),
        patch("core.computer_use.session.verify_and_ensure_focus", return_value=(True, None)),
        patch("core.computer_use.session.paste_text_via_clipboard") as mock_paste,
        patch("core.computer_use.session.type_unicode_text") as mock_type,
    ):
        res = session.type_text(
            {"text": secret_val, "is_secret": True, "use_clipboard": True, "description": "Password field"},
            "sec1",
            "TYPE_TEXT",
            {},
            "PVS",
            lambda s, _: s,
        )
    assert res.success
    mock_paste.assert_not_called()
    mock_type.assert_called_once_with(secret_val, press_enter=False)
    assert secret_val not in caplog.text

    # Unresolved/empty placeholder fails fast
    res_empty = session.type_text(
        {"text": "{missing}"},
        "sec2",
        "TYPE_TEXT",
        {},
        "PVS",
        lambda s, _: "",
    )
    assert not res_empty.success
    assert "empty" in res_empty.error.lower()


def test_session_type_file_path_and_hotkey_boundaries() -> None:
    session = ComputerUseSession()

    # Focus Guard abort prevents pasting and hotkey dispatch
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = Path(tmp) / "doc.pdf"
        pdf_path.write_bytes(b"%PDF-1.4")
        with (
            patch("core.computer_use.session.verify_and_ensure_focus", return_value=(False, "focus stolen")),
            patch("core.computer_use.session.paste_text_via_clipboard") as mock_paste,
            patch("core.computer_use.session.send_hotkey") as mock_hotkey,
        ):
            fp_abort = session.type_file_path(
                {"file_path": str(pdf_path)},
                "fp1",
                {},
                "PVS",
                "",
                lambda s, _: s,
            )
            hk_abort = session.hotkey({"keys": ["ctrl", "s"]}, {}, "PVS", lambda s, _: s)
        assert not fp_abort.success and "focus" in fp_abort.error.lower()
        assert not hk_abort.success and "focus" in hk_abort.error.lower()
        mock_paste.assert_not_called()
        mock_hotkey.assert_not_called()

        # Save mode creates parent directory for non-existent file inside allowed root
        nested_save = Path(tmp) / "exports" / "out.pdf"
        with (
            patch("core.computer_use.session.verify_and_ensure_focus", return_value=(True, None)),
            patch("core.computer_use.session.paste_text_via_clipboard") as mock_paste_save,
        ):
            fp_save = session.type_file_path(
                {"file_path": str(nested_save), "mode": "save"},
                "fp2",
                {},
                "PVS",
                r"\\tsclient",
                lambda s, _: s,
            )
        assert fp_save.success
        assert nested_save.parent.is_dir()
        pasted_arg = mock_paste_save.call_args.args[0]
        assert pasted_arg.startswith(r"\\tsclient\\") or pasted_arg.startswith("\\\\tsclient\\")
        assert pasted_arg.endswith("out.pdf")


def test_session_wait_for_change_rejects_question_without_extractor() -> None:
    session = ComputerUseSession(vision_extractor=None)
    res = session.wait_for_change(
        {"question": "Did the dialog open?"},
        {},
        "PVS",
        lambda s, _: s,
        lambda: True,
        lambda _: True,
    )
    assert not res.success
    assert "vision_extractor" in res.error


def test_parse_vlm_grounding_rejects_non_finite_numbers() -> None:
    for raw in ('{"found": true, "x": NaN, "y": 500}', '{"found": true, "x": Infinity, "y": 500}'):
        found, pt, _, _ = parse_vlm_grounding_response(raw)
        assert not found
        assert pt is None


def test_compute_frame_diff_pure_numpy_fallback_without_cv2() -> None:
    before = _draw_solid(400, 300, (240, 240, 240))
    after = before.copy()
    ImageDraw.Draw(after).rectangle((100, 80, 220, 180), fill=(10, 40, 180))

    with patch("core.computer_use.diff.cv2", None):
        caret_img = before.copy()
        ImageDraw.Draw(caret_img).rectangle((50, 50, 51, 68), fill=(0, 0, 0))
        assert not compute_frame_diff(before, caret_img).has_change

        diff = compute_frame_diff(before, after)
        assert diff.has_change
        assert not diff.is_full_change
        assert diff.merged_rect is not None
        assert diff.merged_rect.width % 28 == 0
        assert diff.merged_rect.height % 28 == 0


def test_resolve_confined_path_handles_windows_83_short_path_and_leaf_symlink(tmp_path: Path) -> None:
    import os

    from core.utils import resolve_confined_path

    # Simulate Windows 8.3 short path (`RUNNER~1`) vs canonical long path (`runneradmin`)
    long_root = tmp_path / "runneradmin" / "Temp"
    long_root.mkdir(parents=True)
    target = long_root / "doc.pdf"
    target.write_bytes(b"%PDF-1.4")
    short_target = str(tmp_path / "RUNNER~1" / "Temp" / "doc.pdf")
    short_parent = str(tmp_path / "RUNNER~1" / "Temp")
    real_realpath = os.path.realpath

    def _expand_83(p: str | os.PathLike[str], strict: bool = False) -> str:
        s = str(p)
        if s == short_target:
            return str(target)
        if s == short_parent:
            return str(long_root)
        return real_realpath(p, strict=strict)

    with patch("core.utils.os.path.realpath", side_effect=_expand_83):
        resolved = resolve_confined_path(short_target, allowed_roots=[long_root])
        assert resolved == target.resolve()

        resolved_no_sym = resolve_confined_path(short_target, allowed_roots=[long_root], reject_symlink=True)
        assert resolved_no_sym == target.resolve()

    # Leaf symlink must still be rejected when reject_symlink=True
    with (
        patch("core.utils.os.path.realpath", side_effect=_expand_83),
        patch("core.utils.os.path.islink", return_value=True),
    ):
        assert resolve_confined_path(short_target, allowed_roots=[long_root], reject_symlink=True) is None
