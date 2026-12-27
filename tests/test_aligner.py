from __future__ import annotations

import ast
import asyncio
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import gate_check
import stage0_prepass
import stage2_apply_and_gate
from ai_editorial_loop.aligner import align_page, apply_alignment, normalize_facsimile, validate_override
from ai_editorial_loop.dsl import MEI, XML_ID
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.patch_ops import apply_patch_ops
from ai_editorial_loop.review_3pane import build_3pane_review_html
from assemble_work_mei import assemble_work
from validation.rules import edition_rows


STEM = "bsb00023110_00180"


def _page():
    root = ET.Element(f"{MEI}mei")
    music = ET.SubElement(root, f"{MEI}music")
    body = ET.SubElement(music, f"{MEI}body")
    mdiv = ET.SubElement(body, f"{MEI}mdiv")
    score = ET.SubElement(mdiv, f"{MEI}score")
    score_def = ET.SubElement(score, f"{MEI}scoreDef")
    staff_group = ET.SubElement(score_def, f"{MEI}staffGrp")
    for n in ("1", "3"):
        ET.SubElement(staff_group, f"{MEI}staffDef", {"n": n})
    return root, ET.SubElement(score, f"{MEI}section")


def _measure(sec, n, durs=("1",), **attrs):
    measure = ET.SubElement(sec, f"{MEI}measure", {XML_ID: f"m{n}", "n": str(n), **attrs})
    staff = ET.SubElement(measure, f"{MEI}staff", {"n": "1"})
    layer = ET.SubElement(staff, f"{MEI}layer", {"n": "1"})
    for i, dur in enumerate(durs):
        ET.SubElement(layer, f"{MEI}note", {XML_ID: f"m{n}n{i}", "pname": "c", "oct": "4", "dur": dur})
    return measure


def _systems(*widths):
    systems = []
    for i, row in enumerate(widths):
        system = []
        left = 0
        for j, width in enumerate(row):
            system.append({
                "zone_id": f"z{i}_{j}", "ulx": left, "uly": i * 100,
                "lrx": left + width, "lry": i * 100 + 50, "width": width, "height": 50,
            })
            left += width
        systems.append(system)
    return systems


def _nonmatches(result):
    return [(s.op, s.raw_index, s.zone_index) for s in result.candidates[0].steps if s.op != "match"]


def test_equal_counts_with_broken_facsimile_use_dp():
    root, sec = _page()
    zones = _systems([500, 500], [500])
    for n, zone in enumerate((z for row in zones for z in row), 1):
        _measure(sec, n, facs=f"#{zone['zone_id']}")
    assert align_page(root, sec, zones).status == "aligned_dp"
    annotation = ET.Element(f"{MEI}surface")
    ET.SubElement(annotation, f"{MEI}graphic", {"width": "1000", "height": "200"})
    normalize_facsimile(root, annotation, zones, STEM, 180)
    assert align_page(root, sec, zones).status == "aligned_exact"


def test_dp_merged_and_match_ignore_prefix_facs():
    root, sec = _page()
    zones = _systems([500, 500, 500], [500, 500])
    for n, durs in enumerate([("1",), ("1", "1"), ("1",), ("1",)], 1):
        if n == 3:
            ET.SubElement(sec, f"{MEI}sb")
        _measure(sec, n, durs, facs=f"#{[z for row in zones for z in row][n - 1]['zone_id']}")
    result = align_page(root, sec, zones)
    assert result.status == "aligned_dp"
    assert _nonmatches(result) == [("merged", 1, 1)]
    assert apply_alignment(root, sec, zones, result.candidates[0], STEM) == 1
    assert [m.get(XML_ID) for m in sec.iter(f"{MEI}measure")] == [
        "m1", "m2", f"m_placeholder_{STEM}_z0_2", "m3", "m4",
    ]
    assert zones[0][1]["paired_measure_id"] == zones[0][2]["measure_id"]
    assert zones[0][2]["raw_measure_id"] == "m2"
    assert zones[1][0]["measure_id"] == "m3"


def test_dp_cannot_merge_across_system_break():
    root, sec = _page()
    _measure(sec, 1, ("1", "1"), right="end")
    zones = _systems([500], [500])
    result = align_page(root, sec, zones)
    assert len(result.candidates) == 2
    assert all(step.op != "merged" for candidate in result.candidates for step in candidate.steps)
    assert [op for op, _, _ in _nonmatches(result)] == ["dropped"]


