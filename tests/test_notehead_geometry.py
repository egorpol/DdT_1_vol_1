"""Unit and Band 1 regression tests for classical CV notehead-position verification."""
from __future__ import annotations

import copy
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from ai_editorial_loop import notehead_geometry as ng
from ai_editorial_loop import patch_ops, review_3pane
from ai_editorial_loop import stage2_workflow_common as s2c
from ai_editorial_loop.dsl import MEI, XML_ID

IMG_DIR = ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img"
RUNS_DIR = ROOT / "validation" / "runs"
HAS_BAND1_SCANS = (IMG_DIR / "bsb00023110_00163.jpg").is_file() and (
    RUNS_DIR / "part2_11_allemande_also_gehts" / "stage3" / "bsb00023110_00163_stage3.mei"
).is_file()


# ---------------------------------------------------------------------------
# Synthetic scan & MEI builder (runs in CI without external BSB scans)
# ---------------------------------------------------------------------------

def _stamp_template(canvas_bw: np.ndarray, tpl: np.ndarray, cx: int, cy: int) -> None:
    th, tw = tpl.shape
    hh, hw = th // 2, tw // 2
    H, W = canvas_bw.shape
    y0, y1 = max(0, cy - hh), min(H, cy + hh + 1)
    x0, x1 = max(0, cx - hw), min(W, cx + hw + 1)
    ty0, tx0 = y0 - (cy - hh), x0 - (cx - hw)
    patch = tpl[ty0:ty0 + (y1 - y0), tx0:tx0 + (x1 - x0)] > 0.45
    canvas_bw[y0:y1, x0:x1] |= patch


def _stamp_breve(canvas_bw: np.ndarray, cx: int, cy: int, staff_space: float = 18.4) -> None:
    """Stamp a classic 1892 hollow breve (two thick horizontal bars >= 32 px + double vertical sides)."""
    H, W = canvas_bw.shape
    half_w = 18  # 37 px wide
    half_h = int(round(0.45 * staff_space))
    # Top and bottom thick horizontal rims (6 px thick)
    for dy in range(-half_h - 3, -half_h + 3):
        if 0 <= cy + dy < H:
            canvas_bw[cy + dy, max(0, cx - half_w):min(W, cx + half_w + 1)] = True
    for dy in range(half_h - 2, half_h + 4):
        if 0 <= cy + dy < H:
            canvas_bw[cy + dy, max(0, cx - half_w):min(W, cx + half_w + 1)] = True
    # Left & right vertical bars
    for dx in (-half_w, -half_w + 1, half_w - 1, half_w):
        if 0 <= cx + dx < W:
            canvas_bw[max(0, cy - half_h - 5):min(H, cy + half_h + 6), cx + dx] = True


