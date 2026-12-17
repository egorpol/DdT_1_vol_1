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