def test_dp_drops_narrow_longa_before_scoredef():
    root, sec = _page()
    _measure(sec, 1)
    _measure(sec, 2)
    ET.SubElement(sec, f"{MEI}sb")
    score_def = ET.SubElement(sec, f"{MEI}scoreDef")
    ET.SubElement(score_def, f"{MEI}staffDef", {"n": "4"})
    third = _measure(sec, 3)
    _measure(sec, 4)
    zones = _systems([600, 500, 210], [625, 500])
    result = align_page(root, sec, zones)
    assert result.status == "aligned_dp"
    assert _nonmatches(result) == [("dropped", 2, 2)]
    apply_alignment(root, sec, zones, result.candidates[0], STEM)
    placeholder = list(sec)[3]
    assert placeholder.get("type") == "omr-placeholder"
    assert list(sec)[4:6] == [score_def, third]
    assert [st.get("n") for st in placeholder] == ["1", "3"]
    assert all(st.find(f"{MEI}layer/{MEI}mRest") is not None for st in placeholder)


@pytest.mark.parametrize("barline", ["end", "dbl"])
def test_dp_phantom_removes_only_empty_nonclosing_bar_and_dangling_controls(barline):
    root, sec = _page()
    _measure(sec, 1)
    phantom = _measure(sec, 2, ())
    nested_id = phantom.find(f".//{MEI}layer")
    nested_id.set(XML_ID, "phantom_layer")
    other = _measure(sec, 3)
    ET.SubElement(other, f"{MEI}fermata", {"startid": "#phantom_layer"})
    final = _measure(sec, 4, (), right=barline)
    zones = _systems([500, 500], [500])
    result = align_page(root, sec, zones)
    assert result.status == "aligned_dp"
    assert _nonmatches(result) == [("phantom", 1, 1)]
    assert apply_alignment(root, sec, zones, result.candidates[0], STEM) == 0
    assert phantom not in sec
    assert final in sec and final.get("right") == barline
    assert other.find(f"{MEI}fermata") is None


def test_dp_gates_nearly_tied_distinct_alignments():
    root, sec = _page()
    _measure(sec, 1)
    ET.SubElement(sec, f"{MEI}sb")
    _measure(sec, 2)
    _measure(sec, 3)
    zones = _systems([500, 500], [500, 500])
    result = align_page(root, sec, zones)
    assert result.status == "needs_review"
    assert result.score_margin < 2
    assert "score_margin_below_threshold" in result.reasons
    assert result.candidates[0].steps != result.candidates[1].steps
    assert align_page(root, sec, zones, margin_threshold=0).status == "aligned_dp"


def test_dp_reports_no_path_when_all_raw_bars_must_be_kept():
    root, sec = _page()
    for n in range(1, 4):
        _measure(sec, n, (), right="end")
    result = align_page(root, sec, _systems([500], [500]))
    assert result.status == "needs_review"
    assert "no_valid_alignment" in result.reasons
    assert result.candidates == ()


def _override(zones, specs, drops=()):
    return {
        "zone_alignments": [
            {"zone_id": zone["zone_id"], "op": op, "raw_measure_n": number}
            for zone, (op, number) in zip((z for row in zones for z in row), specs, strict=True)
        ],
        "drop_raw_measures": list(drops),
    }


def test_override_validation_and_execution():
    root, sec = _page()
    measures = [_measure(sec, n) for n in (1, 2, 3)]
    zones = _systems([500, 500], [500, 500])
    specs = [("match", 1), ("dropped", None), ("merged_source", 3), ("merged_continuation", 3)]
    override = _override(zones, specs, [2])
    result = align_page(root, sec, zones, override=override)
    assert result.status == "aligned_override"
    assert apply_alignment(root, sec, zones, result.candidates[0], STEM) == 2
    assert measures[1] not in sec
    assert [m.get("facs") for m in sec.iter(f"{MEI}measure")] == ["#z0_0", "#z0_1", "#z1_0", "#z1_1"]


