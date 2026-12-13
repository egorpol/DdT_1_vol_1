"""Tests for locale guard, deterministic multi-stage gate, context bundles, and 3-pane review HTML."""
from __future__ import annotations

import locale
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import stage0_prepass as s0
from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.dsl import MEI, XML_ID, mei_measure_to_dsl
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.locale_guard import c_locale_guard, ensure_c_locale, svg_has_locale_corruption
from ai_editorial_loop.review_3pane import build_3pane_review_html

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
