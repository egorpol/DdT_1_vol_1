"""Tests for locale guard, deterministic multi-stage gate, context bundles, and 3-pane review HTML."""
from __future__ import annotations

import locale
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import render_3pane_review
import stage0_prepass as s0
from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.dsl import MEI, XML_ID, mei_measure_to_dsl
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.locale_guard import c_locale_guard, ensure_c_locale, svg_has_locale_corruption
from ai_editorial_loop.review_3pane import build_3pane_review_html, extract_edited_mei_details

CORPUS = ROOT / "01_scheidt_tabulatura_nova_bsb00023110"


def test_svg_locale_corruption_positive_and_negative_controls():
    bad = '<g transform="scale(0,72, 0,72)"><path stroke-width="0,5"/></g>'
    good = '<g transform="scale(1,-1) scale(0.72, 0.72)"><path stroke-width="0.5"/></g>'
    assert svg_has_locale_corruption(bad)
    assert svg_has_locale_corruption(good) == []


def test_saxonche_followed_by_verovio_stays_locale_clean():
    import saxonche
    from ai_editorial_loop.render import render_mei_to_svg_pages

    with c_locale_guard():
        with saxonche.PySaxonProcessor(license=False):
            pass
    assert locale.setlocale(locale.LC_NUMERIC, None) == "C"

    svgs, _, version = render_mei_to_svg_pages(ROOT / "tests/fixtures/publication_profile.mei")
    assert version.startswith("6.4.1")
    assert len(svgs) == 2
    assert all(not svg_has_locale_corruption(s) for s in svgs)


def test_deterministic_gate_passes_valid_and_blocks_defects(tmp_path):
    # 1. Valid publication fixture passes every blocking stage (XML, RELAX NG, Schematron, CAMAT, Verovio)
    ok = run_deterministic_gate(
        ROOT / "tests/fixtures/publication_profile.mei",
        page_mode=False,
        expected_pages=2,
    )
    assert ok["passed"] is True, ok["blocking_errors"]
    assert ok["stages"]["xml"]["status"] == "passed"
    assert ok["stages"]["relaxng"]["status"] == "passed"
    assert ok["stages"]["schematron"]["status"] == "passed"
    assert ok["stages"]["schematron"]["rule_count"] == 244
    assert ok["stages"]["verovio"]["status"] == "passed"
    assert ok["stages"]["verovio"]["locale_clean"] is True

    # 2. Broken XML fails cleanly at stage 1
    broken_xml = tmp_path / "broken.mei"
    broken_xml.write_text("<mei><music></mei>", encoding="utf-8")
    r_xml = run_deterministic_gate(broken_xml)
    assert r_xml["passed"] is False
    assert r_xml["stages"]["xml"]["status"] == "failed"

    # 3. RELAX NG error (invalid element) fails blocking gate
    bad_rng = tmp_path / "bad_rng.mei"
    bad_rng.write_text(
        (ROOT / "tests/fixtures/publication_profile.mei")
        .read_text(encoding="utf-8")
        .replace('<rest xml:id="r1" dur="breve"/>', '<bogusTag xml:id="r1"/>'),
        encoding="utf-8",
    )
    r_rng = run_deterministic_gate(bad_rng)
    assert r_rng["passed"] is False
    assert r_rng["stages"]["relaxng"]["status"] == "failed"

    # 4. Wrong expected_systems fails verovio stage
    r_sys = run_deterministic_gate(
        ROOT / "tests/fixtures/publication_profile.mei",
        expected_systems=99,
    )
    assert r_sys["passed"] is False
    assert r_sys["stages"]["verovio"]["status"] == "failed"


def test_context_bundle_tracks_midbar_clefs_and_kritische_bemerkungen_and_builds_3pane_html(tmp_path):
    manifest = s0.run_stage0_on_pages(
        [25, 26],
        corpus_dir=CORPUS,
        out_dir=tmp_path / "stage0",
        render_crops=False,
        run_gate=True,
    )
    p25, p26 = manifest["pages"]

    # Check 00026 bundles: System 1 has Kritische Bemerkung 1:6:1:4 on bar 4!
    b26 = build_page_system_bundles(
        Path(p26["stage0_mei"]),
        printed_page=6,
        bsb_stem="bsb00023110_00026",
        zone_systems=p26["zone_systems"],
    )
    assert len(b26) == 8
    assert b26[0]["incoming_state"]["meter"] == {"count": "4", "unit": "2", "sym": "cut"}
    assert b26[1]["incoming_state"]["meter"] == {"count": "4", "unit": "4", "sym": "common"}
    assert any(k["key"] == "1:6:1:4" for k in b26[0]["kritische_bemerkungen"])
    assert any(k["key"] == "1:6:1:4" for k in b26[0]["measures"][3]["kritische_bemerkungen"])
    # System 7 on 00026 enters with G2 clef on staff 2 (carried across from bar 42 in System 6!)
    assert b26[6]["incoming_state"]["clefs"]["2"] == "G2"

    # Test 3-pane HTML generation on 00025 Stage 0
    b25 = build_page_system_bundles(
        Path(p25["stage0_mei"]),
        printed_page=5,
        bsb_stem="bsb00023110_00025",
        zone_systems=p25["zone_systems"],
    )
    raw_root = ET.parse(p25["raw_mei"]).getroot()
    raw_dsl = {m.get(XML_ID, ""): mei_measure_to_dsl(m) for m in raw_root.findall(f".//{MEI}measure")}
    out_html = build_3pane_review_html(
        title="Test 3-Pane 00025",
        bsb_stem="bsb00023110_00025",
        printed_page=5,
        bundles=b25,
        raw_crops={"systems": [], "measure_pngs": {}},
        edited_crops={"systems": [], "measure_pngs": {}},
        raw_dsl_by_measure=raw_dsl,
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 58},
        out_html=tmp_path / "review.html",
    )
    html_text = out_html.read_text(encoding="utf-8")
    assert out_html.is_file()
    assert html_text.count('class="system-block"') == 7
    assert html_text.count('class="bar-card"') == 34
    assert 'data-grade="pass"' in html_text
    assert 'data-grade="minor"' in html_text
    assert 'data-grade="major"' in html_text
    assert "Export JSON" in html_text
    assert 'id="export-text"' in html_text
    assert 'id="copy-text-btn"' in html_text
    assert 'id="copy-json-btn"' in html_text
    assert "buildTextSummary" in html_text

    # Also verify build_3pane_review_html tolerates raw_crops=None / edited_crops=None (mismatch pages)
    out_html_none = build_3pane_review_html(
        title="Test 3-Pane None Crops",
        bsb_stem="bsb00023110_00025",
        printed_page=5,
        bundles=b25,
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure=raw_dsl,
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=tmp_path / "review_stage2.html",
    )
    txt_none = out_html_none.read_text(encoding="utf-8")
    assert '"review_id": "review_stage2"' in txt_none
    assert "META.review_id" in txt_none


def test_lc_all_german_locale_cannot_corrupt_verovio_after_saxonche():
    """Regression: POSIX LC_ALL=de_DE.UTF-8 overrides LC_NUMERIC unless neutralized by ensure_c_locale()."""
    import os
    import subprocess

    env = dict(os.environ)
    env["LC_ALL"] = "de_DE.UTF-8"
    env["LC_NUMERIC"] = "de_DE.UTF-8"
    env["LANG"] = "de_DE.UTF-8"
    probe = (
        "import sys; sys.path.insert(0, 'scripts')\n"
        "from ai_editorial_loop.locale_guard import c_locale_guard, svg_has_locale_corruption\n"
        "from ai_editorial_loop.render import render_mei_to_svg_pages\n"
        "import saxonche\n"
        "with c_locale_guard():\n"
        "    with saxonche.PySaxonProcessor(license=False): pass\n"
        "svgs, _, _ = render_mei_to_svg_pages('tests/fixtures/publication_profile.mei')\n"
        "assert svgs and all(not svg_has_locale_corruption(s) for s in svgs)\n"
        "print('LC_ALL_GUARD_OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "LC_ALL_GUARD_OK" in proc.stdout


def test_deterministic_gate_parallel_workers_share_schematron_cache_safely(tmp_path):
    """Regression: concurrent gate runs sharing schematron_cache_dir must not race on SVRL or rules.sch."""
    from concurrent.futures import ThreadPoolExecutor

    cache_dir = tmp_path / "shared_sch_cache"
    fixture = ROOT / "tests/fixtures/publication_profile.mei"

    def _run_one(_idx: int) -> dict:
        return run_deterministic_gate(
            fixture,
            schematron_cache_dir=cache_dir,
            page_mode=False,
            expected_pages=2,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_run_one, range(4)))
    assert all(r["passed"] is True for r in results), [r["blocking_errors"] for r in results]
    assert all(r["stages"]["schematron"]["rule_count"] == 244 for r in results)