def test_override_rejects_missing_duplicate_invalid_and_cross_system_entries():
    _, sec = _page()
    measures = [_measure(sec, n) for n in (1, 2, 3)]
    zones = _systems([500, 500], [500, 500])
    specs = [("match", 1), ("dropped", None), ("merged_source", 3), ("merged_continuation", 3)]
    with pytest.raises(ValueError, match="unaccounted|consume"):
        validate_override(_override(zones, specs), measures, zones)
    with pytest.raises(ValueError, match="Unknown raw_measure_n"):
        validate_override(_override(zones, specs, [100]), measures, zones)
    with pytest.raises(ValueError, match="same system"):
        cross_system = [("match", 1), ("merged_source", 2), ("merged_continuation", 2), ("match", 3)]
        validate_override(_override(zones, cross_system), measures, zones)
    override = _override(zones, specs, [2])
    override["zone_alignments"].pop()
    with pytest.raises(ValueError, match="every kept zone"):
        validate_override(override, measures, zones)
    override["zone_alignments"].append(override["zone_alignments"][0])
    with pytest.raises(ValueError, match="every kept zone"):
        validate_override(override, measures, zones)


def test_stage0_cli_override_bypasses_review_after_validation(tmp_path):
    stem = "bsb00023110_00074"
    corpus = stage0_prepass.DEFAULT_CORPUS_DIR
    zones, _ = stage0_prepass.load_annotation_zones(corpus / f"{stem}_measure_annotations.xml", stem)
    systems, _ = stage0_prepass.cluster_zones_into_systems(zones)
    out = tmp_path / "stage0"
    args = ["--pages", "74", "--out", str(out), "--skip-renders", "--skip-gate"]
    manifest = out / "stage0_manifest.json"
    assert stage0_prepass.main([*args, "--no-default-alignment-overrides"]) == 0
    before = json.loads(manifest.read_text())["pages"][0]
    assert before["alignment_status"] == "needs_review"
    assert before["stage2_ready"] is False
    assert before["measure_count"] == 23
    review = json.loads(Path(before["alignment_review_json"]).read_text())
    assert len(review["candidates"]) == 2

    specs = []
    for number in range(1, 24):
        op = "merged_source" if number in (12, 15) else "match"
        specs.append((op, number))
        if number in (12, 15):
            specs.append(("merged_continuation", number))
        elif number == 6:
            specs.append(("dropped", None))
    override_path = tmp_path / "override.json"
    override_path.write_text(json.dumps({stem: _override(systems, specs)}))
    assert stage0_prepass.main([*args, "--no-default-alignment-overrides", "--alignment-override", str(override_path)]) == 0
    after = json.loads(manifest.read_text())["pages"][0]
    assert after["alignment_status"] == "aligned_override"
    assert after["stage2_ready"] is True
    assert after["measure_count"] == 26
    assert after["placeholder_count"] == 3

    assert stage0_prepass.main(args) == 0
    tracked = json.loads(manifest.read_text())["pages"][0]
    assert tracked["alignment_status"] == "aligned_override"
    assert tracked["stage2_ready"] is True


def test_needs_review_strips_untrusted_raw_measure_facs(tmp_path):
    """Opus review guard: needs_review pages from prefix-zipped facs_zones must not leak stale @facs."""
    manifest = stage0_prepass.run_stage0_on_pages(
        [84], out_dir=tmp_path / "stage0_84", render_crops=False, run_gate=False, alignment_overrides={},
    )
    p84 = manifest["pages"][0]
    assert p84["alignment_status"] == "needs_review"
    assert p84["stage2_ready"] is False
    rt = ET.parse(p84["stage0_mei"]).getroot()
    assert all(m.get("facs") is None for m in rt.findall(f".//{MEI}measure"))