def _make_synthetic_page(
    tmp_path: Path,
    *,
    tilt_px: float = 4.0,
) -> tuple[Path, list[list[dict]], Path, ng.NoteheadTemplates]:
    """Create a synthetic 2-staff, 2-bar scan (with slight warp) and matching MEI."""
    tpl = ng.get_default_templates()
    d = tpl.staff_space_px
    W, H = 960, 620
    bw = np.zeros((H, W), dtype=bool)

    s1_y0_left = 180.0
    s2_y0_left = 360.0

    def line_y(y0_l: float, k: int, x: float) -> float:
        return y0_l + tilt_px * (x / W) + k * d

    # Draw 5 lines (3 px thick) for both staves across x in [40..920]
    xs = np.arange(40, 920)
    for y0_l in (s1_y0_left, s2_y0_left):
        for k in range(5):
            yc = np.round(y0_l + tilt_px * (xs / W) + k * d).astype(np.int32)
            for dy in (-1, 0, 1):
                bw[yc + dy, xs] = True

    def pos_y(y0_l: float, pos: float, x: float) -> int:
        return int(round(y0_l + tilt_px * (x / W) + (8.0 - pos) * 0.5 * d))

    # Measure 1 (x in 80..480): G2 staff 1: g4(2,4), b4(4,4), d5(6,2); F4 staff 2: c3(3,2), e3(5,2)
    # Also draw a ledger line note c4 (-2) at x=420 on staff 1? Keep clean inside+ledger!
    # Measure 1 onsets: t=0 (x=150), t=1 (x=240), t=2 (x=340)
    _stamp_template(bw, tpl.filled, 150, pos_y(s1_y0_left, 2.0, 150))  # g4 quarter
    _stamp_template(bw, tpl.half,   150, pos_y(s2_y0_left, 3.0, 150))  # c3 half
    _stamp_template(bw, tpl.filled, 240, pos_y(s1_y0_left, 4.0, 240))  # b4 quarter
    _stamp_template(bw, tpl.half,   340, pos_y(s1_y0_left, 6.0, 340))  # d5 half
    _stamp_template(bw, tpl.half,   340, pos_y(s2_y0_left, 5.0, 340))  # e3 half

    # Measure 2 (x in 500..880): G2 staff 1: c4 (-2, whole on lower ledger line) + stem/ledger line;
    # F4 staff 2: d3 (4, breve)
    lx = 660
    ly_c4 = pos_y(s1_y0_left, -2.0, lx)
    bw[ly_c4 - 1:ly_c4 + 2, lx - 24:lx + 25] = True  # ledger line
    _stamp_template(bw, tpl.whole, lx, ly_c4)
    _stamp_breve(bw, lx, pos_y(s2_y0_left, 4.0, lx), staff_space=d)

    # Convert bw (True=black) to 8-bit grayscale PNG
    gray = np.where(bw, 20, 245).astype(np.uint8)
    scan_path = tmp_path / "synth_page.png"
    Image.fromarray(gray, mode="L").save(scan_path)

    zone_systems = [[
        {"zone_id": "z1", "measure_id": "m1", "measure_n": "1", "ulx": 80, "uly": 140, "lrx": 480, "lry": 470},
        {"zone_id": "z2", "measure_id": "m2", "measure_n": "2", "ulx": 500, "uly": 140, "lrx": 880, "lry": 470},
    ]]

    mei_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1">
  <meiHead><fileDesc><titleStmt><title>Synthetic</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile>
      <surface xml:id="surf1" ulx="0" uly="0" lrx="{W}" lry="{H}">
        <graphic target="{scan_path.name}" width="{W}" height="{H}"/>
        <zone xml:id="z1" type="measure" ulx="80" uly="140" lrx="480" lry="470"/>
        <zone xml:id="z2" type="measure" ulx="500" uly="140" lrx="880" lry="470"/>
      </surface>
    </facsimile>
    <body>
      <mdiv><score>
        <scoreDef>
          <staffGrp>
            <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="4"/>
            <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="4"/>
          </staffGrp>
        </scoreDef>
        <section>
          <pb n="1" facs="#surf1"/>
          <measure xml:id="m1" n="1" facs="#z1">
            <staff n="1"><layer n="1">
              <note xml:id="n1" pname="g" oct="4" dur="4"/>
              <note xml:id="n2" pname="b" oct="4" dur="4"/>
              <note xml:id="n3" pname="d" oct="5" dur="2"/>
            </layer></staff>
            <staff n="2"><layer n="1">
              <note xml:id="n4" pname="c" oct="3" dur="2"/>
              <note xml:id="n5" pname="e" oct="3" dur="2"/>
            </layer></staff>
          </measure>
          <measure xml:id="m2" n="2" facs="#z2">
            <staff n="1"><layer n="1">
              <note xml:id="n6" pname="c" oct="4" dur="1"/>
            </layer></staff>
            <staff n="2"><layer n="1">
              <note xml:id="n7" pname="d" oct="3" dur="breve"/>
            </layer></staff>
          </measure>
        </section>
      </score></mdiv>
    </body>
  </music>