def test_svg_layout_boxes_expand_for_dir_text_above_and_below(tmp_path):
    """Regression: <dir> text above Staff 1 or below Staff 2 must expand system content_y bounds."""
    from ai_editorial_loop.render import extract_svg_layout_boxes, render_mei_page_and_crops, render_mei_to_svg_pages

    mei = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>Dir Crop Test</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef>
      <staffGrp symbol="brace">
        <staffDef n="1" lines="5" clef.shape="G" clef.line="2"><meterSig count="4" unit="4" sym="common"/></staffDef>
        <staffDef n="2" lines="5" clef.shape="F" clef.line="4"><meterSig count="4" unit="4" sym="common"/></staffDef>
      </staffGrp>
    </scoreDef>
    <section>
      <measure xml:id="m1" n="1">
        <staff n="1"><layer n="1"><note xml:id="n1" dur="1" oct="5" pname="a"/></layer></staff>
        <staff n="2"><layer n="1"><note xml:id="n2" dur="1" oct="2" pname="d"/></layer></staff>
        <dir xml:id="d_above" staff="1" place="above" tstamp="1">Imitatio Violistica.</dir>
        <dir xml:id="d_below" staff="2" place="below" tstamp="1">Imitatio Violistica.</dir>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>"""
    mei_path = tmp_path / "dir_crop.mei"
    mei_path.write_text(mei, encoding="utf-8")
    svgs, _, _ = render_mei_to_svg_pages(mei_path)
    layout = extract_svg_layout_boxes(svgs[0])
    sys_box = layout["systems"][0]
    assert sys_box["content_y1"] < sys_box["y1"] - 400.0
    assert sys_box["content_y2"] > sys_box["y2"] + 400.0
    rendered = render_mei_page_and_crops(mei_path, tmp_path / "out", prefix="dirtest", render_measures=True)
    assert rendered["system_count"] == 1
    assert "m1" in rendered["measure_pngs"]


def test_review_workbench_v2_extract_details_controls_and_escaping(tmp_path):
    """Verify Review Workbench v2 XML extraction, event chips, pane order, defaults, and script escaping."""
    import pytest

    mei = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>Workbench v2 Test</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef>
      <staffGrp symbol="bracket">
        <staffDef n="1" lines="5" clef.shape="C" clef.line="1"><meterSig count="4" unit="2" sym="cut"/></staffDef>
      </staffGrp>
    </scoreDef>
    <section>
      <!-- section editorial comment -->
      <sb xml:id="sb1"/>
      <scoreDef xml:id="sd1"><meterSig count="4" unit="2" sym="cut"/></scoreDef>
      <measure xml:id="m1" n="1">
        <!-- bar editorial comment -->
        <staff n="1"><layer n="1">
          <note xml:id="n1" dur="1" oct="4" pname="b">
            <accid accid="f" func="edit" enclose="paren" place="above"/>
            <verse n="1"><syl wordpos="i" con="d">Chri</syl></verse>
          </note>
          <note xml:id="n2" dur="1" oct="4" pname="a"/>
        </layer></staff>
        <dir xml:id="d1" xml:space="preserve" staff="1" tstamp="1">Canon <rend rend="italic">in</rend> Epidiapente</dir>
        <dir xml:id="d2" staff="1" tstamp="2"><rend rend="bold">Canon</rend> <rend rend="italic">in</rend></dir>
        <fing xml:id="f1" startid="#n1">3</fing>
        <tie xml:id="t1" startid="#n1" endid="#n2"/>
        <repeatMark xml:id="rm1" func="segno" staff="1" tstamp="2"/>
        <annot xml:id="a1" label="encoding-note">Safe check &lt;/script&gt;&lt;!-- comment --&gt;</annot>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>"""
    mei_path = tmp_path / "wb_test.mei"
    mei_path.write_text(mei, encoding="utf-8")

    bundles = [
        {
            "system": 1,
            "measure_count": 1,
            "findings_count": 0,
            "incoming_state": {"meter": {"count": "4", "unit": "2", "sym": "cut"}, "clefs": {"1": "C1"}, "key_sig": "0"},
            "crops": {},
            "kritische_bemerkungen": [],
            "measures": [
                {
                    "measure_id": "m1",
                    "measure_n": "1",
                    "system_measure_index": 1,
                    "crops": {},
                    "findings": [],
                    "kritische_bemerkungen": [],
                    "dsl": {"1": ["bb4:1 a4:1"]},
                    "layer_fills": {"1.1": {"actual_quarters": 8, "expected_quarters": 8, "complete": True}},
                }
            ],
        }
    ]

    m_mei, m_ev, s_mei, s_ev = extract_edited_mei_details(mei_path, bundles)
    assert "m1" in m_mei and "<sb" in m_mei["m1"] and "<scoreDef" in m_mei["m1"]
    assert "<!-- section editorial comment -->" in m_mei["m1"]
    assert "<!-- bar editorial comment -->" in m_mei["m1"]
    # Mixed-content, text-bearing `<dir>`, and `xml:space="preserve"` inline text must NOT gain line breaks
    assert 'Canon <rend rend="italic">in</rend> Epidiapente</dir>' in m_mei["m1"]
    assert '<rend rend="bold">Canon</rend> <rend rend="italic">in</rend></dir>' in m_mei["m1"]
    # Ancestor xml:space="preserve" on <section> propagates to extracted measures
    mei_anc = mei.replace("<section>", '<section xml:space="preserve">')
    mei_anc_path = tmp_path / "wb_anc_preserve.mei"
    mei_anc_path.write_text(mei_anc, encoding="utf-8")
    m_anc, _, _, _ = extract_edited_mei_details(mei_anc_path, bundles)
    assert '<rend rend="bold">Canon</rend> <rend rend="italic">in</rend></dir>' in m_anc["m1"]
    assert 'xmlns="http://www.music-encoding.org/ns/mei"' not in m_mei["m1"]
    assert 1 in s_mei and "<measure" in s_mei[1]
    ev_kinds = {e["kind"] for e in m_ev["m1"]}
    assert {"syl", "edit", "dir", "fing", "tie", "repeat", "annot"} <= ev_kinds
    assert all(e["measure_n"] == "1" for e in s_ev[1])

    # Build HTML via edited_mei_path auto-extraction with custom defaults
    out_html = build_3pane_review_html(
        title="Workbench v2 Test",
        bsb_stem="bsb00023110_00099",
        printed_page=79,
        bundles=bundles,
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure={},
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=tmp_path / "wb_v2.html",
        edited_mei_path=mei_path,
        default_scope="system",
        default_layout="side",
        default_raw="shown",
        default_code="both",
        default_zoom="l",
    )
    txt = out_html.read_text(encoding="utf-8")
    assert 'data-layout="side"' in txt
    assert 'data-scope="system"' in txt
    assert 'data-raw="shown"' in txt
    assert 'data-code="both"' in txt
    assert 'data-zoom="l"' in txt
    assert 'aria-expanded="false"' in txt
    # CSS cascade regression: System-Wide `display: none` MUST come AFTER layout `.bar-grid` rules
    style_block = txt.split("<style>", 1)[1].split("</style>", 1)[0]
    stacked_grid_pos = style_block.index('body[data-layout="stacked"] .bar-grid')
    side_grid_pos = style_block.index('body[data-layout="side"] .bar-grid')
    scope_sys_pos = style_block.index('body[data-scope="system"] .bar-grid { display: none; }')
    assert scope_sys_pos > stacked_grid_pos and scope_sys_pos > side_grid_pos
    # Side-by-Side system zoom (viewport-relative percentages) + hiding Raw DSL in Hidden/Full MEI modes
    assert 'body[data-layout="side"][data-zoom="s"] .system-panes { max-width: 74%; }' in style_block
    assert 'body[data-layout="side"][data-zoom="m"] .system-panes { max-width: 88%; }' in style_block
    assert 'body[data-code="hidden"] .raw-dsl' in style_block
    assert 'body[data-code="mei"] .raw-dsl' in style_block
    # Pane ordering: Facsimile -> AI-Edited MEI -> Raw OMR (so Facs & Edited stay neighbors)
    sys_start = txt.index('class="system-panes"')
    assert txt.index('pane-facs', sys_start) < txt.index('pane-edited', sys_start) < txt.index('pane-raw', sys_start)
    bar_start = txt.index('class="bar-panes"')
    assert txt.index('pane-facs', bar_start) < txt.index('pane-edited', bar_start) < txt.index('pane-raw', bar_start)
    # Event chips rendered
    for cls in ("ev-syl", "ev-edit", "ev-dir", "ev-fing", "ev-tie", "ev-repeat", "ev-annot"):
        assert cls in txt
    # Embedded script JSON must never contain raw </script> or <!-- AND MUST parse as valid RFC-8259 JSON!
    import json as _json
    script_payload = txt.split('id="review-orig-mei-data">', 1)[1].split("</script>", 1)[0]
    assert "</script>" not in script_payload
    assert "<!--" not in script_payload
    decoded_orig = _json.loads(script_payload)
    assert "<!-- bar editorial comment -->" in decoded_orig["measures"]["m1"]
    assert "Safe check &lt;/script&gt;&lt;!-- comment --&gt;" in decoded_orig["measures"]["m1"]
    assert "Chri" in decoded_orig["measures"]["m1"]

    # Overflow chip badge (>24 events)
    many_events = [{"kind": "fing", "label": f"fing {i}", "ref": "n1", "detail": ""} for i in range(27)]
    out_many = build_3pane_review_html(
        title="Overflow Test",
        bsb_stem="bsb00023110_00099",
        printed_page=79,
        bundles=bundles,
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure={},
        events_by_measure={"m1": many_events},
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=tmp_path / "wb_overflow.html",
    )
    assert "+3 more events" in out_many.read_text(encoding="utf-8")

    # Invalid view defaults raise ValueError
    with pytest.raises(ValueError, match="default_scope"):
        build_3pane_review_html(
            title="Bad",
            bsb_stem="bsb00023110_00099",
            printed_page=79,
            bundles=bundles,
            raw_crops=None,
            edited_crops=None,
            raw_dsl_by_measure={},
            gate_report={},
            out_html=tmp_path / "bad.html",
            default_scope="invalid",
        )