def test_facsimile_iiif_injection_and_zone_bounds(tmp_path):
    root, sec = _page()
    measure = _measure(sec, 1)
    sec.insert(0, ET.Element(f"{MEI}pb", {"n": "1", "facs": f"#surface_{STEM}"}))
    zones = _systems([600])
    measure.set("facs", "#z0_0")
    annotation = ET.Element(f"{MEI}surface", {"lrx": "599", "lry": "49"})
    ET.SubElement(annotation, f"{MEI}graphic", {"width": "600", "height": "50"})
    normalize_facsimile(root, annotation, zones, STEM, 180)
    music = root.find(f"{MEI}music")
    assert [child.tag for child in music] == [f"{MEI}facsimile", f"{MEI}body"]
    surface = music.find(f".//{MEI}surface")
    graphic = surface.find(f"{MEI}graphic")
    assert graphic.get("target") == f"https://api.digitale-sammlungen.de/iiif/image/v2/{STEM}/full/600,/0/default.jpg"
    assert graphic.get("mimetype") == "image/jpeg"
    assert (surface.get("lrx"), surface.get("lry")) == ("600", "50")
    assert surface.get("corresp").endswith("/canvas/180")

    profile = json.loads((ROOT / "validation/profile.json").read_text())
    work = {
        "file": "page.mei", "key": "page", "staff_roles": {"1": "organ_upper"},
        "primary_canvas_prefix": "https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/",
    }
    path = tmp_path / work["file"]
    ET.ElementTree(root).write(path)
    checks = {r["check"] for r in edition_rows(work, root_dir=tmp_path, profile=profile, manifest={}, mode="draft")}
    assert not ({"ddt.zone_bounds", "ddt.unused_measure_zone", "ddt.measure_page"} & checks)


@pytest.fixture
def aligned_page(tmp_path):
    return stage0_prepass.run_stage0_on_pages(
        [180], out_dir=tmp_path, render_crops=False, run_gate=False,
    )["pages"][0]


def test_gate_and_assembly_block_placeholders(aligned_page, tmp_path):
    path = Path(aligned_page["stage0_mei"])
    gate_json = tmp_path / "gate.json"
    assert gate_check.main([str(path), "--json-out", str(gate_json)]) == 1
    gate = json.loads(gate_json.read_text())
    assert gate["stages"]["omr_placeholders"]["status"] == "failed"
    failures = [r for r in gate["blocking_errors"] if r["check"] == "unresolved_omr_placeholder"]
    assert {r["measure_n"] for r in failures} == {"6", "21"}
    assert all(r["measure_id"] and r["stage"] == "placeholders" and r["severity"] == "error" for r in failures)
    allowed = run_deterministic_gate(path, allow_placeholders=True)
    assert allowed["passed"]
    assert sum(r["check"] == "omr_placeholder_pending_stage2" for r in allowed["warnings"]) == 2

    (tmp_path / f"{STEM}_stage3.mei").write_bytes(path.read_bytes())
    with pytest.raises(ValueError, match="unresolved OMR placeholder"):
        assemble_work(
            work_key="test", title="Test", catalogue="SSWV 0", pages=[180],
            stage3_dir=tmp_path, out_path=tmp_path / "test.mei",
        )


@pytest.mark.parametrize("op", [
    {"op": "replace_measure_dsl", "staff_dsl": {"1": ["mRest"]}},
    {"op": "replace_layer_dsl", "dsl": "mRest", "staff_n": "1", "layer_n": "1"},
    {"op": "replace_with_mrest", "staff_n": "1"},
])
@pytest.mark.parametrize("kind", ["omr-placeholder", "original-type"])
def test_notation_patch_clears_only_omr_placeholder_type(op, kind):
    root, sec = _page()
    measure = _measure(sec, 1, type=kind)
    patched, _ = apply_patch_ops(root, [{**op, "measure_id": measure.get(XML_ID)}])
    actual = patched.find(f".//{MEI}measure").get("type")
    assert actual == (None if kind == "omr-placeholder" else kind)


