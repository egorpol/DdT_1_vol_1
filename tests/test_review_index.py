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


def test_format_layout_label():
    pedaliter = {"1": "organ_upper", "2": "organ_lower", "3": "organ_pedal"}
    assert bri.format_layout_label(pedaliter) == "3 staves · organ (pedaliter)"
    assert bri.format_layout_label({"3": "organ_pedal", "1": "organ_upper", "2": "organ_lower"}) == (
        "3 staves · organ (pedaliter)"
    )
    assert bri.format_layout_label({"2": "organ_lower", "1": "organ_upper"}) == "2 staves · keyboard"
    assert bri.format_layout_label({"1": "keyboard_upper", "2": "keyboard_lower"}) == "2 staves · keyboard"
    assert bri.format_layout_label({"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"}) == "4 staves · open score"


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
    assert io_pages[0]["surface_id"] == ""
    assert io_pages[0]["physical_bsb_stem"] == "bsb00023110_00031"
    assert io_pages[0]["edited_mei_rel"].endswith("/part1_02_io_son_ferito_corr.mei")

    written = bri.build_review_index_html(data, out_html=out_html)
    html_text = written.read_text(encoding="utf-8")
    assert 'id="export-all-btn"' in html_text
    assert 'id="sum-disk-sync"' in html_text
    assert ".venv/bin/python scripts/review_server.py" in html_text
    assert "--review-bundle validation/runs/local_review_state.json" in html_text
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

function runScenario(storageMap, { fetch, protocol = 'http:' } = {}) {
  const listeners = new Map();
  const downloads = [];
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
    addEventListener(type, cb) { listeners.set(id + ':' + type, cb); },
  });
  const ids = [
    'review-index-data', 'file-origin-banner', 'parts-container', 'empty-state',
    'sum-systems', 'sum-bars', 'sum-pages-done', 'sum-issues', 'sum-edits',
    'next-page-btn', 'part-filter', 'status-filter', 'search-input', 'sum-disk-sync', 'export-all-btn',
  ];
  const els = Object.fromEntries(ids.map((id) => {
    const el = makeEl(id);
    el.classList._s = el.classes;
    return [id, el];
  }));
  const context = {
    window: { location: { protocol }, addEventListener() {} },
    document: {
      hidden: false,
      getElementById: (id) => els[id] || null,
      querySelectorAll: () => [],
      addEventListener(type, cb) { listeners.set(type, cb); },
      createElement: () => ({ click() { downloads.push(this); } }),
    },
    localStorage: {
      getItem: (k) => (Object.prototype.hasOwnProperty.call(storageMap, k) ? storageMap[k] : null),
    },
    console,
    fetch,
    Blob,
    URL,
  };
  els['sum-disk-sync'].classList.add('is-hidden');
  context.URL = { createObjectURL(blob) { return blob; }, revokeObjectURL() {} };
  vm.runInNewContext(scriptCode, context);
  els.dispatch = (event) => listeners.get(event)();
  els.downloads = downloads;
  return els;
}