def test_render_3pane_review_cli_supports_workbench_v2_flags(tmp_path):
    """End-to-end CLI smoke test on real page 25 Stage 0 output with v2 default-view flags."""
    s0_dir = tmp_path / "stage0"
    manifest = s0.run_stage0_on_pages(
        [25],
        corpus_dir=CORPUS,
        out_dir=s0_dir,
        render_crops=False,
        run_gate=False,
    )
    p25 = manifest["pages"][0]
    out_html = tmp_path / "review_00025_v2.html"
    rc = render_3pane_review.main([
        "--page", "25",
        "--stage0-dir", str(s0_dir),
        "--edited-mei", p25["stage0_mei"],
        "--out", str(out_html),
        "--default-scope", "system",
        "--default-layout", "side",
        "--default-raw", "hidden",
        "--default-code", "mei",
        "--default-zoom", "m",
    ])
    assert rc == 0
    txt = out_html.read_text(encoding="utf-8")
    assert 'data-scope="system"' in txt
    assert 'data-layout="side"' in txt
    assert "MEI Review Workbench · bsb00023110_00025" in txt
    assert 'id="review-orig-mei-data">' in txt
    assert txt.count('class="system-block"') == 7
    assert txt.count('class="bar-card"') == 34


def test_review_workbench_v2_on_checked_in_4_staff_canon_10(tmp_path):
    """Verify Review Workbench v2 handles a real checked-in 4-staff open-score work (Canon 10)."""
    canon10 = ROOT / "01_scheidt_tabulatura_nova_final/part1_14_canon_10_corr.mei"
    root = ET.parse(canon10).getroot()
    measures = root.findall(f".//{MEI}measure")
    assert len(root.findall(f".//{MEI}staffDef")) == 4
    bundles = [
        {
            "system": 1,
            "measure_count": len(measures),
            "findings_count": 0,
            "incoming_state": {
                "meter": {"count": "4", "unit": "2", "sym": "cut"},
                "clefs": {"1": "C1", "2": "C3", "3": "C3", "4": "F4"},
                "key_sig": "0",
            },
            "crops": {},
            "kritische_bemerkungen": [],
            "measures": [
                {
                    "measure_id": m.get(XML_ID, ""),
                    "measure_n": m.get("n", ""),
                    "system_measure_index": idx,
                    "crops": {},
                    "findings": [],
                    "kritische_bemerkungen": [],
                    "dsl": mei_measure_to_dsl(m, include_ids=False),
                    "layer_fills": {},
                }
                for idx, m in enumerate(measures, 1)
            ],
        }
    ]
    out_html = build_3pane_review_html(
        title="Canon 10 4-Staff Review",
        bsb_stem="part1_14_canon_10",
        printed_page=81,
        bundles=bundles,
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure={},
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=tmp_path / "canon10_v2.html",
        edited_mei_path=canon10,
        default_scope="system",
    )
    txt = out_html.read_text(encoding="utf-8")
    assert "St.1:C1, St.2:C3, St.3:C3, St.4:F4" in txt
    assert 'class="ev-chip ev-tie"' in txt
    assert 'class="ev-chip ev-repeat"' in txt
    assert txt.count('class="bar-card"') == len(measures)


def test_review_workbench_v3_interactive_svg_clamped_facs_and_work_mei_cli(tmp_path):
    """Verify Review Workbench v3 interactive SVG (zero dup IDs across full doc + multi-page defs), clamped & transformed crops, split-canon KB offset, and --work-mei CLI."""
    import json
    import re
    from PIL import Image
    from ai_editorial_loop.render import crop_facsimile_systems_and_measures
    from ai_editorial_loop.review_3pane import extract_facsimile_details, extract_interactive_svg_data

    # 1. Real Pillow image fixture with edge-hugging zone -> assert exact clamped crop boxes + BOTH overlays
    img_path = tmp_path / "edge_scan.jpg"
    Image.new("RGB", (200, 200), "white").save(img_path)
    edge_zones = [[{"zone_id": "z_edge", "ulx": 5, "uly": 5, "lrx": 195, "lry": 195, "measure_id": "m_edge"}]]
    crops = crop_facsimile_systems_and_measures(img_path, edge_zones, tmp_path / "crops", prefix="edge")
    assert crops["image_size"] == [200, 200]
    assert crops["systems"][0]["bbox"] == [0, 0, 200, 200]
    assert crops["systems"][0]["measures"][0]["bbox"] == [0, 0, 200, 200]

    # Non-zero origin & scaled MEI <surface> maps pixel crop boxes into surface coordinates cleanly
    scaled_mei = tmp_path / "scaled_surf.mei"
    scaled_mei.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>Scaled</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile><surface xml:id="s_scaled" n="1" ulx="10" uly="20" lrx="410" lry="420">
      <graphic target="edge_scan.jpg" width="200" height="200"/>
      <zone xml:id="z_edge" type="measure" ulx="20" uly="30" lrx="400" lry="410"/>
    </surface></facsimile>
    <body><mdiv><score><scoreDef><staffGrp><staffDef n="1" lines="5" clef.shape="G" clef.line="2"/></staffGrp></scoreDef>
      <section><pb xml:id="pb1" n="1" facs="#s_scaled"/><measure xml:id="m_edge" n="1" facs="#z_edge"><staff n="1"><layer n="1"><mRest xml:id="mr1"/></layer></staff></measure></section>
    </score></mdiv></body>
  </music>