def test_stage2_both_entry_points_fail_before_consuming_edits(tmp_path, monkeypatch):
    manifest = {"pages": [{"bsb_image_number": 74, "alignment_needs_review": True}]}
    (tmp_path / "stage0_manifest.json").write_text(json.dumps(manifest))
    out = tmp_path / "unused"
    monkeypatch.setattr(sys, "argv", [
        "stage2_apply_and_gate.py", "--page", "74", "--stage0-dir", str(tmp_path),
        "--base-mei", "missing.mei", "--system-edits-json", "missing.json",
        "--out-mei", str(out / "p74.mei"), "--out-dir", str(out),
    ])
    with pytest.raises(SystemExit, match="needs alignment review"):
        stage2_apply_and_gate.main()
    with pytest.raises(RuntimeError, match="needs alignment review"):
        workflow = ROOT / "scripts/workflows/stage2_page_repair.py"
        code = compile(workflow.read_text(), str(workflow), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        asyncio.run(eval(code, {
            "WORKSPACES": [str(tmp_path)], "args": {"page": 74, "stage0_dir": ".", "out_dir": str(out)},
        }))
    assert not out.exists()


def test_stage2_residuals_follow_zone_measure_ids_and_flag_both_pair_directions(tmp_path):
    root, sec = _page()
    first = _measure(sec, 1, ("1", "1"))
    second = _measure(sec, 2, ("1",), type="omr-placeholder")
    path = tmp_path / "page.mei"
    zones = [[{"measure_id": "m2", "omr_merged_continuation": True, "paired_measure_id": "m1"}],
             [{"measure_id": "m1", "omr_merged_source": True, "paired_measure_id": "m2"}]]
    ET.ElementTree(root).write(path)
    issues = stage2_apply_and_gate._scan_residual_artifacts(path, zones)
    assert [r["kind"] for r in issues[1]] == ["unresolved_placeholder"]
    assert 2 not in issues
    second.attrib.pop("type")
    ET.ElementTree(root).write(path)
    issues = stage2_apply_and_gate._scan_residual_artifacts(path, zones)
    assert issues[2][0]["kind"] == "merged_pair_imbalance"
    first.find(f".//{MEI}layer").remove(first.findall(f".//{MEI}note")[-1])
    second.find(f".//{MEI}note").set("dur", "breve")
    ET.ElementTree(root).write(path)
    issues = stage2_apply_and_gate._scan_residual_artifacts(path, zones, rewritten_ids={"m1"})
    assert issues[1][0]["kind"] == "merged_pair_imbalance"


def test_review_badges_and_unmapped_bar_ids_are_distinct(aligned_page, tmp_path):
    bundles = json.loads(Path(aligned_page["bundles_json"]).read_text())
    first_system = bundles[0]
    assert first_system["measures"][-1]["is_placeholder"]
    assert first_system["measures"][-1]["omr_dropped"]
    for digest in first_system["measures"][:2]:
        digest["measure_id"] = ""
    review = build_3pane_review_html(
        title="Review", bsb_stem=STEM, printed_page=160, bundles=bundles,
        raw_crops={}, edited_crops={}, raw_dsl_by_measure={}, gate_report={}, out_html=tmp_path / "review.html",
    ).read_text()
    assert 'data-bar-id="unmapped-s1-b1"' in review
    assert 'data-bar-id="unmapped-s1-b2"' in review
    assert 'data-bar-id=""' not in review
    assert "OMR placeholder" in review and "Dropped in OMR" in review
    assert "No raw OMR transcription" in review


def test_render_extracts_placeholder_measure_with_multi_token_svg_class(aligned_page, tmp_path):
    """Verovio emits class='measure omr-placeholder'; layout boxes and crops must include it."""
    from ai_editorial_loop.render import extract_svg_layout_boxes, render_mei_page_and_crops

    mei_path = Path(aligned_page["stage0_mei"])
    crops = render_mei_page_and_crops(mei_path, tmp_path / "renders", prefix="p180", render_measures=True)
    svg_text = (tmp_path / "renders" / "p180_p01.svg").read_text(encoding="utf-8")
    layout = extract_svg_layout_boxes(svg_text)
    assert len(layout["systems"][0]["measures"]) == 6
    assert len(layout["systems"][3]["measures"]) == 6
    ph_ids = [
        z["measure_id"]
        for sys_group in aligned_page["zone_systems"]
        for z in sys_group
        if z.get("omr_dropped")
    ]
    assert len(ph_ids) == 2
    for pid in ph_ids:
        assert pid in crops["measure_pngs"]
        assert Path(crops["measure_pngs"][pid]).is_file()


def test_override_allow_drop_closing_barlines_flag():
    """Dropping a raw measure with right='dbl' fails by default unless allow_drop_closing_barlines is set."""
    root, sec = _page()
    _measure(sec, 1, right="dbl")
    _measure(sec, 2)
    zones = _systems([500])
    override = _override(zones, [("match", 2)], drops=[1])
    with pytest.raises(ValueError, match="end or double barline"):
        validate_override(override, sec.findall(f"{MEI}measure"), zones)
    override["allow_drop_closing_barlines"] = True
    steps = validate_override(override, sec.findall(f"{MEI}measure"), zones)
    assert [(s.op, s.raw_index, s.zone_index) for s in steps] == [("phantom", 0, 0), ("match", 1, 0)]
