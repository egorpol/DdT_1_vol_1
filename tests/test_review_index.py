"""Tests for scripts/build_review_index.py (work-mode batch renderer and validation index)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import build_review_index as bri


def test_resolve_stage3_dir_mappings(tmp_path: Path):
    assert bri.resolve_stage3_dir("part1_01_wir_glaeuben_all", root=tmp_path) == (
        tmp_path / "validation" / "runs" / "pilot_a" / "stage3"
    )
    assert bri.resolve_stage3_dir("part1_14_canon_07", root=tmp_path) == (
        tmp_path / "validation" / "runs" / "part1_14_canones_aliquot" / "stage3"
    )
    assert bri.resolve_stage3_dir("part1_06_passamezzo", root=tmp_path) == (
        tmp_path / "validation" / "runs" / "part1_06_passamezzo" / "stage3"
    )
    assert bri.resolve_stage3_dir("part2_03_fuga", root=tmp_path) == (
        tmp_path / "validation" / "runs" / "part2_03_fuga" / "stage3"
    )


def _write_fake_workbench_html(
    path: Path,
    *,
    review_id: str,
    bsb_stem: str,
    unit_id: str,
    printed_page: int,
    surface_index: int = 1,
    total_systems: int = 4,
    total_bars: int = 18,
    gate_passed: bool = True,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "workbench_version": 3,
        "review_id": review_id,
        "edited_mei_rel": f"01_scheidt_tabulatura_nova_final/{unit_id}.mei",
        "out_html_rel": str(path),
        "stage0_dir_rel": "",
        "render_mode": "work",
        "bsb_stem": bsb_stem,
        "physical_bsb_stem": bsb_stem,
        "unit_id": unit_id,
        "printed_page": printed_page,
        "surface_index": surface_index,
        "total_systems": total_systems,
        "total_bars": total_bars,
        "total_zones": total_bars,
        "has_interactive_svg": True,
        "has_audio": True,
        "gate_passed": gate_passed,
        "gate_blocking_errors": 0 if gate_passed else 1,
        "gate_warnings": 1,
    }
    path.write_text(
        f"<!doctype html><html><body><script>window.__REVIEW_META__ = {json.dumps(meta)};</script></body></html>",
        encoding="utf-8",
    )


def test_collect_and_build_review_index_html(tmp_path: Path):
    val_dir = tmp_path / "validation"
    val_dir.mkdir(parents=True)
    manifest = {
        "works": [
            {
                "key": "part1_01_wir_glaeuben_all",
                "file": "01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all_corr.mei",
                "catalogue": "SSWV 102",
                "printed_page_range": {"from": "5", "to": "6"},
                "staff_roles": {"1": "organ_upper", "2": "organ_lower"},
                "editorial_status": "corrected",
                "review": {"date": "2026-12-14", "notes": "Verified <ok>"},
            },
            {
                "key": "part1_14_canon_02",
                "file": "01_scheidt_tabulatura_nova_final/part1_14_canon_02_corr.mei",
                "catalogue": "SSWV 116",
                "printed_page_range": {"from": "78", "to": "78"},
                "staff_roles": {"1": "tenor_1", "2": "tenor_2", "3": "tenor_3", "4": "tenor_4"},
                "editorial_status": "ai-audited-pending-human-review",
                "review": None,
            },
            {
                "key": "part2_03_fuga",
                "file": "01_scheidt_tabulatura_nova_final/part2_03_fuga_corr.mei",
                "catalogue": "SSWV 129",
                "printed_page_range": {"from": "99", "to": "99"},
                "staff_roles": {"1": "organ_upper", "2": "organ_lower"},
                "editorial_status": "ai-audited-pending-human-review",
                "review": None,
            },
        ]
    }
    (val_dir / "editorial-works.json").write_text(json.dumps(manifest), encoding="utf-8")

    _write_fake_workbench_html(
        tmp_path / "validation/runs/pilot_a/stage3/review_part1_01_wir_glaeuben_all_p01_00025.html",
        review_id="review_part1_01_wir_glaeuben_all_p01_00025",
        bsb_stem="bsb00023110_00025",
        unit_id="part1_01_wir_glaeuben_all_corr",
        printed_page=5,
        surface_index=1,
        total_bars=34,
    )
    _write_fake_workbench_html(
        tmp_path / "validation/runs/pilot_a/stage3/review_part1_01_wir_glaeuben_all_p02_00026.html",
        review_id="review_part1_01_wir_glaeuben_all_p02_00026",
        bsb_stem="bsb00023110_00026",
        unit_id="part1_01_wir_glaeuben_all_corr",
        printed_page=6,
        surface_index=2,
        total_bars=40,
    )
    _write_fake_workbench_html(
        tmp_path / "validation/runs/part1_14_canones_aliquot/stage3/review_part1_14_canon_02_p01_00098.html",
        review_id="review_part1_14_canon_02_p01_00098",
        bsb_stem="bsb00023110_00098",
        unit_id="part1_14_canon_02_corr",
        printed_page=78,
        surface_index=1,
        total_systems=1,
        total_bars=6,
    )
    _write_fake_workbench_html(
        tmp_path / "validation/runs/part2_03_fuga/stage3/review_part2_03_fuga_p01_00119.html",
        review_id="review_part2_03_fuga_p01_00119",
        bsb_stem="bsb00023110_00119",
        unit_id="part2_03_fuga_corr",
        printed_page=99,
        surface_index=1,
        total_bars=36,
    )

    out_html = tmp_path / "validation/runs/index.html"
    data = bri.collect_index_data(root=tmp_path, out_html=out_html)
    assert data["total_works"] == 3
    assert data["total_pages"] == 4
    assert data["total_bars"] == 34 + 40 + 6 + 36
    assert data["works"][0]["pages"][0]["href"] == "pilot_a/stage3/review_part1_01_wir_glaeuben_all_p01_00025.html"
    assert data["works"][1]["layout_label"] == "4 staves · open score"

    written = bri.build_review_index_html(data, out_html=out_html)
    html_text = written.read_text(encoding="utf-8")
    assert "Verified \\u003cok\\u003e" in html_text
    assert "ddt-01-review-v2:" in html_text
    assert "Part I (3p)" in html_text
    assert "Part II (1p)" in html_text

    # Verify inline JS parses cleanly with Node.js.
    scripts = re.findall(r"<script>(.*?)</script>", html_text, re.S)
    assert len(scripts) == 1
    js_file = tmp_path / "index_inline.js"
    js_file.write_text(scripts[0], encoding="utf-8")
    proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_cleanup_legacy_part1_htmls(tmp_path: Path):
    val_dir = tmp_path / "validation"
    val_dir.mkdir(parents=True)
    manifest = {
        "works": [
            {"key": "part1_01_wir_glaeuben_all", "file": "a.mei"},
            {"key": "part1_02_io_son_ferito", "file": "b.mei"},
        ]
    }
    (val_dir / "editorial-works.json").write_text(json.dumps(manifest), encoding="utf-8")

    p1 = tmp_path / "validation/runs/pilot_a"
    (p1 / "stage3").mkdir(parents=True)
    (p1 / "review_00025_stage3.html").write_text("old", encoding="utf-8")
    (p1 / "review_00025_stage0.html").write_text("old0", encoding="utf-8")
    (p1 / "review_00025_stage3_edited_renders").mkdir()
    (p1 / "review_00025_stage3_edited_renders/a.png").write_bytes(b"x")
    keep_work = p1 / "stage3/review_part1_01_wir_glaeuben_all_p01_00025.html"
    keep_work.write_text("new", encoding="utf-8")
    keep_mei = p1 / "stage3/bsb00023110_00025_stage3.mei"
    keep_mei.write_text("<mei/>", encoding="utf-8")

    res = bri.cleanup_legacy_part1_htmls(root=tmp_path)
    assert res == {"removed_html": 2, "removed_dirs": 1}
    assert not (p1 / "review_00025_stage3.html").exists()
    assert not (p1 / "review_00025_stage0.html").exists()
    assert not (p1 / "review_00025_stage3_edited_renders").exists()
    assert keep_work.is_file()
    assert keep_mei.is_file()


def test_review_index_system_pass_and_tracked_page_reviews(tmp_path: Path):
    val_dir = tmp_path / "validation"
    val_dir.mkdir(parents=True)
    manifest = {
        "works": [
            {
                "key": "part1_01_wir_glaeuben_all",
                "file": "01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all_corr.mei",
                "catalogue": "SSWV 102",
                "printed_page_range": {"from": "5", "to": "5"},
                "staff_roles": {"1": "organ_upper", "2": "organ_lower"},
                "editorial_status": "corrected",
                "review": {"date": "2026-12-14", "notes": "Verified"},
            },
            {
                "key": "part1_02_io_son_ferito",
                "file": "01_scheidt_tabulatura_nova_final/part1_02_io_son_ferito_corr.mei",
                "catalogue": "SSWV 103",
                "printed_page_range": {"from": "11", "to": "13"},
                "staff_roles": {"1": "organ_upper", "2": "organ_lower"},
                "editorial_status": "ai-audited-pending-human-review",
                "review": None,
                "page_reviews": {
                    "bsb00023110_00031": {
                        "review_id": "review_part1_02_io_son_ferito_p01_00031",
                        "printed_page": 11,
                        "reviewer": "Egor Polyakov",
                        "date": "2026-12-17",
                        "status": "pass",
                        "systems_passed": 7,
                        "systems_total": 7,
                        "bars_total": 38,
                        "issues": 0,
                        "mei_edits": 0,
                    }
                },
            },
            {
                "key": "part1_14_canon_06",
                "file": "01_scheidt_tabulatura_nova_final/part1_14_canon_06_corr.mei",
                "catalogue": "SSWV 120",
                "printed_page_range": {"from": "80", "to": "80"},
                "staff_roles": {"1": "cantus", "2": "tenor", "3": "bassus"},
                "editorial_status": "ai-audited-pending-human-review",
                "review": None,
            },
        ]
    }
    (val_dir / "editorial-works.json").write_text(json.dumps(manifest), encoding="utf-8")

    _write_fake_workbench_html(
        tmp_path / "validation/runs/pilot_a/stage3/review_part1_01_wir_glaeuben_all_p01_00025.html",
        review_id="review_part1_01_wir_glaeuben_all_p01_00025",
        bsb_stem="bsb00023110_00025",
        unit_id="part1_01_wir_glaeuben_all_corr",
        printed_page=5,
        surface_index=1,
        total_systems=6,
        total_bars=34,
    )
    _write_fake_workbench_html(
        tmp_path / "validation/runs/part1_02_io_son_ferito/stage3/review_part1_02_io_son_ferito_p01_00031.html",
        review_id="review_part1_02_io_son_ferito_p01_00031",
        bsb_stem="bsb00023110_00031",
        unit_id="part1_02_io_son_ferito_corr",
        printed_page=11,
        surface_index=1,
        total_systems=7,
        total_bars=38,
    )
    _write_fake_workbench_html(
        tmp_path / "validation/runs/part1_02_io_son_ferito/stage3/review_part1_02_io_son_ferito_p02_00032.html",
        review_id="review_part1_02_io_son_ferito_p02_00032",
        bsb_stem="bsb00023110_00032",
        unit_id="part1_02_io_son_ferito_corr",
        printed_page=12,
        surface_index=2,
        total_systems=7,
        total_bars=29,
    )
    _write_fake_workbench_html(
        tmp_path / "validation/runs/part1_02_io_son_ferito/stage3/review_part1_02_io_son_ferito_p03_00033.html",
        review_id="review_part1_02_io_son_ferito_p03_00033",
        bsb_stem="bsb00023110_00033",
        unit_id="part1_02_io_son_ferito_corr",
        printed_page=13,
        surface_index=3,
        total_systems=7,
        total_bars=30,
    )
    _write_fake_workbench_html(
        tmp_path / "validation/runs/part1_14_canones_aliquot/stage3/review_part1_14_canon_06_p01_00100.html",
        review_id="review_part1_14_canon_06_p01_00100",
        bsb_stem="bsb00023110_00100",
        unit_id="part1_14_canon_06_corr",
        printed_page=80,
        surface_index=1,
        total_systems=3,
        total_bars=14,
    )

    out_html = tmp_path / "validation/runs/index.html"
    data = bri.collect_index_data(root=tmp_path, out_html=out_html)
    io_pages = data["works"][1]["pages"]
    assert io_pages[0]["tracked_review"]["status"] == "pass"
    assert io_pages[0]["tracked_review"]["systems_passed"] == 7
    assert io_pages[1]["tracked_review"] is None

    written = bri.build_review_index_html(data, out_html=out_html)
    html_text = written.read_text(encoding="utf-8")
    data_match = re.search(r'<script type="application/json" id="review-index-data">(.*?)</script>', html_text, re.S)
    script_match = re.search(r"<script>(.*?)</script>", html_text, re.S)
    assert data_match and script_match

    # Execute the generated index script in Node.js across localStorage scenarios.
    runner = tmp_path / "run_index_scenarios.mjs"
    runner.write_text(
        r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const indexDataJson = fs.readFileSync(process.argv[2], 'utf8');
const scriptCode = fs.readFileSync(process.argv[3], 'utf8');

function runScenario(storageMap) {
  const makeEl = (id) => ({
    id,
    textContent: id === 'review-index-data' ? indexDataJson : '',
    innerHTML: '',
    href: '',
    classes: new Set(),
    classList: {
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      toggle(c, force) { if (force) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); },
      _s: null,
    },
    addEventListener() {},
  });
  const ids = [
    'review-index-data', 'file-origin-banner', 'parts-container', 'empty-state',
    'sum-systems', 'sum-bars', 'sum-pages-done', 'sum-issues', 'sum-edits',
    'next-page-btn', 'part-filter', 'status-filter', 'search-input',
  ];
  const els = Object.fromEntries(ids.map((id) => {
    const el = makeEl(id);
    el.classList._s = el.classes;
    return [id, el];
  }));
  const context = {
    window: { location: { protocol: 'http:' }, addEventListener() {} },
    document: {
      hidden: false,
      getElementById: (id) => els[id] || null,
      querySelectorAll: () => [],
      addEventListener() {},
    },
    localStorage: {
      getItem: (k) => (Object.prototype.hasOwnProperty.call(storageMap, k) ? storageMap[k] : null),
    },
    console,
  };
  vm.runInNewContext(scriptCode, context);
  return els;
}

// Scenario 1: Empty localStorage -> corrected work (p.5) + tracked page_review (p.11) both count as done.
{
  const els = runScenario({});
  assert.equal(els['sum-pages-done'].textContent, 'Pages complete: 2 / 5');
  assert.equal(els['sum-systems'].textContent, 'Systems: 13 / 30');
  assert.equal(els['sum-bars'].textContent, 'Bars: 72 / 145');
  assert.equal(els['next-page-btn'].textContent, 'Next unreviewed: Part I, No. 2 · p. 12 →');
  assert.match(els['parts-container'].innerHTML, /1\/3 pages passed/);
}

// Scenario 2: System-level Pass in localStorage (3/3 on Canon 6, 3/7 partial on p.12, 0 bar grades).
{
  const canonKey = 'ddt-01-review-v2:bsb00023110_00100:part1_14_canon_06_corr:review_part1_14_canon_06_p01_00100';
  const p12Key = 'ddt-01-review-v2:bsb00023110_00032:part1_02_io_son_ferito_corr:review_part1_02_io_son_ferito_p02_00032';
  const els = runScenario({
    [canonKey]: JSON.stringify({
      grades: {},
      system_grades: { '1': { grade: 'pass' }, '2': { grade: 'pass' }, '3': { grade: 'pass' } },
      measure_mei_edits: {},
      system_mei_edits: {},
      zone_edits: {},
      facs_links: {},
    }),
    [p12Key]: JSON.stringify({
      grades: {},
      system_grades: { '1': { grade: 'pass' }, '2': { grade: 'pass' }, '3': { grade: 'pass' } },
      measure_mei_edits: {},
      system_mei_edits: {},
      zone_edits: {},
      facs_links: {},
    }),
  });
  assert.equal(els['sum-pages-done'].textContent, 'Pages complete: 3 / 5');
  assert.equal(els['sum-systems'].textContent, 'Systems: 19 / 30');
  assert.match(els['parts-container'].innerHTML, /all pages passed ✓/);
  assert.match(els['parts-container'].innerHTML, /3\/7s/);
  assert.equal(els['next-page-btn'].textContent, 'Next unreviewed: Part I, No. 2 · p. 12 →');
}

// Scenario 3: Local minor issue on a tracked-pass page (p.11) overrides done and surfaces under issues.
{
  const p11Key = 'ddt-01-review-v2:bsb00023110_00031:part1_02_io_son_ferito_corr:review_part1_02_io_son_ferito_p01_00031';
  const els = runScenario({
    [p11Key]: JSON.stringify({
      grades: {},
      system_grades: { '1': { grade: 'minor', note: 'check tie' } },
      measure_mei_edits: {},
      system_mei_edits: {},
      zone_edits: {},
      facs_links: {},
    }),
  });
  assert.equal(els['sum-pages-done'].textContent, 'Pages complete: 1 / 5');
  assert.equal(els['sum-issues'].textContent, 'Issues: 1');
  assert.equal(els['next-page-btn'].textContent, 'Next unreviewed: Part I, No. 2 · p. 11 →');
  assert.match(els['parts-container'].innerHTML, /st-minor/);
}
""",
        encoding="utf-8",
    )
    data_file = tmp_path / "index_data.json"
    js_file = tmp_path / "index_script.js"
    data_file.write_text(data_match.group(1), encoding="utf-8")
    js_file.write_text(script_match.group(1), encoding="utf-8")
    proc = subprocess.run(
        ["node", str(runner), str(data_file), str(js_file)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