// Scenario 1: Empty localStorage -> corrected work (p.5) + tracked page_review (p.11) both count as done.
{
  const els = runScenario({});
  assert.equal(els['sum-pages-done'].textContent, 'Pages complete: 2 / 5');
  assert.equal(els['sum-systems'].textContent, 'Systems: 13 / 30');
  assert.equal(els['sum-bars'].textContent, 'Bars: 0 / 145');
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

// Scenario 4: Merge disk and browser reviews, backfill once and export every active page.
{
  const p11 = 'ddt-01-review-v2:bsb00023110_00031:part1_02_io_son_ferito_corr:review_part1_02_io_son_ferito_p01_00031';
  const p12 = 'ddt-01-review-v2:bsb00023110_00032:part1_02_io_son_ferito_corr:review_part1_02_io_son_ferito_p02_00032';
  const p13 = 'ddt-01-review-v2:bsb00023110_00033:part1_02_io_son_ferito_corr:review_part1_02_io_son_ferito_p03_00033';
  const canon = 'ddt-01-review-v2:bsb00023110_00100:part1_14_canon_06_corr:review_part1_14_canon_06_p01_00100';
  const old = '2026-12-17T01:00:00.000Z';
  const recent = '2026-12-18T01:00:00.000Z';
  const disk = {
    [p11]: { saved_utc: recent, system_grades: { 1: { grade: 'minor' } } },
    [p12]: { saved_utc: recent, system_grades: { 1: { grade: 'major', note: 'disk newer' } } },
    [p13]: { saved_utc: old, system_grades: { 1: { grade: 'minor' } } },
  };
  const calls = [];
  const els = runScenario({
    [p11]: JSON.stringify({ system_grades: { 1: { grade: 'pass', note: 'untimestamped local' } } }),
    [p12]: JSON.stringify({ saved_utc: old, system_grades: { 1: { grade: 'pass' } } }),
    [p13]: JSON.stringify({ saved_utc: recent, facs_links: { m1: '' } }),
    [canon]: JSON.stringify({
      saved_utc: recent,
      measure_mei_edits: { m1: '<measure/>' },
      mei_edit_baselines: { measures: { m1: 'baseline' } },
    }),
  }, {
    async fetch(url, options) {
      assert.equal(url, '/api/review-state');
      calls.push(options.method || 'GET');
      if (options.method === 'POST') {
        const body = JSON.parse(options.body);
        assert.equal(body.mode, 'merge');
        assert.deepEqual(Object.keys(body.entries).sort(), [p13, canon].sort());
        Object.assign(disk, body.entries);
        return { ok: true, json: async () => ({ server: true, ok: true }) };
      }
      assert.equal(options.cache, 'no-store');
      return { ok: true, json: async () => ({
        server: true, format_version: 1, kind: 'review-workbench-bundle', entries: { ...disk },
      }) };
    },
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(calls, ['GET', 'POST', 'GET']);
  assert.equal(els['sum-disk-sync'].textContent, 'Disk synced · 4 reviews');
  assert.equal(els['sum-disk-sync'].classList.contains('pass'), true);
  assert.equal(els['sum-issues'].textContent, 'Issues: 2');
  assert.equal(els['sum-edits'].textContent, 'Pending edits: 2');
  assert.equal(els['export-all-btn'].textContent, 'Export All Reviews (4)');

  await els.dispatch('export-all-btn:click');
  const [download] = els.downloads;
  assert.match(download.download, /^ddt1_reviews_bundle_\d{8}_\d{6}\.json$/);
  const raw = await download.href.text();
  assert.ok(raw.endsWith('\n'));
  const bundle = JSON.parse(raw);
  assert.equal(bundle.format_version, 1);
  assert.equal(bundle.kind, 'review-workbench-bundle');
  assert.equal(bundle.source, 'index_export');
  assert.deepEqual(Object.keys(bundle.entries).sort(), [p11, p12, p13, canon].sort());
  assert.equal(bundle.entries[p11].system_grades[1].note, 'untimestamped local');
  assert.equal(bundle.entries[p12].system_grades[1].note, 'disk newer');
  assert.deepEqual(bundle.entries[p13].facs_links, { m1: '' });
  assert.equal(bundle.entries[canon].mei_edit_baselines.measures.m1, 'baseline');
  assert.equal(bundle.entries[canon].meta.surface_index, 1);
  assert.equal(bundle.entries[canon].meta.physical_bsb_stem, 'bsb00023110_00100');
  assert.match(bundle.entries[canon].meta.edited_mei_rel, /part1_14_canon_06_corr\.mei$/);
  assert.equal(els['export-all-btn'].textContent, 'Exported 4 reviews');

  delete disk[p12];
  els.dispatch('visibilitychange');
  await new Promise((resolve) => setImmediate(resolve));
  assert.deepEqual(calls, ['GET', 'POST', 'GET', 'GET']);
  assert.equal(els['sum-disk-sync'].textContent, 'Disk synced · 3 reviews');
  assert.equal(els['sum-issues'].textContent, 'Issues: 1');
  assert.equal(els['export-all-btn'].textContent, 'Export All Reviews (4)');
}

// Scenario 5: Newer local clear beats older disk entry; unresolved pass+note blocks completion.
{
  const p12 = 'ddt-01-review-v2:bsb00023110_00032:part1_02_io_son_ferito_corr:review_part1_02_io_son_ferito_p02_00032';
  const canon = 'ddt-01-review-v2:bsb00023110_00100:part1_14_canon_06_corr:review_part1_14_canon_06_p01_00100';
  const old = '2026-12-17T01:00:00.000Z';
  const recent = '2026-12-18T01:00:00.000Z';
  const disk = {
    [p12]: { saved_utc: old, system_grades: { 1: { grade: 'minor', note: 'stale disk issue' } } },
  };
  let postedBody = null;
  const els = runScenario({
    [p12]: JSON.stringify({ saved_utc: recent, grades: {}, system_grades: {} }),
    [canon]: JSON.stringify({
      saved_utc: recent,
      system_grades: {
        1: { grade: 'pass', note: 'checked against scan' },
        2: { grade: 'pass', note: '' },
        3: { grade: 'pass', note: '' },
      },
    }),
  }, {
    async fetch(_url, options) {
      if (options.method === 'POST') {
        postedBody = JSON.parse(options.body);
        for (const [k, v] of Object.entries(postedBody.entries)) {
          if (v.clear) delete disk[k];
          else disk[k] = v;
        }
        return { ok: true, json: async () => ({ server: true, ok: true }) };
      }
      return { ok: true, json: async () => ({
        server: true, format_version: 1, kind: 'review-workbench-bundle', entries: { ...disk },
      }) };
    },
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(postedBody.entries[p12].clear, true);
  assert.equal(postedBody.entries[p12].saved_utc, recent);
  assert.equal(els['sum-issues'].textContent, 'Issues: 1');
  assert.equal(els['sum-pages-done'].textContent, 'Pages complete: 2 / 5');
  assert.equal(els['export-all-btn'].textContent, 'Export All Reviews (1)');
  await els.dispatch('export-all-btn:click');
  const bundle = JSON.parse(await els.downloads[0].href.text());
  assert.deepEqual(Object.keys(bundle.entries), [canon]);
}

// Scenario 5b: pass+note with note_resolved:true is not blocking.
{
  const canon = 'ddt-01-review-v2:bsb00023110_00100:part1_14_canon_06_corr:review_part1_14_canon_06_p01_00100';
  const els = runScenario({
    [canon]: JSON.stringify({
      system_grades: {
        1: { grade: 'pass', note: 'checked against scan', note_resolved: true },
        2: { grade: 'pass', note: '' },
        3: { grade: 'pass', note: '' },
      },
    }),
  });
  assert.equal(els['sum-issues'].textContent, 'Issues: 0');
  assert.equal(els['sum-pages-done'].textContent, 'Pages complete: 3 / 5');
}

// Scenario 6: file:// and an ordinary static server both leave sync inactive.
for (const [protocol, expectedCalls] of [['file:', 0], ['http:', 1]]) {
  let calls = 0;
  const els = runScenario({}, { protocol, async fetch() { calls++; return { ok: false }; } });
  await new Promise((resolve) => setImmediate(resolve));
  els.dispatch('visibilitychange');
  assert.equal(calls, expectedCalls);
  assert.equal(els['sum-disk-sync'].classList.contains('is-hidden'), true);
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


def test_python_js_review_classification_parity(tmp_path: Path):
    from edition_pipeline.review_status import classify_page_review

    sys.path.insert(0, str(ROOT / "scripts"))
    data = {
        "edition": "parity",
        "total_works": 1,
        "total_pages": 1,
        "total_systems": 2,
        "total_bars": 2,
        "works": [{
            "key": "parity_work",
            "part_key": "part1",
            "part_label": "Part I",
            "part_subtitle": "",
            "label": "Parity",
            "title": "Parity",
            "catalogue": "",
            "mei_file": "parity.mei",
            "page_range": "p. 1",
            "layout_label": "2 staves · keyboard",
            "editorial_status": "ai-audited-pending-human-review",
            "review_note": "",
            "review_date": "",
            "review_tier": "ai-audited",
            "acceptance_state": "unreviewed",
            "pages": [{
                "page_idx": 1,
                "printed_page": 1,
                "bsb_stem": "parity",
                "physical_bsb_stem": "parity",
                "unit_id": "parity_work_corr",
                "review_id": "review_parity",
                "surface_id": "",
                "edited_mei_rel": "parity.mei",
                "href": "parity.html",
                "total_systems": 2,
                "total_bars": 2,
                "tracked_review": None,
                "mei_sha256": "abc",
                "measure_target_hashes": {"m1": "h1", "m2": "h2"},
                "system_target_hashes": {"1": "s1", "2": "s2"},
                "gate_passed": True,
                "gate_blocking_errors": 0,
                "gate_warnings": 0,
            }],
            "total_bars": 2,
            "total_systems": 2,
            "all_gate_passed": True,
        }],
    }
    out_html = tmp_path / "index.html"
    bri.build_review_index_html(data, out_html=out_html)
    html_text = out_html.read_text(encoding="utf-8")
    script = re.search(r"<script>(.*?)</script>", html_text, re.S).group(1)
    fixtures = [
        {"name": "unreviewed", "saved": {}},
        {"name": "system", "saved": {"system_grades": {"1": {"grade": "pass"}, "2": {"grade": "pass"}}}},
        {"name": "manual-bars", "saved": {"grades": {
            "m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "manual"},
            "m2": {"grade": "pass", "target_sha256": "h2", "grading_method": "manual"},
        }}},
        {"name": "bulk-only", "saved": {"grades": {
            "m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "bulk_pass"},
            "m2": {"grade": "pass", "target_sha256": "h2", "grading_method": "bulk_pass"},
        }}},
        {"name": "unresolved-note", "saved": {"grades": {"m1": {"grade": "pass", "note": "check", "target_sha256": "h1"}}}},
        {"name": "resolved-note", "saved": {"grades": {
            "m1": {"grade": "pass", "note": "check", "note_resolved": True, "target_sha256": "h1"},
            "m2": {"grade": "pass", "target_sha256": "h2"},
        }}},
        {"name": "stale", "saved": {"grades": {"m1": {"grade": "pass", "target_sha256": "old"}}}},
        {"name": "minor", "saved": {"grades": {"m1": {"grade": "minor", "target_sha256": "h1"}}}},
    ]
    runner = tmp_path / "parity.mjs"
    runner.write_text(
        """
import fs from 'node:fs';
import vm from 'node:vm';
const script = fs.readFileSync(process.argv[2], 'utf8');
const fixtures = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const context = {
  window: { location: { protocol: 'file:' }, addEventListener() {}, __REVIEW_INDEX_INTERNALS__: null },
  document: {
    hidden: false,
    getElementById: (id) => ({
      id, textContent: id === 'review-index-data' ? JSON.stringify({works:[]}) : '',
      innerHTML: '', classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      addEventListener() {},
    }),
    querySelectorAll: () => [],
    addEventListener() {},
    createElement: () => ({ click() {} }),
  },
  localStorage: { getItem: () => null },
  console,
};
context.window.document = context.document;
vm.runInNewContext(script, context);
const internals = context.window.__REVIEW_INDEX_INTERNALS__;
const page = {
  total_bars: 2, total_systems: 2, mei_sha256: 'abc',
  measure_target_hashes: { m1: 'h1', m2: 'h2' },
  system_target_hashes: { 1: 's1', 2: 's2' },
  tracked_review: null,
};
const work = { editorial_status: 'ai-audited-pending-human-review', mei_sha256: 'abc' };
const out = fixtures.map((fx) => {
  const prog = internals.readPageProgress(fx.saved, page);
  const ev = internals.evaluatePageState(work, page, prog, fx.saved);
  return { name: fx.name, acceptance_state: ev.acceptance_state, review_tier: ev.review_tier, isDone: ev.isDone, effBars: ev.effBars };
});
process.stdout.write(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    script_path = tmp_path / "index.js"
    fixtures_path = tmp_path / "fixtures.json"
    script_path.write_text(script, encoding="utf-8")
    fixtures_path.write_text(json.dumps(fixtures), encoding="utf-8")
    proc = subprocess.run(["node", str(runner), str(script_path), str(fixtures_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    js_rows = {row["name"]: row for row in json.loads(proc.stdout)}
    page = data["works"][0]["pages"][0]
    for fx in fixtures:
        saved = fx["saved"]
        py = classify_page_review(
            total_bars=2,
            total_systems=2,
            grades=saved.get("grades") or {},
            system_grades=saved.get("system_grades") or {},
            measure_target_hashes=page["measure_target_hashes"],
            system_target_hashes=page["system_target_hashes"],
            mei_sha256="abc",
        )
        js = js_rows[fx["name"]]
        assert js["acceptance_state"] == py["acceptance_state"], (fx["name"], js, py)
        assert js["review_tier"] == py["review_tier"], (fx["name"], js, py)


TWO_PAGE_INDEX_MEI = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile>
      <surface xml:id="s1"><graphic target="bsb00023110_00025.jpg"/></surface>
      <surface xml:id="s2"><graphic target="bsb00023110_00026.jpg"/></surface>
    </facsimile>
    <body><mdiv><score>
      <scoreDef><staffGrp><staffDef n="1" clef.shape="G" clef.line="2"/></staffGrp></scoreDef>
      <section>
        <pb n="1" facs="#s1"/>
        <measure xml:id="m1" n="1"><staff n="1"><layer n="1"><note pname="c" oct="4" dur="4"/></layer></staff></measure>
        <pb n="2" facs="#s2"/>
        <measure xml:id="m2" n="2"><staff n="1"><layer n="1"><note pname="d" oct="4" dur="4"/></layer></staff></measure>
      </section>
    </score></mdiv></body>
  </music>
</mei>
"""


def test_incomplete_html_never_earns_proofread(tmp_path: Path):
    val_dir = tmp_path / "validation"
    val_dir.mkdir(parents=True)
    mei_rel = "work_corr.mei"
    (tmp_path / mei_rel).write_text(TWO_PAGE_INDEX_MEI, encoding="utf-8")
    (val_dir / "editorial-works.json").write_text(json.dumps({"works": [{
        "key": "part1_01_wir_glaeuben_all",
        "file": mei_rel,
        "printed_page_range": {"from": "5", "to": "6"},
        "staff_roles": {"1": "organ_upper"},
        "editorial_status": "ai-audited-pending-human-review",
    }]}), encoding="utf-8")
    _write_fake_workbench_html(
        tmp_path / "validation/runs/pilot_a/stage3/review_part1_01_wir_glaeuben_all_p01_00025.html",
        review_id="review_part1_01_wir_glaeuben_all_p01_00025",
        bsb_stem="bsb00023110_00025",
        unit_id="part1_01_wir_glaeuben_all_corr",
        printed_page=5,
        surface_index=1,
        total_systems=1,
        total_bars=1,
    )
    data = bri.collect_index_data(root=tmp_path, out_html=tmp_path / "validation/runs/index.html")
    pages = data["works"][0]["pages"]
    assert len(pages) == 2
    assert pages[1]["rendered"] is False
    assert pages[1]["href"] == ""
    assert data["works"][0]["review_tier"] != "human-proofread"
    html = bri.build_review_index_html(data, out_html=tmp_path / "validation/runs/index.html").read_text(encoding="utf-8")
    assert "not rendered" in html
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    runner = tmp_path / "partial_html.mjs"
    runner.write_text(
        """
import fs from 'node:fs';
import vm from 'node:vm';
const html = fs.readFileSync(process.argv[2], 'utf8');
const data = html.match(/id="review-index-data">([^<]+)/)[1];
const script = fs.readFileSync(process.argv[3], 'utf8');
const els = {};
for (const id of ['review-index-data','file-origin-banner','parts-container','empty-state','sum-systems','sum-bars','sum-pages-done','sum-issues','sum-edits','next-page-btn','part-filter','status-filter','search-input','sum-disk-sync','export-all-btn']) {
  els[id] = { id, textContent: id === 'review-index-data' ? data : '', innerHTML: '', classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } }, addEventListener() {} };
}
const context = {
  window: { location: { protocol: 'file:' }, addEventListener() {} },
  document: { hidden: false, getElementById: (id) => els[id] || null, querySelectorAll: () => [], addEventListener() {}, createElement: () => ({ click() {} }) },
  localStorage: { getItem: () => null },
  console,
};
context.window.document = context.document;
vm.runInNewContext(script, context);
process.stdout.write(els['parts-container'].innerHTML);
""",
        encoding="utf-8",
    )
    html_path = tmp_path / "validation/runs/index.html"
    script_path = tmp_path / "index.js"
    script_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(["node", str(runner), str(html_path), str(script_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "all pages passed" not in proc.stdout
    assert "not rendered" in proc.stdout
    assert "human-proofread" not in proc.stdout


def test_work_level_js_python_parity(tmp_path: Path):
    from edition_pipeline.review_status import classify_page_review, classify_work_review

    def page(idx, hashes):
        return {
            "page_idx": idx, "printed_page": idx, "bsb_stem": f"stem{idx}", "physical_bsb_stem": f"stem{idx}",
            "unit_id": "parity_work_corr", "review_id": f"review_parity_p{idx:02d}", "surface_id": f"s{idx}",
            "edited_mei_rel": "parity.mei", "href": f"p{idx}.html", "rendered": True,
            "total_systems": 1, "total_bars": 1, "tracked_review": None, "mei_sha256": "abc",
            "measure_target_hashes": hashes, "system_target_hashes": {"1": f"s{idx}"},
            "gate_passed": True, "gate_blocking_errors": 0, "gate_warnings": 0,
        }

    pages = [page(1, {"m1": "h1"}), page(2, {"m2": "h2"})]
    base_work = {
        "key": "parity_work", "part_key": "part1", "part_label": "Part I", "part_subtitle": "",
        "label": "Parity", "title": "Parity", "catalogue": "", "mei_file": "parity.mei",
        "page_range": "pp. 1–2", "layout_label": "1 staff", "editorial_status": "ai-audited-pending-human-review",
        "review_note": "", "review_date": "", "review_input_sha256": "abc", "mei_sha256": "abc",
        "music_sha256": "mus", "review_tier": "ai-audited", "acceptance_state": "unreviewed",
        "pages": pages, "total_bars": 2, "total_systems": 2, "all_gate_passed": True,
    }
    scenarios = {
        "release_approved": {
            "work": {
                **base_work,
                "editorial_status": "finalized",
                "acceptance_state": "release_approved",
                "review_tier": "human-sampled",
            },
            "storage": {},
            "py_work": {
                "key": "parity_work", "editorial_status": "finalized",
                "review": {
                    "reviewer": "Ada", "date": "2026-12-12", "input_sha256": "abc",
                    "checks": {
                        "musical_comparison": True, "source_metadata": True,
                        "staff_roles": True, "annotations": True,
                    },
                },
            },
            "saved": [{}, {}],
        },
        "partial": {
            "work": base_work,
            "storage": {
                "ddt-01-review-v2:stem1:parity_work_corr:review_parity_p01": json.dumps({
                    "grades": {"m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "manual"}},
                    "meta": {"mei_sha256": "abc"},
                }),
            },
            "py_work": {"key": "parity_work", "editorial_status": "ai-audited-pending-human-review", "review": {"input_sha256": "abc"}},
            "saved": [{"grades": {"m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "manual"}}, "meta": {"mei_sha256": "abc"}}, {}],
        },
        "corrected_note": {
            "work": {**base_work, "editorial_status": "corrected", "acceptance_state": "editorially_approved", "review_tier": "human-sampled"},
            "storage": {
                "ddt-01-review-v2:stem1:parity_work_corr:review_parity_p01": json.dumps({
                    "grades": {"m1": {"grade": "pass", "note": "check", "target_sha256": "h1"}},
                    "meta": {"mei_sha256": "abc"},
                }),
            },
            "py_work": {"key": "parity_work", "editorial_status": "corrected", "review": {"input_sha256": "abc"}},
            "saved": [{"grades": {"m1": {"grade": "pass", "note": "check", "target_sha256": "h1"}}, "meta": {"mei_sha256": "abc"}}, {}],
        },
        "stale": {
            "work": base_work,
            "storage": {
                "ddt-01-review-v2:stem1:parity_work_corr:review_parity_p01": json.dumps({
                    "grades": {"m1": {"grade": "pass", "target_sha256": "old"}},
                    "meta": {"mei_sha256": "abc"},
                }),
            },
            "py_work": {"key": "parity_work", "editorial_status": "ai-audited-pending-human-review"},
            "saved": [{"grades": {"m1": {"grade": "pass", "target_sha256": "old"}}, "meta": {"mei_sha256": "abc"}}, {}],
        },
        "bulk": {
            "work": base_work,
            "storage": {
                "ddt-01-review-v2:stem1:parity_work_corr:review_parity_p01": json.dumps({
                    "grades": {"m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "bulk_pass"}},
                }),
                "ddt-01-review-v2:stem2:parity_work_corr:review_parity_p02": json.dumps({
                    "grades": {"m2": {"grade": "pass", "target_sha256": "h2", "grading_method": "bulk_pass"}},
                }),
            },
            "py_work": {"key": "parity_work", "editorial_status": "ai-audited-pending-human-review"},
            "saved": [
                {"grades": {"m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "bulk_pass"}}},
                {"grades": {"m2": {"grade": "pass", "target_sha256": "h2", "grading_method": "bulk_pass"}}},
            ],
        },
        "partial_html": {
            "work": {**base_work, "pages": [pages[0], {**pages[1], "rendered": False, "href": ""}]},
            "storage": {
                "ddt-01-review-v2:stem1:parity_work_corr:review_parity_p01": json.dumps({
                    "grades": {"m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "manual"}},
                    "meta": {"mei_sha256": "abc"},
                }),
            },
            "py_work": {"key": "parity_work", "editorial_status": "ai-audited-pending-human-review"},
            "saved": [{"grades": {"m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "manual"}}, "meta": {"mei_sha256": "abc"}}, {}],
        },
    }

    expected = {}
    for name, scenario in scenarios.items():
        classified = []
        work_pages = scenario["work"]["pages"]
        for idx, saved in enumerate(scenario["saved"]):
            page_meta = work_pages[idx]
            classified.append(classify_page_review(
                total_bars=page_meta["total_bars"],
                total_systems=page_meta["total_systems"],
                grades=saved.get("grades") or {},
                system_grades=saved.get("system_grades") or {},
                measure_target_hashes=page_meta["measure_target_hashes"],
                system_target_hashes=page_meta["system_target_hashes"],
                mei_sha256="abc",
                bundle_mei_sha256=(saved.get("meta") or {}).get("mei_sha256"),
                work_hash_bound=True,
                work_corrected=scenario["py_work"].get("editorial_status") == "corrected",
            ))
        py = classify_work_review(scenario["py_work"], pages=classified, mei_sha256="abc", music_sha256="mus")
        expected[name] = {"acceptance_state": py["acceptance_state"], "review_tier": py["review_tier"]}

    data = {
        "edition": "parity", "total_works": 1, "total_pages": 2, "total_systems": 2, "total_bars": 2,
        "works": [base_work], "storage_prefix": "ddt-01-review-v2:",
    }
    html_text = bri.build_review_index_html(data, out_html=tmp_path / "index.html").read_text(encoding="utf-8")
    script = re.search(r"<script>(.*?)</script>", html_text, re.S).group(1)
    runner = tmp_path / "work_parity.mjs"
    runner.write_text(
        """
import fs from 'node:fs';
import vm from 'node:vm';
const script = fs.readFileSync(process.argv[2], 'utf8');
const scenarios = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
function run(work, storageMap) {
  const els = {};
  const ids = ['review-index-data','file-origin-banner','parts-container','empty-state','sum-systems','sum-bars','sum-pages-done','sum-issues','sum-edits','next-page-btn','part-filter','status-filter','search-input','sum-disk-sync','export-all-btn'];
  for (const id of ids) {
    els[id] = { id, textContent: id === 'review-index-data' ? JSON.stringify({works:[work], total_pages:2, storage_prefix:'ddt-01-review-v2:'}) : '', innerHTML: '', classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } }, addEventListener() {} };
  }
  const context = {
    window: { location: { protocol: 'file:' }, addEventListener() {} },
    document: { hidden: false, getElementById: (id) => els[id] || null, querySelectorAll: () => [], addEventListener() {}, createElement: () => ({ click() {} }) },
    localStorage: { getItem: (k) => Object.prototype.hasOwnProperty.call(storageMap, k) ? storageMap[k] : null },
    console,
  };
  context.window.document = context.document;
  vm.runInNewContext(script, context);
  return els['parts-container'].innerHTML;
}
const out = {};
for (const [name, scenario] of Object.entries(scenarios)) {
  out[name] = run(scenario.work, scenario.storage);
}
process.stdout.write(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    script_path = tmp_path / "index.js"
    scenarios_path = tmp_path / "scenarios.json"
    script_path.write_text(script, encoding="utf-8")
    scenarios_path.write_text(json.dumps({k: {"work": v["work"], "storage": v["storage"]} for k, v in scenarios.items()}), encoding="utf-8")
    proc = subprocess.run(["node", str(runner), str(script_path), str(scenarios_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    rendered = json.loads(proc.stdout)
    for name, html in rendered.items():
        py = expected[name]
        assert py["review_tier"] in html, (name, py, html)
        if name == "partial":
            assert "human-sampled" in html
            assert "ai-audited" not in html.split("status-badge")[-1]
        if name == "partial_html":
            assert "not rendered" in html
            assert "human-proofread" not in html
            assert "all pages passed" not in html
        if name == "release_approved":
            assert "release approved" in html


def test_review3_index_surface_resolution_unrendered_corrected_and_position_receipts(tmp_path: Path):
    from edition_pipeline.review_status import compute_mei_review_targets
    mei_dir = tmp_path / "01_scheidt_tabulatura_nova_final"
    mei_dir.mkdir(parents=True)
    mei_path = mei_dir / "part1_02_io_son_ferito_corr.mei"
    mei_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile>
      <surface xml:id="s1"><graphic target="bsb00023110_00031.jpg"/></surface>
      <surface xml:id="s2"><graphic target="bsb00023110_00032.jpg"/></surface>
    </facsimile>
    <body><mdiv><score>
      <scoreDef><staffGrp><staffDef n="1" clef.shape="G" clef.line="2"/></staffGrp></scoreDef>
      <section>
        <pb n="1" facs="#s1"/>
        <measure xml:id="m1" n="1"><staff n="1"><layer n="1"><note xml:id="n1" pname="c" oct="4" dur="4"/></layer></staff></measure>
        <pb n="2" facs="#s2"/>
        <measure xml:id="m2" n="2"><staff n="1"><layer n="1"><note xml:id="n2" pname="d" oct="4" dur="4"/></layer></staff></measure>
        <sb/>
        <measure xml:id="m3" n="3"><staff n="1"><layer n="1"><note xml:id="n3" pname="e" oct="4" dur="4"/></layer></staff></measure>
      </section>
    </score></mdiv></body>
  </music>
</mei>
""",
        encoding="utf-8",
    )
    targets = compute_mei_review_targets(mei_path)
    val_dir = tmp_path / "validation"
    val_dir.mkdir(parents=True)
    (val_dir / "profile.json").write_text(
        json.dumps({"work_review_checks": ["custom_gate"]}),
        encoding="utf-8",
    )
    manifest = {
        "works": [
            {
                "key": "part1_02_io_son_ferito",
                "file": "01_scheidt_tabulatura_nova_final/part1_02_io_son_ferito_corr.mei",
                "catalogue": "SSWV 103",
                "printed_page_range": {"from": "11", "to": "12"},
                "staff_roles": {"1": "organ_upper"},
                "editorial_status": "corrected",
                "review": {"date": "2026-12-14", "reviewer": "Ada", "input_sha256": targets["mei_sha256"]},
            },
            {
                "key": "part1_03_pos_only",
                "file": "01_scheidt_tabulatura_nova_final/part1_02_io_son_ferito_corr.mei",
                "catalogue": "SSWV 104",
                "printed_page_range": {"from": "11", "to": "12"},
                "staff_roles": {"1": "organ_upper"},
                "editorial_status": "ai-audited-pending-human-review",
                "review": None,
            },
        ]
    }
    (val_dir / "editorial-works.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Write ONLY page 2 HTML without surface_index in meta + stray out-of-range page 99 HTML.
    stage3 = tmp_path / "validation/runs/part1_02_io_son_ferito/stage3"
    stage3.mkdir(parents=True)
    p2_html = stage3 / "review_part1_02_io_son_ferito_p02_00032.html"
    p2_html.write_text(
        "<script>window.__REVIEW_META__ = "
        + json.dumps({
            "review_id": "review_part1_02_io_son_ferito_p02_00032",
            "bsb_stem": "bsb00023110_00032",
            "printed_page": 12,
            "total_systems": 2,
            "total_bars": 2,
        })
        + ";</script>",
        encoding="utf-8",
    )
    stray_html = stage3 / "review_part1_02_io_son_ferito_p99_00099.html"
    stray_html.write_text(
        "<script>window.__REVIEW_META__ = "
        + json.dumps({"review_id": "review_part1_02_io_son_ferito_p99_00099", "surface_index": 99})
        + ";</script>",
        encoding="utf-8",
    )
    pos_dir = tmp_path / "pos_receipts"
    pos_dir.mkdir()
    (pos_dir / "part1_03_pos_only.json").write_text(
        json.dumps({"work_key": "part1_03_pos_only", "input_sha256": targets["mei_sha256"], "unresolved_flag_count": 0}),
        encoding="utf-8",
    )

    out_html = tmp_path / "validation/runs/index.html"
    data = bri.collect_index_data(root=tmp_path, out_html=out_html, position_receipts_dir=pos_dir)
    w0 = data["works"][0]
    assert len(w0["pages"]) == 2
    assert w0["pages"][0]["page_idx"] == 1 and w0["pages"][0]["rendered"] is False
    assert w0["pages"][1]["page_idx"] == 2 and w0["pages"][1]["rendered"] is True
    assert w0["total_bars"] == 3 and w0["total_systems"] == 3
    assert data["works"][1]["review_tier"] == "position-checked"

    # Run inline JS in Node and confirm unrendered surface 1 of corrected work gets 0 credited systems.
    html_text = bri.build_review_index_html(data, out_html=out_html).read_text(encoding="utf-8")
    data_json = re.search(r'<script type="application/json" id="review-index-data">(.*?)</script>', html_text, re.S).group(1)
    script = re.search(r"<script>(.*?)</script>", html_text, re.S).group(1)
    runner = tmp_path / "check_unrendered.mjs"
    runner.write_text(
        """
import fs from 'node:fs';
import vm from 'node:vm';
const dataJson = fs.readFileSync(process.argv[2], 'utf8');
const script = fs.readFileSync(process.argv[3], 'utf8');
const ids = ['review-index-data','file-origin-banner','parts-container','empty-state','sum-systems','sum-bars','sum-pages-done','sum-issues','sum-edits','next-page-btn','part-filter','status-filter','search-input','sum-disk-sync','export-all-btn'];
const els = Object.fromEntries(ids.map((id) => [id, { id, textContent: id === 'review-index-data' ? dataJson : '', innerHTML: '', classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } }, addEventListener() {} }]));
const context = {
  window: { location: { protocol: 'file:' }, addEventListener() {} },
  document: { hidden: false, getElementById: (id) => els[id] || null, querySelectorAll: () => [], addEventListener() {}, createElement: () => ({ click() {} }) },
  localStorage: { getItem: () => null },
  console,
};
context.window.document = context.document;
vm.runInNewContext(script, context);
process.stdout.write(JSON.stringify({ systems: els['sum-systems'].textContent, pages: els['sum-pages-done'].textContent }));
""",
        encoding="utf-8",
    )
    (tmp_path / "idx_data.json").write_text(data_json, encoding="utf-8")
    (tmp_path / "idx_script.js").write_text(script, encoding="utf-8")
    proc = subprocess.run(["node", str(runner), str(tmp_path / "idx_data.json"), str(tmp_path / "idx_script.js")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    # Work 0 has 3 systems (surface 1 unrendered = 1 sys -> 0 credited; surface 2 rendered = 2 sys -> 2 credited).
    # Work 1 has 3 unrendered systems -> 0 credited. Total = 2 / 6, pages complete = 1 / 4.
    assert res["systems"] == "Systems: 2 / 6"
    assert res["pages"] == "Pages complete: 1 / 4"