</mei>""",
        encoding="utf-8",
    )
    fd = extract_facsimile_details(
        scaled_mei,
        [{"system": 1, "measures": [{"measure_id": "m_edge", "measure_n": "1"}]}],
        crops,
        tmp_path / "scaled.html",
    )
    assert fd["surface_bounds"] == {"ulx": 10, "uly": 20, "lrx": 410, "lry": 420}
    assert fd["system_crops"]["1"] == [10, 20, 410, 420]

    # 2. Multi-page Verovio SVG defs deduplication & nested wrapper collision remapping (zero duplicate DOM IDs!)
    svg_p1 = tmp_path / "p1.svg"
    svg_p2 = tmp_path / "p2.svg"
    svg_p1.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<defs><g id="WRAP"><use xlink:href="#DIFF"/></g><g id="E0A4"><path d="M0 0 L10 10"/></g><g id="DIFF"><path d="M1 1"/></g></defs>'
        '<svg class="definition-scale" viewBox="0 0 1000 1000"><g class="page-margin">'
        '<g class="system"><g class="measure" id="m1"><use xlink:href="#E0A4"/><use xlink:href="#WRAP"/></g></g>'
        '</g></svg></svg>',
        encoding="utf-8",
    )
    svg_p2.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<defs><g id="WRAP"><use xlink:href="#DIFF"/></g><g id="E0A4"><path d="M0 0 L10 10"/></g><g id="DIFF"><path d="M2 2"/></g></defs>'
        '<svg class="definition-scale" viewBox="0 0 1000 1000"><g class="page-margin">'
        '<g class="system"><g class="measure" id="m2"><use xlink:href="#E0A4"/><use xlink:href="#WRAP"/></g></g>'
        '</g></svg></svg>',
        encoding="utf-8",
    )
    multi_svg = extract_interactive_svg_data(
        {"systems": [
            {"system": 1, "page_system_index": 1, "svg": str(svg_p1), "svg_viewbox": [0, 0, 1000, 500]},
            {"system": 2, "page_system_index": 1, "svg": str(svg_p2), "svg_viewbox": [0, 0, 1000, 500]},
        ]},
        mei_ids={"m1", "m2"},
    )
    assert multi_svg["defs_html"].count('id="E0A4"') == 1
    assert 'id="DIFF"' in multi_svg["defs_html"] and 'id="DIFF-p2"' in multi_svg["defs_html"]
    assert 'id="WRAP"' in multi_svg["defs_html"] and 'id="WRAP-p2"' in multi_svg["defs_html"]
    assert 'xlink:href="#WRAP-p2"' in multi_svg["system_svgs"][2]
    assert 'id="WRAP-p2"><use xlink:href="#DIFF-p2"/>' in multi_svg["defs_html"]

    # 3. Direct --work-mei CLI on split Canon 4 (p. 78 systems 4-5) with real generated scan image
    canon4 = ROOT / "01_scheidt_tabulatura_nova_final/part1_14_canon_04_corr.mei"
    c4_root = ET.parse(canon4).getroot()
    c4_surf = c4_root.find(f".//{MEI}surface")
    c4_w = int(float(c4_surf.get("lrx") or 2800))
    c4_h = int(float(c4_surf.get("lry") or 3800))
    fake_scan = tmp_path / "bsb00023110_00098_test.jpg"
    Image.new("RGB", (c4_w, c4_h), "white").save(fake_scan)

    out_html = tmp_path / "canon04_v3_work.html"
    rc = render_3pane_review.main([
        "--work-mei", str(canon4),
        "--work-page", "1",
        "--facs-image", str(fake_scan),
        "--out", str(out_html),
        "--default-scope", "system",
        "--default-zones", "edit",
    ])
    assert rc == 0
    txt = out_html.read_text(encoding="utf-8")

    # Shared <defs> sprite + interactive SVG + BOTH system & full-page zone overlays + auto KB offset!
    assert 'class="svg-defs-sprite"' in txt
    assert 'class="verovio-svg" data-vrv-kind="system"' in txt
    assert 'class="vrv-wrap vrv-measure-host"' in txt
    assert 'class="facs-zones-svg" data-facs-scope="system"' in txt
    assert 'id="full-page-facs-panel"' in txt
    assert 'class="facs-zones-svg" data-facs-scope="page"' in txt
    assert "kb_22" in txt and "kb_23" in txt

    # Zero duplicate raw DOM IDs across the ENTIRE HTML document (including <svg class="svg-defs-sprite">!)
    body_no_script = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", "", txt)
    all_dom_ids = re.findall(r'(?<![\w-])id="([^"]+)"', body_no_script)
    assert len(all_dom_ids) == len(set(all_dom_ids)), sorted({x for x in all_dom_ids if all_dom_ids.count(x) > 1})

    facs_data = json.loads(txt.split('id="review-facs-data">', 1)[1].split("</script>", 1)[0])
    assert len(facs_data["system_crops"]) == 2
    assert len(facs_data["zones"]) == 9
    assert all(
        0 <= b[0] < b[2] <= facs_data["width"] and 0 <= b[1] < b[3] <= facs_data["height"]
        for b in facs_data["system_crops"].values()
    )


def test_apply_review_exports_round_trip_xml_zones_overrides_and_conflicts(tmp_path):
    """Verify transactional apply_review_exports.py across multi-page works, intervening <annot>, assembled topology rules, and composed Stage 0 overrides."""
    import json
    import shutil
    import pytest
    import apply_review_exports as are

    # 1. Checked-in 4-staff Canon 10: extract m1 via extract_edited_mei_details (preserving <pb>!)
    src_mei = ROOT / "01_scheidt_tabulatura_nova_final/part1_14_canon_10_corr.mei"
    work_copy = tmp_path / "canon10_copy.mei"
    shutil.copy2(src_mei, work_copy)
    orig_root = ET.parse(work_copy).getroot()
    measures = orig_root.findall(f".//{MEI}measure")
    zones = orig_root.findall(f".//{MEI}facsimile/{MEI}surface/{MEI}zone")
    assert len(measures) == 6 and len(zones) == 6
    m1_id = measures[0].get(XML_ID)
    m2_id = measures[1].get(XML_ID)
    z1_id = zones[0].get(XML_ID)
    z2_id = zones[1].get(XML_ID)

    m_mei_map, _, _, _ = extract_edited_mei_details(
        work_copy,
        [{"system": 1, "measures": [{"measure_id": m.get(XML_ID, ""), "measure_n": m.get("n", "")} for m in measures]}],
    )
    m1_xml = m_mei_map[m1_id]
    assert "<pb" in m1_xml
    m1_edited = m1_xml.replace("</measure>", "  <!-- human verified m1 -->\n</measure>", 1)

    overrides_path = tmp_path / "zone_overrides.json"
    out_mei = tmp_path / "canon10_applied.mei"
    payload = {
        "meta": {"bsb_stem": "part1_14_canon_10", "physical_bsb_stem": "bsb00023110_00102"},
        "measure_mei_edits": {m1_id: m1_edited},
        "zone_edits": {
            z1_id: {"action": "update", "ulx": 150, "uly": 250, "lrx": 800, "lry": 1100},
            z2_id: {"action": "delete"},
            "zone_custom_p102_1": {"action": "add", "ulx": 810, "uly": 250, "lrx": 1400, "lry": 1100},
        },
        "facs_links": {
            m2_id: "#zone_custom_p102_1",
        },
    }
    res = are.apply_review_export(
        mei_in=work_copy,
        payload=payload,
        mei_out=out_mei,
        regen_accid_ges=True,
        run_gate=True,
        page_mode=False,
        zone_overrides_path=overrides_path,
    )
    assert res["committed"] is True
    assert res["gate_passed"] is True, res
    assert res["facsimile_rule_errors"] == []

    # Re-render the applied comment-bearing MEI -> embedded JSON must decode back cleanly (H5 regression)
    reopened_html = build_3pane_review_html(
        title="Reopened Canon 10",
        bsb_stem="bsb00023110_00102",
        printed_page=82,
        bundles=[{"system": 1, "measure_count": 6, "findings_count": 0, "incoming_state": {"meter": {"count": "4", "unit": "2", "sym": "cut"}, "clefs": {"1": "C1"}, "key_sig": "0"}, "crops": {}, "kritische_bemerkungen": [], "measures": [{"measure_id": m.get(XML_ID, ""), "measure_n": m.get("n", ""), "system_measure_index": i, "crops": {}, "findings": [], "kritische_bemerkungen": [], "dsl": {}, "layer_fills": {}} for i, m in enumerate(measures, 1)]}],
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure={},
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=tmp_path / "reopened.html",
        edited_mei_path=out_mei,
    )
    reopened_txt = reopened_html.read_text(encoding="utf-8")
    reopened_orig = json.loads(reopened_txt.split('id="review-orig-mei-data">', 1)[1].split("</script>", 1)[0])
    assert "<!-- human verified m1 -->" in reopened_orig["measures"][m1_id]

    # Second pass: move previously added custom zone (action="update") -> override MUST keep action="add" (H6 regression!)
    res2 = are.apply_review_export(
        mei_in=out_mei,
        payload={
            "meta": {"physical_bsb_stem": "bsb00023110_00102"},
            "zone_edits": {"zone_custom_p102_1": {"action": "update", "ulx": 825, "uly": 255, "lrx": 1410, "lry": 1105}},
        },
        mei_out=out_mei,
        regen_accid_ges=False,
        run_gate=True,
        page_mode=False,
        zone_overrides_path=overrides_path,
    )
    assert res2["committed"] is True and res2["gate_passed"] is True
    ov_map = s0.load_zone_overrides(overrides_path)
    assert ov_map["bsb00023110_00102"]["zone_custom_p102_1"]["action"] == "add"
    ann_102 = CORPUS / "bsb00023110_00102_measure_annotations.xml"
    kept_ov, filt_ov = s0.load_annotation_zones(
        ann_102, "bsb00023110_00102", zone_overrides=ov_map.get("bsb00023110_00102")
    )
    kept_by_id = {z["zone_id"]: z for z in kept_ov}
    assert kept_by_id["zone_custom_p102_1"]["ulx"] == 825
    assert z2_id not in kept_by_id
    assert any(z["zone_id"] == z2_id and z["reason"] == "manual_zone_override_delete" for z in filt_ov)

    # 2. Lossless intervening <annot> preservation for BOTH v3 AND legacy v2 exports (H4 + R2-H3)
    annot_mei = tmp_path / "intervening_annot.mei"
    annot_text = work_copy.read_text(encoding="utf-8")
    sec_pos = annot_text.index(f'xml:id="{m2_id}"')
    tag_start = annot_text.rindex("<measure", 0, sec_pos)
    annot_text = annot_text[:tag_start] + '<annot xml:id="intervening_a1">Keep me intact</annot>\n' + annot_text[tag_start:]
    annot_mei.write_text(annot_text, encoding="utf-8")
    _, _, s_mei_annot, _ = extract_edited_mei_details(
        annot_mei,
        [{"system": 1, "measures": [{"measure_id": m.get(XML_ID, ""), "measure_n": m.get("n", "")} for m in measures]}],
    )
    assert "Keep me intact" in s_mei_annot[1]
    annot_out = tmp_path / "intervening_annot_out.mei"
    res_annot = are.apply_review_export(
        mei_in=annot_mei,
        payload={"meta": {"workbench_version": 3}, "system_mei_edits": {"1": s_mei_annot[1]}},
        mei_out=annot_out,
        regen_accid_ges=False,
        run_gate=False,
    )
    assert res_annot["committed"] is True
    assert "Keep me intact" in annot_out.read_text(encoding="utf-8")

    # Legacy v2 fragment (without workbench_version=3 and omitting <annot>) preserves untouched intervening <annot>
    v2_sys_frag = s_mei_annot[1].replace('<annot xml:id="intervening_a1">Keep me intact</annot>\n', "")
    annot_v2_out = tmp_path / "intervening_annot_v2_out.mei"
    res_v2_annot = are.apply_review_export(
        mei_in=annot_mei,
        payload={"system_mei_edits": {"1": v2_sys_frag}},
        mei_out=annot_v2_out,
        regen_accid_ges=False,
        run_gate=False,
    )
    assert res_v2_annot["committed"] is True
    assert "Keep me intact" in annot_v2_out.read_text(encoding="utf-8")

    # 3. Multi-page assembled work: Page 2 System 1 edit targets Page 2 (NOT Page 1!) + strict surface resolution (H2 + M1 + R2-M2)
    multi_src = ROOT / "01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all_corr.mei"
    multi_copy = tmp_path / "wir_glauben_copy.mei"
    shutil.copy2(multi_src, multi_copy)
    multi_root = ET.parse(multi_copy).getroot()
    multi_surfs = multi_root.findall(f".//{MEI}facsimile/{MEI}surface")
    p2_surf_id = multi_surfs[1].get(XML_ID)
    from ai_editorial_loop.review_3pane import group_section_measure_slices
    _, p2_systems = group_section_measure_slices(multi_root.find(f".//{MEI}section"), surface_id=p2_surf_id)
    p2_s1_mids = p2_systems[0]
    _, _, p2_s_mei, _ = extract_edited_mei_details(
        multi_copy,
        [{"system": 1, "measures": [{"measure_id": mid, "measure_n": ""} for mid in p2_s1_mids]}],
    )
    multi_out = tmp_path / "wir_glauben_p2_out.mei"
    res_p2 = are.apply_review_export(
        mei_in=multi_copy,
        payload={
            "meta": {"workbench_version": 3, "surface_id": p2_surf_id, "bsb_stem": "bsb00023110_00026"},
            "system_mei_edits": {"1": p2_s_mei[1] + "\n<!-- page2 sys1 verified -->"},
        },
        mei_out=multi_out,
        regen_accid_ges=False,
        run_gate=True,
        page_mode=False,
    )
    assert res_p2["committed"] is True and res_p2["gate_passed"] is True
    assert res_p2["target_surface_id"] == p2_surf_id
    assert "<!-- page2 sys1 verified -->" in multi_out.read_text(encoding="utf-8")

    with pytest.raises(are.ReviewApplyError, match="not found in MEI"):
        are.apply_review_export(
            mei_in=multi_copy,
            payload={"meta": {"bsb_stem": "bsb00023110_00026"}, "zone_edits": {"zone_x": {"action": "add", "ulx": 10, "uly": 10, "lrx": 100, "lry": 100}}},
            mei_out=tmp_path / "bad_surf.mei",
            surface_id="surface_does_not_exist",
            run_gate=False,
        )

    # Conflicting surface_index (page 1) vs bsb_stem (page 2) MUST raise instead of short-circuiting
    with pytest.raises(are.ReviewApplyError, match="Ambiguous or conflicting surface"):
        are.apply_review_export(
            mei_in=multi_copy,
            payload={
                "meta": {"surface_index": 1, "physical_bsb_stem": "bsb00023110_00026"},
                "zone_edits": {"zone_x": {"action": "add", "ulx": 10, "uly": 10, "lrx": 100, "lry": 100}},
            },
            mei_out=tmp_path / "conflict_surf.mei",
            run_gate=False,
        )

    # 4. Transactional rollback & single-page assembled work auto-detection (page_mode=None!) (H1 + H3 + R2-H4)
    # Also verify secondary non-BSB surface does NOT break primary-surface topology checks (R2-M1)
    orig_bytes = work_copy.read_bytes()
    orig_ov_bytes = overrides_path.read_bytes()
    res_fail = are.apply_review_export(
        mei_in=work_copy,
        payload={
            "meta": {"physical_bsb_stem": "bsb00023110_00102"},
            "zone_edits": {z1_id: {"action": "update", "ulx": 160, "uly": 260, "lrx": 810, "lry": 1110}},
            "facs_links": {m2_id: ""},
        },
        mei_out=work_copy,
        regen_accid_ges=True,
        run_gate=True,
        page_mode=None,  # Auto-inferred as assembled work via <mdiv decls="...">!
        zone_overrides_path=overrides_path,
    )
    assert res_fail["gate_passed"] is False
    assert res_fail["committed"] is False
    assert any("measure_zone" in e for e in res_fail["facsimile_rule_errors"])
    assert work_copy.read_bytes() == orig_bytes
    assert overrides_path.read_bytes() == orig_ov_bytes

    # Flat top-level zone_overrides.json is normalized without hiding existing entries (R2-M3)
    flat_ov = tmp_path / "flat_overrides.json"
    flat_ov.write_text(
        json.dumps({"bsb00023110_00099": {"z_keep": {"action": "add", "ulx": 1, "uly": 2, "lrx": 30, "lry": 40}}}),
        encoding="utf-8",
    )
    composed_flat = are._compose_zone_overrides_data(
        flat_ov,
        bsb_stem="bsb00023110_00102",
        zone_edits={z1_id: {"action": "update", "ulx": 160, "uly": 260, "lrx": 810, "lry": 1110}},
    )
    assert "z_keep" in composed_flat["pages"]["bsb00023110_00099"]
    assert z1_id in composed_flat["pages"]["bsb00023110_00102"]

    # Secondary non-primary surface does not trigger page_sequence error in _validate_assembled_facsimile_rules
    sec_surf_root = ET.parse(work_copy).getroot()
    facs_el = sec_surf_root.find(f".//{MEI}facsimile")
    ET.SubElement(facs_el, f"{MEI}surface", {XML_ID: "surface_secondary_1624", "n": "2", "corresp": "https://example.org/1624/p1"})
    assert are._validate_assembled_facsimile_rules(sec_surf_root) == []

    # Two-surface MEI without <pb> refuses surface-scoped system edit instead of falling back to system 1 (R2-H2)
    no_pb_mei = tmp_path / "no_pb_two_surf.mei"
    no_pb_root = ET.parse(work_copy).getroot()
    ET.SubElement(no_pb_root.find(f".//{MEI}facsimile"), f"{MEI}surface", {XML_ID: "surface_extra", "n": "2"})
    sec_no_pb = no_pb_root.find(f".//{MEI}section")
    for pb in list(sec_no_pb.findall(f"{MEI}pb")):
        sec_no_pb.remove(pb)
    no_pb_mei.write_text(ET.tostring(no_pb_root, encoding="unicode"), encoding="utf-8")
    with pytest.raises(are.ReviewApplyError, match="out of range"):
        are.apply_review_export(
            mei_in=no_pb_mei,
            payload={"meta": {"surface_id": "surface_extra"}, "system_mei_edits": {"1": m1_xml}},
            mei_out=tmp_path / "no_pb_out.mei",
            run_gate=False,
        )

    # 5. Negative controls: overlap, malformed XML, OOB zone, duplicate xml:id leave disk untouched
    with pytest.raises(are.ReviewApplyError, match="Overlapping"):
        are.apply_review_export(
            mei_in=work_copy,
            payload={"system_mei_edits": {"1": m1_xml}, "measure_mei_edits": {m1_id: m1_xml}},
            mei_out=tmp_path / "should_not_exist.mei",
            run_gate=False,
        )
    assert not (tmp_path / "should_not_exist.mei").exists()

    with pytest.raises(are.ReviewApplyError, match="malformed XML"):
        are.apply_review_export(
            mei_in=work_copy,
            payload={"measure_mei_edits": {m1_id: "<measure><unclosed>"}},
            mei_out=tmp_path / "bad_xml.mei",
            run_gate=False,
        )
    assert not (tmp_path / "bad_xml.mei").exists()

    with pytest.raises(are.ReviewApplyError, match="exceeds surface"):
        are.apply_review_export(
            mei_in=work_copy,
            payload={"zone_edits": {z1_id: {"action": "update", "ulx": 0, "uly": 0, "lrx": 99999, "lry": 500}}},
            mei_out=tmp_path / "oob.mei",
            run_gate=False,
        )
    assert not (tmp_path / "oob.mei").exists()

    dup_xml = m1_xml.replace(f'xml:id="{m1_id}"', f'xml:id="{m2_id}"', 1)
    with pytest.raises(are.ReviewApplyError, match="Duplicate xml:id"):
        are.apply_review_export(
            mei_in=work_copy,
            payload={"measure_mei_edits": {m1_id: dup_xml}},
            mei_out=tmp_path / "dup.mei",
            run_gate=False,
        )
    assert not (tmp_path / "dup.mei").exists()


def test_apply_review_exports_cli_dry_run_and_exclusive_destinations(tmp_path):
    import json
    import shutil
    import subprocess

    source = ROOT / "01_scheidt_tabulatura_nova_final/part1_14_canon_10_corr.mei"
    mei = tmp_path / source.name
    shutil.copyfile(source, mei)
    original = mei.read_bytes()
    root = ET.parse(mei).getroot()
    zone = root.find(f".//{MEI}zone")
    zone_id = zone.get(XML_ID)
    measure = root.find(f'.//{MEI}measure[@facs="#{zone_id}"]')
    payload = {
        "meta": {"workbench_version": 3, "physical_bsb_stem": "bsb00023110_00102"},
        "zone_edits": {
            zone_id: {
                "action": "update",
                "ulx": int(zone.get("ulx")) + 1,
                **{key: int(zone.get(key)) for key in ("uly", "lrx", "lry")},
            }
        },
    }
    review = tmp_path / "review.json"
    review.write_text(json.dumps(payload), encoding="utf-8")
    output = tmp_path / "out" / "trial.mei"
    overrides = tmp_path / "missing.json"
    command = [
        sys.executable, str(ROOT / "scripts/apply_review_exports.py"),
        "--mei", str(mei), "--review-json", str(review),
    ]

    for flags in ([], ["--dry-run"]):
        conflict = subprocess.run(
            command + ["--out", str(output), "--in-place", *flags],
            capture_output=True, text=True,
        )
        assert conflict.returncode == 2, conflict.stderr
        assert "not allowed with argument" in conflict.stderr
        assert mei.read_bytes() == original
        assert not output.parent.exists()
    missing_destination = subprocess.run(command, capture_output=True, text=True)
    assert missing_destination.returncode == 2

    preview = subprocess.run(
        command + ["--dry-run", "--out", str(output), "--zone-overrides", str(overrides)],
        capture_output=True, text=True,
    )
    assert preview.returncode == 0, preview.stderr + preview.stdout
    summary = json.loads(preview.stdout)
    assert summary["dry_run"] is True and summary["committed"] is False
    assert summary["gate_passed"] is True and summary["accid_ges"] is not None
    assert summary["zones_updated"] == 1
    assert summary["zone_overrides"]["entries"] == 1
    assert mei.read_bytes() == original
    assert not output.parent.exists()
    assert not overrides.exists()
    assert not list(tmp_path.glob(".*.lock"))

    # An unlinked measure is blocking in an assembled work, including during dry runs.
    payload["facs_links"] = {measure.get(XML_ID): ""}
    review.write_text(json.dumps(payload), encoding="utf-8")
    blocked = subprocess.run(command + ["--dry-run"], capture_output=True, text=True)
    assert blocked.returncode == 1, blocked.stderr + blocked.stdout
    failed = json.loads(blocked.stdout)
    assert failed["gate_passed"] is False and failed["facsimile_rule_errors"]
    assert mei.read_bytes() == original
    assert not overrides.exists()

    # --dry-run must still respect explicit --skip-gate and --skip-accid-ges flags.
    fast_dry = subprocess.run(
        command + ["--dry-run", "--skip-gate", "--skip-accid-ges"],
        capture_output=True, text=True,
    )
    assert fast_dry.returncode == 0, fast_dry.stderr + fast_dry.stdout
    fast_summary = json.loads(fast_dry.stdout)
    assert fast_summary["dry_run"] is True and fast_summary["committed"] is False
    assert fast_summary["gate_passed"] is None and fast_summary["accid_ges"] is None
    assert mei.read_bytes() == original


def test_v2_to_v3_browser_export_preserves_only_legacy_system_annotations(tmp_path):
    import json
    import subprocess

    mei = tmp_path / "two_systems.mei"
    mei.write_text(
        f'<mei xmlns="{MEI[1:-1]}"><music><body><mdiv><score><section>'
        '<measure xml:id="m1"/><annot xml:id="legacy_annot">Preserve</annot><measure xml:id="m2"/>'
        '<sb/><measure xml:id="m3"/><annot xml:id="native_annot">Delete</annot><measure xml:id="m4"/>'
        '</section></score></mdiv></body></music></mei>',
        encoding="utf-8",
    )
    measure_groups = [["m1", "m2"], ["m3", "m4"]]
    bundles = [
        {"system": i, "measures": [{"measure_id": mid, "measure_n": ""} for mid in mids]}
        for i, mids in enumerate(measure_groups, 1)
    ]
    measures, _, systems, _ = extract_edited_mei_details(mei, bundles)
    fixture_input = tmp_path / "fixture.json"
    fixture_input.write_text(json.dumps({
        "originals": {"measures": measures, "systems": systems},
        "measureGroups": measure_groups,
        "legacyFragment": systems[1].replace('<annot xml:id="legacy_annot">Preserve</annot>\n', ""),
        "nativeFragment": systems[2].replace('<annot xml:id="native_annot">Delete</annot>\n', ""),
    }), encoding="utf-8")
    review = tmp_path / "review_v3.json"
    subprocess.run(
        ["node", str(ROOT / "tests/js/review-workbench.test.mjs"), "--legacy-export-fixture",
         str(fixture_input), str(review)],
        check=True, capture_output=True, text=True,
    )
    payload = json.loads(review.read_text(encoding="utf-8"))
    assert payload["meta"]["workbench_version"] == 3
    assert payload["legacy_mei_edit_targets"] == {"systems": ["1"], "measures": []}
    assert "legacy_annot" not in payload["system_mei_edits"]["1"]
    assert "native_annot" not in payload["system_mei_edits"]["2"]

    applied = tmp_path / "applied.mei"
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/apply_review_exports.py"), "--mei", str(mei),
         "--review-json", str(review), "--out", str(applied), "--skip-accid-ges", "--skip-gate"],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(result.stdout)["system_mei_edits_applied"] == 2
    section = ET.parse(applied).find(f".//{MEI}section")
    assert section.find(f'{MEI}annot[@{XML_ID}="legacy_annot"]').text == "Preserve"
    assert section.find(f'{MEI}annot[@{XML_ID}="native_annot"]') is None
    assert section.find(f'{MEI}measure[@{XML_ID}="m1"]').get("label") == "v3 follow-up"


def test_stage_page_recrops_changed_mei_zone_with_surface_scaling(tmp_path):
    import json
    from PIL import Image

    stage_dir = tmp_path / "stage0"
    manifest = s0.run_stage0_on_pages(
        [25], corpus_dir=CORPUS, out_dir=stage_dir, render_crops=False, run_gate=False,
    )
    page = manifest["pages"][0]
    scan = tmp_path / "scan.jpg"
    Image.new("RGB", (1000, 1000), "ivory").save(scan)
    page["facs_image"] = str(scan)
    tree = ET.parse(page["stage0_mei"])
    surface = tree.find(f".//{MEI}surface")
    # Exercise non-zero origins and unequal horizontal and vertical scale factors.
    surface.attrib.update(ulx="-100", uly="-200", lrx="5900", lry="7800")
    original_mei = tmp_path / "baseline.mei"
    tree.write(original_mei, encoding="utf-8")
    page["facs_crops"] = render_3pane_review._crop_surface(
        surface, scan, page["zone_systems"], stage_dir, page["bsb_stem"],
    )
    (stage_dir / "stage0_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    crop_dir = tmp_path / "renders"
    out = tmp_path / "review.html"
    common = ["--page", "25", "--stage0-dir", str(stage_dir), "--out", str(out), "--render-dir", str(crop_dir)]
    assert render_3pane_review.main([*common, "--edited-mei", str(original_mei)]) == 0
    assert not (crop_dir / "facs_crops").exists()

    record = page["zone_systems"][0][0]
    zone = surface.find(f'{MEI}zone[@{XML_ID}="{record["zone_id"]}"]')
    zone.set("ulx", str(int(zone.get("ulx")) + 120))
    edited_mei = tmp_path / "edited.mei"
    tree.write(edited_mei, encoding="utf-8")
    assert render_3pane_review.main([*common, "--edited-mei", str(edited_mei)]) == 0
    recropped = crop_dir / "facs_crops" / f'{page["bsb_stem"]}_facs_m001.png'
    expected = (
        min(1000, round((int(zone.get("lrx")) + 100) / 6) + 25) -
        max(0, round((int(zone.get("ulx")) + 100) / 6) - 25),
        min(1000, round((int(zone.get("lry")) + 200) / 8) + 40) -
        max(0, round((int(zone.get("uly")) + 200) / 8) - 40),
    )
    with Image.open(recropped) as image:
        assert image.size == expected
    with Image.open(page["facs_crops"]["measure_pngs"][record["measure_id"]]) as cached:
        assert cached.size != expected
    text = out.read_text(encoding="utf-8")
    assert f'renders/facs_crops/{recropped.name}' in text
    assert '"render_mode": "page"' in text
    assert '"edited_mei_rel":' in text and '"out_html_rel":' in text and '"stage0_dir_rel":' in text
    assert 'data-code="mei"' in text
    for hook in ("import-btn", "save-status", "stale-drafts-banner", "filter-empty-state", "cli-handoff-cmd"):
        assert f'id="{hook}"' in text
    assert 'body[data-zones="edit"] .facs-zones-svg { touch-action: none; }' in text
    assert "Move adjacent edge" in text
    topbar = text.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]
    assert 'id="filter-select"' in topbar and 'id="inspector-row"' in topbar
    assert 'class="topbar-row row-settings"' not in topbar
    assert '</header>\n<nav class="settings-bar" id="settings-bar"' in text


def test_audio_topbar_layout_on_rendered_page(tmp_path):
    import re
    from lxml import html

    manifest = s0.run_stage0_on_pages(
        [25], corpus_dir=CORPUS, out_dir=tmp_path, render_crops=False, run_gate=False,
    )
    page = manifest["pages"][0]
    mei = Path(page["stage0_mei"])
    bundles = build_page_system_bundles(
        mei, printed_page=5, bsb_stem=page["bsb_stem"], zone_systems=page["zone_systems"],
    )
    out = build_3pane_review_html(
        title="Page 00025", bsb_stem=page["bsb_stem"], printed_page=5, bundles=bundles,
        raw_crops=None, edited_crops=None, raw_dsl_by_measure={}, gate_report={},
        out_html=tmp_path / "review.html", edited_mei_path=mei,
    )
    doc = html.fromstring(out.read_bytes())
    row, = doc.xpath('//header[@class="topbar"]/div[@id="audio-row"]')
    assert row.classes == {"topbar-row", "row-audio"}
    assert [group.xpath(".//*[@id]/@id") for group in row] == [
        ["audio-stop-btn", "audio-status", "audio-stale-badge"],
        ["audio-tempo-slider", "audio-tempo-pct", "audio-tempo-bpm", "audio-speed-seg"],
        ["audio-timbre-seg"], ["audio-loop-toggle", "audio-staves-wrap"],
    ]

    css = doc.findtext("head/style")
    row_rule = re.search(r"\.row-audio\s*\{([^}]+)\}", css)[1]
    # Keep the shared centered margins and horizontal gutter from .topbar-row.
    assert not re.search(r"\b(?:margin[^:]*|padding|padding-(?:inline[^:]*|left|right)):", row_rule)
    shared = re.search(r"\.topbar-row\s*\{([^}]+)\}", css)[1]
    assert all(rule in shared for rule in ("max-width: 1920px", "margin: 0 auto", "padding: 8px 16px", "flex-wrap: wrap"))
    assert not re.search(r"\.topbar-row:first-child\s*\{[^}]*(flex-wrap:\s*nowrap|padding:)", css)
    assert re.search(r'\.row-audio input\[type="checkbox"\]\s*\{\s*margin: 0;', css)
    assert re.search(r"#toggle-settings-btn, #toggle-audio-btn\s*\{[^}]*border:", css)
    assert "scroll-margin-top: calc(var(--topbar-height, 112px) + 12px)" in css


def test_rel_src_preserves_in_repo_symlink_for_http_serving(tmp_path):
    """_rel_src must keep in-repo symlinks inside the web root instead of dereferencing above it."""
    from ai_editorial_loop.review_3pane import _rel_src

    external_dir = tmp_path / "external_corpus" / "img"
    external_dir.mkdir(parents=True)
    real_img = external_dir / "bsb00023110_00082.jpg"
    real_img.write_bytes(b"jpg")

    repo_dir = tmp_path / "repo"
    corpus_dir = repo_dir / "01_scheidt_tabulatura_nova_bsb00023110"
    corpus_dir.mkdir(parents=True)
    symlink_img_dir = corpus_dir / "img"
    symlink_img_dir.symlink_to(external_dir)

    html_out = repo_dir / "validation" / "runs" / "work1" / "review.html"
    html_out.parent.mkdir(parents=True)

    rel = _rel_src(symlink_img_dir / "bsb00023110_00082.jpg", html_out)
    assert rel == "../../../01_scheidt_tabulatura_nova_bsb00023110/img/bsb00023110_00082.jpg"
    assert "external_corpus" not in rel


def test_extract_audio_data_ties_accid_ges_multipage_and_html_hooks(tmp_path):
    """Verify Verovio offline audio extraction across keyboard, open-score ties, circular repeats, and multi-page slices."""
    import json
    import re
    import render_3pane_review
    from PIL import Image
    from ai_editorial_loop.review_3pane import extract_audio_data

    def _bundles_for_measures(mei_path: Path, measure_ids: list[str] | None = None) -> list[dict]:
        root = ET.parse(mei_path).getroot()
        all_mids = [m.get(XML_ID, "") for m in root.findall(f".//{MEI}measure") if m.get(XML_ID)]
        mids = measure_ids if measure_ids is not None else all_mids
        return [{"system": 1, "measures": [{"measure_id": mid, "measure_n": str(i + 1)} for i, mid in enumerate(mids)]}]

    # 1. Keyboard page with @accid.ges (b4 flat -> MIDI 70) and OMR placeholder <instrDef midi.instrnum="0" midi.volume="77%"/> ignored -> Organ default
    mei_82 = ROOT / "validation/runs/part1_10_ach_du_feiner_reiter/stage3/bsb00023110_00082_stage3.mei"
    if mei_82.is_file():
        a82 = extract_audio_data(mei_82, _bundles_for_measures(mei_82))
        assert a82["has_audio"] is True
        assert a82["default_timbre"] == "organ"
        assert a82["encoded_program"] is None
        assert a82["encoded_instrument_label"] == ""
        assert len(a82["measures"]) == 28
        assert len(a82["notes"]) == 605
        assert [s["n"] for s in a82["staves"]] == [1, 2]
        by_id = {row[0]: row for row in a82["notes"]}
        assert by_id["egyeio2_s1_l1_n5"][5] == 70  # Bb4 via @accid.ges="f"

    # 2. Open-score canon with 16 contiguous <tie> chains -> 7-element continuation rows
    mei_c7 = ROOT / "01_scheidt_tabulatura_nova_final/part1_14_canon_07_corr.mei"
    a_c7 = extract_audio_data(mei_c7, _bundles_for_measures(mei_c7))
    assert a_c7["has_audio"] is True
    assert len(a_c7["staves"]) == 3
    tied_rows = [row for row in a_c7["notes"] if len(row) == 7]
    assert len(tied_rows) == 16

    # 3. Open circular-repeat tie (tstamp="0" endid="#q999mfk_s4_l1_n1", no startid) must NOT carry tie_prev
    mei_c10 = ROOT / "01_scheidt_tabulatura_nova_final/part1_14_canon_10_corr.mei"
    a_c10 = extract_audio_data(mei_c10, _bundles_for_measures(mei_c10))
    c10_by_id = {row[0]: row for row in a_c10["notes"]}
    assert len(c10_by_id["q999mfk_s4_l1_n1"]) == 6

    # 4. Multi-page assembled work slice: filter strictly to page-2 measures, preserve exact next-measure end_ms, and sever cross-page tie_prev
    import verovio
    mei_w1 = ROOT / "01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all_corr.mei"
    w1_root = ET.parse(mei_w1).getroot()
    w1_mids = [m.get(XML_ID, "") for m in w1_root.findall(f".//{MEI}measure") if m.get(XML_ID)]
    slice_mids = w1_mids[34:50]  # 16 measures starting mid-work
    a_slice = extract_audio_data(mei_w1, _bundles_for_measures(mei_w1, slice_mids))
    assert a_slice["has_audio"] is True
    assert set(a_slice["measures"].keys()) == set(slice_mids)
    assert all(row[1] in set(slice_mids) for row in a_slice["notes"])
    slice_note_ids = {row[0] for row in a_slice["notes"]}
    assert all(row[6] in slice_note_ids for row in a_slice["notes"] if len(row) == 7)
    tk_w1 = verovio.toolkit()
    tk_w1.setOptions({"breaks": "encoded", "expandNever": True})
    assert tk_w1.loadFile(str(mei_w1))
    tm_w1 = tk_w1.renderToTimemap({"includeMeasures": True, "includeRests": True})
    next_bar_ts = next(int(round(float(e["tstamp"]))) for e in tm_w1 if e.get("measureOn") == w1_mids[50])
    last_win = a_slice["measures"][slice_mids[-1]]
    assert last_win[1] == next_bar_ts

    # 4b. Trailing 128th note must NOT stretch a measure's timemap boundary beyond the next measureOn
    tiny_mei = tmp_path / "short_trailing_note.mei"
    tiny_mei.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>T</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef><staffGrp><staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="1" meter.unit="4"/></staffGrp></scoreDef>
    <section>
      <measure xml:id="m_short" n="1"><staff n="1"><layer n="1">
        <rest dur="8"/><rest dur="16"/><rest dur="32"/><rest dur="64"/><rest dur="128"/>
        <note xml:id="n_128" pname="c" oct="5" dur="128"/>
      </layer></staff></measure>
      <measure xml:id="m_next" n="2"><staff n="1"><layer n="1">
        <note xml:id="n_2" pname="d" oct="5" dur="4"/>
      </layer></staff></measure>
    </section>
  </score></mdiv></body></music>
</mei>""", encoding="utf-8")
    a_short = extract_audio_data(tiny_mei, _bundles_for_measures(tiny_mei, ["m_short"]))
    assert a_short["measures"]["m_short"] == [0, 500]
    assert len(a_short["notes"]) == 1 and a_short["notes"][0][0] == "n_128"
    assert a_short["notes"][0][4] < 40 and a_short["notes"][0][3] + a_short["notes"][0][4] <= 500

    # 5. Rendered HTML includes audio JSON payload, visible tempo/sound controls, and zero duplicate DOM IDs
    canon4 = ROOT / "01_scheidt_tabulatura_nova_final/part1_14_canon_04_corr.mei"
    fake_scan = tmp_path / "c4_scan.jpg"
    Image.new("RGB", (2800, 3800), "white").save(fake_scan)
    out_html = tmp_path / "canon04_audio.html"
    assert render_3pane_review.main([
        "--work-mei", str(canon4), "--work-page", "1",
        "--facs-image", str(fake_scan), "--out", str(out_html),
    ]) == 0
    txt = out_html.read_text(encoding="utf-8")
    for hook in (
        'id="review-audio-data"',
        'class="topbar-row row-audio" id="audio-row"',
        'id="toggle-audio-btn"',
        'id="audio-tempo-slider"',
        'id="audio-tempo-pct"',
        'id="audio-tempo-bpm"',
        'data-audio-speed="3"',
        'data-audio-timbre="piano"',
        'data-action="play-system"',
        'data-action="play-measure"',
    ):
        assert hook in txt, f"Missing expected audio UI hook: {hook}"
    audio_payload = json.loads(txt.split('id="review-audio-data">', 1)[1].split("</script>", 1)[0])
    assert audio_payload["has_audio"] is True and len(audio_payload["notes"]) > 0
    assert audio_payload["base_bpm"] == 120.0
    assert audio_payload["has_tempo_changes"] is False
    assert audio_payload["default_timbre"] == "organ"
    assert audio_payload["encoded_program"] == 19
    assert audio_payload["encoded_instrument_label"] == "Church organ (GM 19)"
    body_no_script = re.sub(r"<script\b[^>]*>[\s\S]*?</script>", "", txt)
    all_dom_ids = re.findall(r'(?<![\w-])id="([^"]+)"', body_no_script)
    assert len(all_dom_ids) == len(set(all_dom_ids))

    # 6. Encoded <tempo> and <instrDef> metadata extraction (single tempo, mid-page change, multi-page carry-over)
    tempo_mei = tmp_path / "tempo_and_instr.mei"
    tempo_mei.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>Tempo</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef><staffGrp><staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="2" meter.unit="4">
      <instrDef midi.channel="0" midi.instrnum="6"/>
    </staffDef></staffGrp></scoreDef>
    <section>
      <measure xml:id="tm1" n="1">
        <staff n="1"><layer n="1"><note xml:id="tn1" pname="c" oct="5" dur="4"/><note xml:id="tn2" pname="d" oct="5" dur="4"/></layer></staff>
        <tempo tstamp="1" midi.bpm="84">Andante</tempo>
      </measure>
      <measure xml:id="tm2" n="2">
        <staff n="1"><layer n="1"><note xml:id="tn3" pname="e" oct="5" dur="4"/><note xml:id="tn4" pname="f" oct="5" dur="4"/></layer></staff>
        <tempo tstamp="1" midi.bpm="144">Allegro</tempo>
      </measure>
      <measure xml:id="tm3" n="3">
        <staff n="1"><layer n="1"><note xml:id="tn5" pname="g" oct="5" dur="2"/></layer></staff>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>""", encoding="utf-8")
    a_full = extract_audio_data(tempo_mei, _bundles_for_measures(tempo_mei))
    assert a_full["base_bpm"] == 84.0
    assert a_full["has_tempo_changes"] is True
    assert a_full["default_timbre"] == "harpsichord"
    assert a_full["encoded_program"] == 6
    assert a_full["encoded_instrument_label"] == "Harpsichord (GM 6)"

    # Page slice starting at tm3 inherits 144 BPM from earlier measure and has no mid-page tempo change
    a_p2 = extract_audio_data(tempo_mei, _bundles_for_measures(tempo_mei, ["tm3"]))
    assert a_p2["base_bpm"] == 144.0
    assert a_p2["has_tempo_changes"] is False

    # Piano GM 0 on parent <staffGrp> <instrDef>
    piano_mei = tmp_path / "piano_instr.mei"
    piano_mei.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>Piano</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef><staffGrp>
      <instrDef midi.channel="0" midi.instrnum="0"/>
      <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="2" meter.unit="4"/>
    </staffGrp></scoreDef>
    <section>
      <measure xml:id="pm1" n="1">
        <staff n="1"><layer n="1"><note xml:id="pn1" pname="c" oct="5" dur="2"/></layer></staff>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>""", encoding="utf-8")
    a_piano = extract_audio_data(piano_mei, _bundles_for_measures(piano_mei))
    assert a_piano["default_timbre"] == "piano"
    assert a_piano["encoded_program"] == 0
    assert a_piano["encoded_instrument_label"] == "Piano (GM 0)"

    # Raw OMR MusicXML->MEI placeholder (<instrDef midi.instrnum="0" midi.volume="77%"/> on <staffGrp>) falls back to Organ
    omr_placeholder_mei = tmp_path / "omr_placeholder_instr.mei"
    omr_placeholder_mei.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>OMR</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef><staffGrp>
      <instrDef midi.channel="0" midi.instrnum="0" midi.volume="77%"/>
      <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="2" meter.unit="4"/>
    </staffGrp></scoreDef>
    <section>
      <measure xml:id="om1" n="1">
        <staff n="1"><layer n="1"><note xml:id="on1" pname="c" oct="5" dur="2"/></layer></staff>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>""", encoding="utf-8")
    a_omr = extract_audio_data(omr_placeholder_mei, _bundles_for_measures(omr_placeholder_mei))
    assert a_omr["default_timbre"] == "organ"
    assert a_omr["encoded_program"] is None
    assert a_omr["encoded_instrument_label"] == ""
