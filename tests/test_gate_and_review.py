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
    # Embedded script JSON must never contain raw </script> or <!--
    script_payload = txt.split('id="review-orig-mei-data">', 1)[1].split("</script>", 1)[0]
    assert "</script>" not in script_payload
    assert "<!--" not in script_payload
    assert "Chri" in script_payload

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