</mei>
"""
    mei_path = tmp_path / "synth.mei"
    mei_path.write_text(mei_xml, encoding="utf-8")
    return scan_path, zone_systems, mei_path, tpl


# ---------------------------------------------------------------------------
# Pure unit tests
# ---------------------------------------------------------------------------

def test_pitch_to_staff_pos_and_labels_all_clefs():
    # G2: L1=e4(0), L2=g4(2), L5=f5(8), lower ledger c4(-2), upper ledger a5(10)
    assert ng.pitch_to_staff_pos("e", 4, "G", 2) == 0.0
    assert ng.pitch_to_staff_pos("g", 4, "G", 2) == 2.0
    assert ng.pitch_to_staff_pos("f", 5, "G", 2) == 8.0
    assert ng.pitch_to_staff_pos("c", 4, "G", 2) == -2.0
    assert ng.staff_pos_to_pitch_label(2, "G", 2) == "g4"

    # F4: L1=g2(0), S2=c3(3), L4=f3(6), L5=a3(8)
    assert ng.pitch_to_staff_pos("g", 2, "F", 4) == 0.0
    assert ng.pitch_to_staff_pos("c", 3, "F", 4) == 3.0
    assert ng.pitch_to_staff_pos("a", 3, "F", 4) == 8.0
    assert ng.staff_pos_to_pitch_label(3, "F", 4) == "c3"

    # C1, C3, C4
    assert ng.pitch_to_staff_pos("c", 4, "C", 1) == 0.0
    assert ng.pitch_to_staff_pos("c", 4, "C", 3) == 4.0
    assert ng.pitch_to_staff_pos("d", 4, "C", 3) == 5.0
    assert ng.pitch_to_staff_pos("c", 4, "C", 4) == 6.0
    assert ng.staff_pos_to_pitch_label(4, "C", 3) == "c4"


def test_vertical_run_lengths_exact():
    bw = np.array(
        [
            [1, 0, 1, 1],
            [1, 1, 0, 1],
            [1, 1, 0, 1],
            [0, 0, 1, 1],
        ],
        dtype=bool,
    )
    vrl = ng.vertical_run_lengths(bw)
    expected = np.array(
        [
            [3, 0, 1, 4],
            [3, 2, 0, 4],
            [3, 2, 0, 4],
            [0, 0, 1, 4],
        ],
        dtype=np.int16,
    )
    assert np.array_equal(vrl, expected)


def test_synthetic_warped_page_scoring_planted_shifts_and_judge_edit(tmp_path):
    ng.clear_page_cache()
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=4.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)
    # Verify cache hit returns identical object
    page_cached = ng.load_page(scan_path, zone_systems, templates=tpl)
    assert page_cached is page
    assert len(page.systems) == 1
    assert len(page.systems[0].staves) == 2

    # Clean score should pass all ordinary notes + ledger whole + breve
    scored = ng.score_notes(mei_path, page)
    assert scored.flagged_measures == []
    assert scored.by_measure_id["m1"].min_score >= 0.75
    assert scored.by_measure_id["m2"].breve_flagged is False
    assert scored.by_measure_id["m2"].ordinary_flagged is False

    # Plant a 2-step pitch error on m1 (g4 -> e4): score_notes flags it and judge_edit holds the bad edit
    orig_root = ET.parse(mei_path).getroot()
    bad_root = copy.deepcopy(orig_root)
    for n in bad_root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n1":
            n.set("pname", "e")
    bad_scored = ng.score_notes(bad_root, page, measure_ids={"m1"})
    assert bad_scored.by_measure_id["m1"].flagged is True

    j_bad = ng.judge_edit(orig_root, bad_root, page)
    assert j_bad.decision == "hold"

    # Correcting the shifted note back to g4 is accepted
    j_fix = ng.judge_edit(bad_root, orig_root, page)
    assert j_fix.decision == "accept"
    assert j_fix.reason == "improved_and_supported"

    # No-pitch change (adding an attribute like stem.dir) is accepted immediately
    nopitch_root = copy.deepcopy(orig_root)
    for n in nopitch_root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n1":
            n.set("stem.dir", "up")
    j_noop = ng.judge_edit(orig_root, nopitch_root, page)
    assert j_noop.decision == "accept"
    assert j_noop.reason == "no_pitch_change"

    # Fixing 1 note in a bar that still has another wrong note (n2 shifted b4 -> g4) MUST be held
    two_wrong = copy.deepcopy(bad_root)
    one_wrong = copy.deepcopy(orig_root)
    for root_x in (two_wrong, one_wrong):
        for n in root_x.iter(f"{MEI}note"):
            if n.get(XML_ID) == "n2":
                n.set("pname", "g")
    j_partial = ng.judge_edit(two_wrong, one_wrong, page)
    assert j_partial.decision == "hold"

    # Plant a breve shift on m2 (d3 -> f3): flagged & held!
    bad_breve = copy.deepcopy(orig_root)
    for n in bad_breve.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n7":
            n.set("pname", "f")
    br_scored = ng.score_notes(bad_breve, page, measure_ids={"m2"})
    assert br_scored.by_measure_id["m2"].breve_flagged is True
    assert ng.judge_edit(orig_root, bad_breve, page).decision == "hold"
    assert ng.judge_edit(bad_breve, orig_root, page).decision == "accept"


def test_unison_collapse_held_and_pure_note_add_delete_and_cross_layer_unison(tmp_path):
    """Verify 1-to-1 same-layer head conservation, genuine cross-layer unisons, and add/delete edits."""
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=1.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)
    orig_root = ET.parse(mei_path).getroot()

    # 1. Unison collapse in same layer (chord [g4, c5] -> [g4, g4] when only g4 is printed) MUST be held
    chord_before = copy.deepcopy(orig_root)
    chord_after = copy.deepcopy(orig_root)
    for root_x, second_pitch in ((chord_before, ("c", "5")), (chord_after, ("g", "4"))):
        st1 = root_x.find(f".//{MEI}measure[@{XML_ID}='m1']/{MEI}staff[@n='1']/{MEI}layer[@n='1']")
        n1 = st1.find(f"{MEI}note[@{XML_ID}='n1']")
        idx = list(st1).index(n1)
        st1.remove(n1)
        ch = ET.Element(f"{MEI}chord", {XML_ID: "ch1", "dur": "4"})
        ch.append(ET.Element(f"{MEI}note", {XML_ID: "n1a", "pname": "g", "oct": "4"}))
        ch.append(ET.Element(f"{MEI}note", {XML_ID: "n1b", "pname": second_pitch[0], "oct": second_pitch[1]}))
        st1.insert(idx, ch)
    j_unison_collapse = ng.judge_edit(chord_before, chord_after, page)
    assert j_unison_collapse.decision == "hold"

    # 2. Genuine cross-layer unison (layer 1 g4 + layer 2 g4 sharing one printed head) IS supported
    cross_layer = copy.deepcopy(orig_root)
    st1_parent = cross_layer.find(f".//{MEI}measure[@{XML_ID}='m1']/{MEI}staff[@n='1']")
    l2 = ET.SubElement(st1_parent, f"{MEI}layer", {"n": "2"})
    ET.SubElement(l2, f"{MEI}note", {XML_ID: "n1_l2", "pname": "g", "oct": "4", "dur": "4"})
    res_cl = ng.score_notes(cross_layer, page, measure_ids={"m1"})
    assert res_cl.by_measure_id["m1"].flagged is False

    # 3. Pure note addition (restoring missing printed n2 from a rest) MUST be accepted
    missing_n2 = copy.deepcopy(orig_root)
    l1 = missing_n2.find(f".//{MEI}measure[@{XML_ID}='m1']/{MEI}staff[@n='1']/{MEI}layer[@n='1']")
    n2 = l1.find(f"{MEI}note[@{XML_ID}='n2']")
    idx2 = list(l1).index(n2)
    l1.remove(n2)
    l1.insert(idx2, ET.Element(f"{MEI}rest", {XML_ID: "r2", "dur": "4"}))
    j_add = ng.judge_edit(missing_n2, orig_root, page)
    assert j_add.decision == "accept"
    # Deleting a genuinely printed note MUST be held
    j_del_real = ng.judge_edit(orig_root, missing_n2, page)
    assert j_del_real.decision == "hold"

    # 4. Pure deletion of an invented note (chord_before had nonexistent c5 -> deleting c5 back to orig_root) MUST be accepted
    j_del_bogus = ng.judge_edit(chord_before, orig_root, page)
    assert j_del_bogus.decision == "accept"


def test_advisory_stage2_check_failure_is_nonfatal_and_decisions_do_not_leak_across_units(tmp_path):
    # 1. Non-fatal advisory failure on missing/broken subprocess
    img_dir = tmp_path / "01_scheidt_tabulatura_nova_bsb00023110" / "img"
    img_dir.mkdir(parents=True)
    (img_dir / "bsb00023110_00025.jpg").write_bytes(b"not-a-jpeg")
    s0 = tmp_path / "stage0"
    s0.mkdir()
    (s0 / "stage0_manifest.json").write_text("{}", encoding="utf-8")
    out = s2c.run_post_stage2_position_check(
        root=tmp_path,
        python_bin=sys.executable,
        stage0_dir=s0,
        out_dir=tmp_path / "stage2",
        bsb_stem="bsb00023110_00025",
        unit_stem="bsb00023110_00025",
        mei_path=tmp_path / "missing.mei",
    )
    assert out is not None
    assert "error" in out
    assert out["flagged_measure_count"] == 0

    # 2. Unit-scoped decision for unit_A must NOT resolve the same measure_id in unit_B
    s2_dir = tmp_path / "s2_units"
    s3_dir = tmp_path / "s3_units"
    s2_dir.mkdir()
    s3_dir.mkdir()
    for uid in ("unit_A", "unit_B"):
        (s2_dir / f"{uid}_position_flags.json").write_text(
            json.dumps({"measures": [{"measure_id": "m1", "measure_n": "1", "system": 1, "flagged": True, "min_score": 0.2, "flagged_note_count": 1}]}),
            encoding="utf-8",
        )
    dec_path = s3_dir / "position_decisions.json"
    dec_path.write_text(
        json.dumps({"decisions": [{"unit_id": "unit_A", "measure_id": "m1", "decision": "verified_print"}]}),
        encoding="utf-8",
    )
    chk = ng.check_unresolved_position_flags(stage2_dir=s2_dir, stage3_dir=s3_dir, decisions_path=dec_path)
    assert chk["passed"] is False
    assert chk["resolved_count"] == 1
    assert chk["unresolved_flag_count"] == 1
    assert chk["unresolved_flags"][0]["unit_id"] == "unit_B"


def test_apply_review_exports_position_gate_cli_exit_code_on_hold(tmp_path):
    """--skip-gate --position-gate must exit nonzero and leave output uncommitted on a held pitch edit."""
    import apply_review_exports

    scan_path, _, mei_path, _ = _make_synthetic_page(tmp_path, tilt_px=1.0)
    out_mei = tmp_path / "out.mei"
    holds_path = tmp_path / "position_holds.json"
    # Propose a wrong pitch edit via Workbench measure_mei_edits (g4 -> e4)
    bad_m1 = (
        '<measure xmlns="http://www.music-encoding.org/ns/mei" xml:id="m1" n="1" facs="#z1">'
        '<staff n="1"><layer n="1">'
        '<note xml:id="n1" pname="e" oct="4" dur="4"/>'
        '<note xml:id="n2" pname="b" oct="4" dur="4"/>'
        '<note xml:id="n3" pname="d" oct="5" dur="2"/>'
        '</layer></staff>'
        '<staff n="2"><layer n="1">'
        '<note xml:id="n4" pname="c" oct="3" dur="2"/>'
        '<note xml:id="n5" pname="e" oct="3" dur="2"/>'
        '</layer></staff></measure>'
    )
    rev_json = tmp_path / "review.json"
    rev_json.write_text(
        json.dumps({"meta": {"surface_id": "surf1"}, "measure_mei_edits": {"m1": bad_m1}}),
        encoding="utf-8",
    )
    rc = apply_review_exports.main([
        "--review-json", str(rev_json),
        "--mei", str(mei_path),
        "--out", str(out_mei),
        "--skip-gate",
        "--skip-accid-ges",
        "--position-gate",
        "--scan", str(scan_path),
        "--holds-out", str(holds_path),
    ])
    assert rc == 1
    assert not out_mei.exists()
    assert holds_path.is_file()


def test_patch_ops_position_gate_partial_hold_writes_position_holds_json(tmp_path):
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=2.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)

    # Start with m2 breve wrong (f3 instead of d3), m1 clean (g4).
    # Propose 2 ops: (1) WRONG pitch edit on m1 (g4 -> e4), (2) GOOD pitch fix on m2 (f3 -> d3).
    root = ET.parse(mei_path).getroot()
    for n in root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n7":
            n.set("pname", "f")
    before_path = tmp_path / "before.mei"
    before_path.write_text(patch_ops.serialize_mei_with_pis(root), encoding="utf-8")

    out_path = tmp_path / "stage3" / "after.mei"
    holds_path = tmp_path / "stage3" / "position_holds.json"
    ops = [
        {"op": "set_pitch", "note_id": "n1", "pname": "e", "oct": 4},  # BAD: m1
        {"op": "set_pitch", "note_id": "n7", "pname": "d", "oct": 3},  # GOOD: m2
    ]
    report = patch_ops.apply_patch_file(
        before_path,
        ops,
        mei_out=out_path,
        strip_ppq=False,
        regen_accid_ges=False,
        position_gate=True,
        position_page=page,
        position_holds_path=holds_path,
        position_source="stage3",
    )
    assert report["position_gate"]["decision"] == "partial_hold"
    assert report["position_gate"]["held_measure_ids"] == ["m1"]
    assert report["ops_applied"] == 1
    assert holds_path.is_file()

    holds = json.loads(holds_path.read_text(encoding="utf-8"))
    assert holds["hold_count"] == 1
    assert holds["holds"][0]["measure_id"] == "m1"
    assert holds["holds"][0]["source"] == "stage3"
    assert len(holds["holds"][0]["ops"]) == 1

    # Verify out_path kept m1 untouched (g4) and applied m2 fix (d3)
    out_root = ET.parse(out_path).getroot()
    pitches = {n.get(XML_ID): n.get("pname") for n in out_root.iter(f"{MEI}note")}
    assert pitches["n1"] == "g"
    assert pitches["n7"] == "d"


def test_post_stage2_position_flags_are_advisory_never_retry(tmp_path):
    from test_pipeline_optimizations import write_stage2_round

    unit = "bsb00023110_00025"
    stage0 = tmp_path / "input.mei"
    stage0.write_bytes(b"<mei/>")
    mei, last_summary = write_stage2_round(tmp_path, tmp_path, unit, stage0, stage0.read_bytes())
    flags = tmp_path / "p01_position_flags.json"
    flags.write_text("{}", encoding="utf-8")
    pos_chk = {
        "flags_json": str(flags),
        "threshold": 0.70,
        "breve_threshold": 0.50,
        "total_measures": 20,
        "flagged_measure_count": 2,
        "flagged_measure_ids": ["m3", "m9"],
    }
    rep = s2c.finalize_page_stage2(
        tmp_path,
        bsb_stem=unit,
        unit_stem=unit,
        stage0_mei=stage0,
        model="test",
        root=tmp_path,
        page_num=25,
        current_mei=mei,
        history=[last_summary],
        last_summary=last_summary,
        active_systems=[],
        noop_stopped_systems=set(),
        position_check=pos_chk,
    )
    assert rep["converged"] is True
    assert rep["stopped_reason"] == "clean"
    assert rep["position_check"]["flagged_measure_count"] == 2
    compact = s2c.compact_page_outcome(rep)
    assert compact["position_flagged_count"] == 2
    assert compact["position_flagged_ids"] == ["m3", "m9"]
    assert compact["remaining_retry_systems"] == []


def test_publish_work_unresolved_position_flags_and_decisions(tmp_path):
    s2_dir = tmp_path / "stage2"
    s3_dir = tmp_path / "stage3"
    s2_dir.mkdir()
    s3_dir.mkdir()

    (s2_dir / "bsb00023110_00025_position_flags.json").write_text(
        json.dumps({
            "measures": [
                {"measure_id": "m1", "measure_n": "1", "system": 1, "flagged": True, "min_score": 0.31, "flagged_note_count": 1},
                {"measure_id": "m2", "measure_n": "2", "system": 1, "flagged": False, "min_score": 0.92, "flagged_note_count": 0},
            ]
        }),
        encoding="utf-8",
    )
    ng.append_position_holds(
        s3_dir / "position_holds.json",
        [{"source": "stage3", "mei_in": "bsb00023110_00025_stage2.mei", "measure_id": "m3", "measure_n": "3", "reason": "bad pitch"}],
    )

    # Unresolved -> fails closed
    chk1 = ng.check_unresolved_position_flags(stage2_dir=s2_dir, stage3_dir=s3_dir)
    assert chk1["passed"] is False
    assert chk1["unresolved_flag_count"] == 1
    assert chk1["unresolved_hold_count"] == 1

    # Resolve m1 and m3 via position_decisions.json -> passes!
    dec_path = s3_dir / "position_decisions.json"
    dec_path.write_text(
        json.dumps({
            "decisions": [
                {"unit_id": "bsb00023110_00025", "measure_id": "m1", "decision": "verified_print", "reviewer": "editor"},
                {"unit_id": "bsb00023110_00025", "measure_id": "m3", "decision": "keep", "reviewer": "editor"},
            ]
        }),
        encoding="utf-8",
    )
    chk2 = ng.check_unresolved_position_flags(stage2_dir=s2_dir, stage3_dir=s3_dir, decisions_path=dec_path)
    assert chk2["passed"] is True
    assert chk2["resolved_count"] == 2

    # Verify publish_work blocks when unresolved flags exist (without touching manifests)
    import publish_work
    (s3_dir / "bsb00023110_00025_stage3.mei").write_text("<mei/>", encoding="utf-8")
    dec_path.unlink()
    spec = {
        "work_key": "part1_99_test",
        "work_id": "part1_99",
        "label": "Test",
        "title": "Test",
        "catalogue": "SSWV 999",
        "pages": [25],
        "stage3_dir": str(s3_dir),
    }
    with pytest.raises(RuntimeError, match="Position gate FAILED"):
        publish_work.publish_work(
            spec,
            root=tmp_path,
            skip_page_rest_fix=True,
            skip_assemble=False,
            skip_work_rest_fix=True,
            skip_gate=True,
            skip_manifests=True,
            skip_reports=True,
            skip_site=True,
        )


def test_review_workbench_html_embeds_position_data_and_staff_ruler(tmp_path):
    scan_path, zone_systems, mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=1.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)
    # Shift n1 so m1 is flagged
    bad_root = ET.parse(mei_path).getroot()
    for n in bad_root.iter(f"{MEI}note"):
        if n.get(XML_ID) == "n1":
            n.set("pname", "e")
    bad_mei = tmp_path / "bad.mei"
    bad_mei.write_text(patch_ops.serialize_mei_with_pis(bad_root), encoding="utf-8")
    pos_res = ng.score_notes(bad_mei, page)
    pos_data = ng.build_workbench_position_data(bad_mei, page, pos_res)
    assert pos_data["flagged_measure_count"] == 1
    assert "1" in pos_data["rulers_by_system"]

    # Build minimal bundle & facs_crops
    from ai_editorial_loop.render import crop_facsimile_systems_and_measures
    facs_crops = crop_facsimile_systems_and_measures(scan_path, zone_systems, tmp_path / "crops")
    bundles = [{
        "system": 1,
        "measure_count": 2,
        "findings_count": 0,
        "incoming_state": {"meter": {"count": "4", "unit": "4"}, "clefs": {"1": "G2", "2": "F4"}, "key_sig": "0"},
        "crops": {"facs_system_png": facs_crops["systems"][0]["png"]},
        "measures": [
            {
                "measure_id": "m1", "measure_n": "1", "system_measure_index": 1,
                "crops": {"facs_measure_png": facs_crops["measure_pngs"]["m1"]},
                "findings": [], "dsl": {}, "layer_fills": {},
            },
            {
                "measure_id": "m2", "measure_n": "2", "system_measure_index": 2,
                "crops": {"facs_measure_png": facs_crops["measure_pngs"]["m2"]},
                "findings": [], "dsl": {}, "layer_fills": {},
            },
        ],
    }]
    out_html = tmp_path / "review.html"
    review_3pane.build_3pane_review_html(
        title="Test Ruler",
        bsb_stem="synth_page",
        printed_page=1,
        bundles=bundles,
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure={},
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=out_html,
        edited_mei_path=bad_mei,
        facs_crops=facs_crops,
        position_data=pos_data,
    )
    html_txt = out_html.read_text(encoding="utf-8")
    assert 'id="review-position-data"' in html_txt
    assert 'id="toggle-sort-btn"' in html_txt
    assert 'id="toggle-ruler-btn"' in html_txt
    assert '<option value="position">Position-flagged</option>' in html_txt
    assert 'class="facs-ruler-svg"' in html_txt
    assert 'data-pos-flagged="1"' in html_txt
    assert 'data-ruler="on"' in html_txt
    assert 'data-sort="flagged"' in html_txt
    assert "badge-pos-flag" in html_txt


# ---------------------------------------------------------------------------
# Band 1 real-scan regression tests (30 Stage 3 ordinary pitch edits + breves)
# ---------------------------------------------------------------------------

BAND1_STAGE3_ORDINARY_CASES: list[tuple[str, str, str, str]] = [
    # (work_run_dir, bsb_stem, measure_id, expected_decision)
    # 24 WRONG Stage 3 ordinary pitch edits — ALL MUST BE HELD
    ("part1_02_io_son_ferito", "bsb00023110_00032", "recxnc0", "hold"),
    ("part1_03_vater_unser", "bsb00023110_00038", "m1ipro3e", "hold"),
    ("part1_03_vater_unser", "bsb00023110_00039", "w7eyp5s", "hold"),
    ("part1_03_vater_unser", "bsb00023110_00040", "f17tmwne", "hold"),
    ("part1_04_ut_re_mi_fa_sol_la", "bsb00023110_00046", "w1m7vkn6", "hold"),
    ("part1_06_passamezzo", "bsb00023110_00067", "rbj6224", "hold"),
    ("part1_06_passamezzo", "bsb00023110_00067", "ejgaoue", "hold"),
    ("part1_06_passamezzo", "bsb00023110_00067", "wp0768m", "hold"),
    ("part1_06_passamezzo", "bsb00023110_00067", "e1bq5ng7", "hold"),
    ("part1_06_passamezzo", "bsb00023110_00068", "rvce9kn", "hold"),
    ("part1_11_est_ce_mars", "bsb00023110_00086", "lnax84l", "hold"),
    ("part2_02_echo_ad_manuale_duplex", "bsb00023110_00117", "hohev2p", "hold"),
    ("part2_02_echo_ad_manuale_duplex", "bsb00023110_00117", "p1h3r6em", "hold"),
    ("part2_03_fuga", "bsb00023110_00122", "s1qyhaj2", "hold"),
    ("part2_04_herzlich_lieb", "bsb00023110_00124", "ih2m19s", "hold"),
    ("part2_04_herzlich_lieb", "bsb00023110_00125", "emh7y03", "hold"),
    ("part2_10_allemande_soll_es_sein", "bsb00023110_00158", "k1gpvm45", "hold"),
    ("part2_10_allemande_soll_es_sein", "bsb00023110_00158", "a1u0pe1s", "hold"),
    ("part2_11_allemande_also_gehts", "bsb00023110_00162", "bzc7s85", "hold"),
    ("part2_11_allemande_also_gehts", "bsb00023110_00163", "aj8xt4d", "hold"),
    ("part2_11_allemande_also_gehts", "bsb00023110_00163", "rg2twkr", "hold"),
    ("part2_11_allemande_also_gehts", "bsb00023110_00165", "s1ers1ku", "hold"),
    ("part3_02_magnificat_1_toni", "bsb00023110_00182", "ifyu04b", "hold"),
    ("part3_09_magnificat_8_toni", "bsb00023110_00206", "pxbitbd", "hold"),
    # 5 CLEAN RIGHT Stage 3 ordinary pitch edits — ALL MUST BE ACCEPTED
    ("part1_03_vater_unser", "bsb00023110_00042", "r1rqw5g6", "accept"),
    ("part1_04_ut_re_mi_fa_sol_la", "bsb00023110_00050", "mgckcww", "accept"),
    ("part1_10_ach_du_feiner_reiter", "bsb00023110_00080", "gev86ok", "accept"),
    ("part1_11_est_ce_mars", "bsb00023110_00085", "hjoqwc8", "accept"),
    ("part2_01_fuga_contraria", "bsb00023110_00113", "z95m125", "accept"),
    # 1 RIGHT edit inside a bar with 5 other wrong notes (SSWV 114 m.86) — MUST BE HELD
    ("part1_13_ich_ruf_zu_dir", "bsb00023110_00095", "z1hicyqt", "hold"),
]


@pytest.mark.skipif(not HAS_BAND1_SCANS, reason="Requires local Band 1 BSB scans and validation/runs/")
def test_band1_30_stage3_pitch_edits_regression():
    """Fixed regression suite: blocks 24/24 wrong Stage 3 edits, accepts 5/6 right and holds the 6th."""
    by_page: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for wk, stem, mid, expected in BAND1_STAGE3_ORDINARY_CASES:
        by_page.setdefault((wk, stem), []).append((mid, expected))

    failures: list[str] = []
    for (wk, stem), items in sorted(by_page.items()):
        man = json.loads((RUNS_DIR / wk / "stage0" / "stage0_manifest.json").read_text(encoding="utf-8"))
        rec = next(p for p in man["pages"] if p["bsb_stem"] == stem)
        page = ng.load_page(IMG_DIR / f"{stem}.jpg", rec["zone_systems"])
        s2 = RUNS_DIR / wk / "stage2" / f"{stem}_stage2.mei"
        s3 = RUNS_DIR / wk / "stage3" / f"{stem}_stage3.mei"
        for mid, expected in items:
            j = ng.judge_edit(s2, s3, page, measure_ids={mid})
            if j.decision != expected:
                failures.append(f"{wk} {stem} {mid}: expected {expected}, got {j.decision} ({j.reason})")
    assert failures == [], "Band 1 Stage 3 pitch-edit regression failures:\n" + "\n".join(failures)


@pytest.mark.skipif(not HAS_BAND1_SCANS, reason="Requires local Band 1 BSB scans and validation/runs/")
def test_band1_breve_double_bar_checks_and_real_workbench_render(tmp_path):
    """Verify real Band 1 breve checks (SSWV 127 m.95, 140 m.19, 156 m.118) and live Workbench --position-check."""
    # 1. SSWV 140 m.19 (00183): Stage 3 breve fix c3 -> d3 is accepted!
    wk = "part3_02_magnificat_1_toni"
    stem = "bsb00023110_00183"
    man = json.loads((RUNS_DIR / wk / "stage0" / "stage0_manifest.json").read_text(encoding="utf-8"))
    rec = next(p for p in man["pages"] if p["bsb_stem"] == stem)
    page_183 = ng.load_page(IMG_DIR / f"{stem}.jpg", rec["zone_systems"])
    j_br = ng.judge_edit(
        RUNS_DIR / wk / "stage2" / f"{stem}_stage2.mei",
        RUNS_DIR / wk / "stage3" / f"{stem}_stage3.mei",
        page_183,
        measure_ids={"b3ejg1h"},
    )
    assert j_br.decision == "accept"

    # 2. SSWV 156 m.118 (00239): remediated 4-voice chord passes cleanly, while
    # an invented 5th breve a2 on staff 2 is still flagged by the breve detector!
    mei_156 = ROOT / "01_scheidt_tabulatura_nova_final" / "part3_18_jesus_christus_unser_heiland_corr.mei"
    r156 = ET.parse(mei_156).getroot()
    surfs = r156.findall(f".//{MEI}facsimile/{MEI}surface")
    sidx_239 = next(i for i, s in enumerate(surfs, 1) if "bsb00023110_00239" in (s.find(f"{MEI}graphic").get("target") or ""))
    page_239 = ng.load_page_for_mei(r156, surface_index=sidx_239)
    assert page_239 is not None
    m118 = next(m for m in r156.iter(f"{MEI}measure") if m.get("n") == "118")
    m118_id = m118.get(XML_ID)
    res_118_clean = ng.score_notes(r156, page_239, measure_ids={m118_id})
    assert res_118_clean.by_measure_id[m118_id].breve_flagged is False

    import copy
    r156_bad = copy.deepcopy(r156)
    m118_bad = next(m for m in r156_bad.iter(f"{MEI}measure") if m.get(XML_ID) == m118_id)
    st2 = next(s for s in m118_bad.findall(f"{MEI}staff") if s.get("n") == "2")
    l3 = ET.SubElement(st2, f"{MEI}layer", {"n": "3"})
    ET.SubElement(l3, f"{MEI}note", {XML_ID: "synthetic_a2_breve", "pname": "a", "oct": "2", "dur": "breve"})
    res_118_bad = ng.score_notes(r156_bad, page_239, measure_ids={m118_id})
    assert res_118_bad.by_measure_id[m118_id].breve_flagged is True

    # 3. End-to-end render_3pane_review --work-mei --position-check on SSWV 137 p.143 (00163, planted shift on m.76)
    import render_3pane_review
    mei_137 = ROOT / "01_scheidt_tabulatura_nova_final" / "part2_11_allemande_also_gehts_corr.mei"
    r137 = ET.parse(mei_137).getroot()
    n76 = next(n for n in r137.iter(f"{MEI}note") if n.get(XML_ID) == "rg2twkr_s2_l1_n1")
    n76.set("pname", "c")
    shifted_137 = tmp_path / "part2_11_allemande_also_gehts_shifted.mei"
    shifted_137.write_bytes(ET.tostring(r137, encoding="utf-8", xml_declaration=True))
    out_html = tmp_path / "review_137_p02.html"
    rc = render_3pane_review.main([
        "--work-mei", str(shifted_137),
        "--work-page", "2",
        "--out", str(out_html),
        "--position-check",
    ])
    assert rc == 0
    txt = out_html.read_text(encoding="utf-8")
    assert 'data-sort="flagged"' in txt
    assert 'data-ruler="on"' in txt
    assert 'class="facs-ruler-svg"' in txt
    assert "⚠ Pitch" in txt


@pytest.mark.skipif(not HAS_BAND1_SCANS, reason="Requires local Band 1 BSB scans")
def test_band1_clean_work_false_positive_rate_bounded():
    """Verify false-positive rate stays <= 3.5% on clean Band 1 works (Opus H5 criterion)."""
    import re
    works = {w["key"]: w for w in json.loads((ROOT / "validation" / "works.json").read_text(encoding="utf-8"))["works"]}
    # part1_08_courante has 0 known wrong bars; part2_03_fuga has 2 known wrong bars (SSWV 129 mm. 129, 148)
    for wk, max_total_rate in (("part1_08_courante", 0.035), ("part2_03_fuga", 0.035)):
        root = ET.parse(ROOT / works[wk]["file"]).getroot()
        surfs = root.findall(f".//{MEI}facsimile/{MEI}surface")
        tot = flagged = 0
        for sidx, s in enumerate(surfs, start=1):
            g = s.find(f"{MEI}graphic")
            m = re.search(r"(bsb\d+_\d{5})", g.get("target", "") if g is not None else "")
            if not m:
                continue
            scan = IMG_DIR / f"{m.group(1)}.jpg"
            with Image.open(scan) as im:
                im_size = im.size
            zsys = ng.extract_zone_systems_from_mei(root, surface_index=sidx, image_size=im_size)
            page = ng.load_page(scan, zsys, use_cache=False)
            mids = {z["measure_id"] for sys_z in zsys for z in sys_z if z.get("measure_id")}
            res = ng.score_notes(root, page, measure_ids=mids)
            tot += len(res.measures)
            flagged += len(res.flagged_measures)
        assert tot > 0
        assert (flagged / tot) <= max_total_rate, f"{wk}: {flagged}/{tot} ({100*flagged/tot:.2f}%) exceeded {100*max_total_rate:.1f}%"
