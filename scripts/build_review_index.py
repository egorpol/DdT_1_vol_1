#!/usr/bin/env python3
"""Batch-render work-mode MEI Review Workbench (v3) pages and build validation/runs/index.html.

Reuses one full-work deterministic gate + Verovio render per assembled ``*_corr.mei`` work
(instead of repeating full-work validation on every page) and generates a self-contained
offline dashboard at ``validation/runs/index.html`` with live read-only ``localStorage``
proofreading progress synced against Review Workbench v3.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import re
import shutil
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.dsl import MEI, XML_ID
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.locale_guard import ensure_c_locale
from ai_editorial_loop.render import render_mei_page_and_crops
from ai_editorial_loop.review_3pane import (
    _safe_script_json,
    build_3pane_review_html,
    extract_edited_mei_details,
)
import render_3pane_review as r3

_META_RE = re.compile(r"window\.__REVIEW_META__\s*=\s*(\{.*?\});", re.S)
_BSB_STEM_RE = re.compile(r"(bsb\d+_(\d{5}))")
_PART_PREFIX_RE = re.compile(r"^(part\d+)_")

PART_TITLES: dict[str, tuple[str, str]] = {
    "part1": ("Part I", "Erster Theil"),
    "part2": ("Part II", "Zweiter Theil"),
    "part3": ("Part III", "Dritter Theil"),
}


def resolve_stage3_dir(work_key: str, root: Path = ROOT) -> Path:
    """Resolve the canonical ``validation/runs/<run>/stage3`` directory for a work key."""
    runs_dir = root / "validation" / "runs"
    if work_key == "part1_01_wir_glaeuben_all":
        return runs_dir / "pilot_a" / "stage3"
    if work_key.startswith("part1_14_canon_"):
        return runs_dir / "part1_14_canones_aliquot" / "stage3"
    return runs_dir / work_key / "stage3"


def resolve_run_root_dir(work_key: str, root: Path = ROOT) -> Path:
    """Resolve the parent run directory (one level above ``stage3``) for a work key."""
    return resolve_stage3_dir(work_key, root=root).parent


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _extract_surface_zone_systems(
    root_el: ET.Element,
    surf: ET.Element,
    page_idx: int,
) -> list[list[dict[str, Any]]]:
    """Walk ``<section>`` and group measures belonging to ``surf`` into ``<sb/>`` systems."""
    surf_id = surf.get(XML_ID, "")
    zones_by_id = r3._measure_zones(surf)
    sec = root_el.find(f".//{MEI}section")
    if sec is None:
        raise ValueError("No <section> found in work MEI")

    in_page = False
    cur_sys: list[dict[str, Any]] = []
    zone_systems: list[list[dict[str, Any]]] = []
    for ch in sec:
        if not isinstance(ch.tag, str):
            continue
        tag = ch.tag.rsplit("}", 1)[-1]
        if tag == "pb":
            pb_surf = (ch.get("facs") or "").removeprefix("#")
            if in_page and cur_sys:
                zone_systems.append(cur_sys)
                cur_sys = []
            in_page = (pb_surf == surf_id) if surf_id else (ch.get("n") == str(page_idx))
        elif tag == "sb" and in_page:
            if cur_sys:
                zone_systems.append(cur_sys)
                cur_sys = []
        elif tag == "measure" and in_page:
            mid = ch.get(XML_ID, "")
            zid = r3._facs_zone_id(ch)
            zrec = dict(zones_by_id.get(zid, {"zone_id": zid, "ulx": 0, "uly": 0, "lrx": 100, "lry": 100}))
            zrec["measure_id"] = mid
            zrec["measure_n"] = ch.get("n", "")
            cur_sys.append(zrec)
    if cur_sys:
        zone_systems.append(cur_sys)
    return zone_systems


def _detect_system_offset(
    bsb_stem: str,
    zone_systems: list[list[dict[str, Any]]],
    root: Path = ROOT,
) -> int:
    """Auto-detect 0-based printed-page system offset for split works (e.g. Canones aliquot)."""
    if not zone_systems:
        return 0
    ann_xml = root / "01_scheidt_tabulatura_nova_bsb00023110" / f"{bsb_stem}_measure_annotations.xml"
    if not ann_xml.is_file():
        return 0
    try:
        import stage0_prepass as s0

        all_zones, _ = s0.load_annotation_zones(ann_xml, bsb_stem)
        all_page_systems, _ = s0.cluster_zones_into_systems(all_zones)
        first_sys_zids = {z.get("zone_id", "") for z in zone_systems[0] if z.get("zone_id")}
        for idx0, p_sys in enumerate(all_page_systems):
            p_zids = {z.get("zone_id", "") for z in p_sys}
            if first_sys_zids & p_zids:
                return idx0
    except Exception:
        return 0
    return 0


def render_work_review_pages(
    work_entry: dict[str, Any],
    *,
    root: Path = ROOT,
    require_pass: bool = True,
    position_check: bool = False,
) -> dict[str, Any]:
    """Render all pages of one assembled ``*_corr.mei`` work in work mode.

    Runs ``run_deterministic_gate`` once for the entire work, reuses the Verovio SVG/PNG
    crops across all surfaces of that work, and writes canonical
    ``stage3/review_<work_key>_p<idx:02d>_<page_no:05d>.html`` dashboards.
    """
    ensure_c_locale()
    t0 = time.monotonic()
    work_key = work_entry["key"]
    work_mei = (root / work_entry["file"]).resolve()
    if not work_mei.is_file():
        raise FileNotFoundError(f"Work MEI not found for {work_key}: {work_mei}")

    staff_roles = work_entry.get("staff_roles")
    stage3_dir = resolve_stage3_dir(work_key, root=root)
    stage3_dir.mkdir(parents=True, exist_ok=True)
    work_render_dir = stage3_dir / f"{work_key}_work_edited_renders"

    mei_root = ET.parse(work_mei).getroot()
    surfaces = mei_root.findall(f".//{MEI}facsimile/{MEI}surface")
    if not surfaces:
        raise ValueError(f"No <surface> found in {work_mei}")

    gate = run_deterministic_gate(
        work_mei,
        staff_roles=staff_roles,
        page_mode=False,
        render_dir=work_render_dir,
        render_prefix=f"{work_mei.stem}_work",
        render_measures=True,
    )
    if require_pass and not gate.get("passed"):
        raise RuntimeError(
            f"Deterministic gate failed for {work_key} "
            f"({gate.get('blocking_error_count')} blocking): {gate.get('blocking_errors', [])[:3]}"
        )
    edited_all = gate.get("verovio") or render_mei_page_and_crops(
        work_mei, work_render_dir, prefix=f"{work_mei.stem}_work", render_measures=True
    )

    # Guard against Verovio Leipzig tofu glyphs in any rendered page SVG.
    for raw_svg in edited_all.get("page_svgs", []):
        svg_path = Path(raw_svg) if raw_svg else None
        if svg_path and svg_path.is_file() and "Leipzig" in svg_path.read_text(encoding="utf-8", errors="replace"):
            raise RuntimeError(f"Leipzig glyph detected in Verovio SVG for {work_key}: {svg_path.name}")

    rendered_pages: list[dict[str, Any]] = []
    for page_idx, surf in enumerate(surfaces, start=1):
        g_el = surf.find(f"{MEI}graphic")
        g_target = g_el.get("target", "") if g_el is not None else ""
        m_stem = _BSB_STEM_RE.search(g_target)
        bsb_stem = m_stem.group(1) if m_stem else work_mei.stem
        page_no = int(m_stem.group(2)) if m_stem else page_idx
        printed_page = (page_no - 20) if m_stem else page_idx

        zone_systems = _extract_surface_zone_systems(mei_root, surf, page_idx)
        page_sys_crops = [dict(s) for s in edited_all.get("systems", []) if int(s.get("page", 1)) == page_idx]
        for local_idx, s in enumerate(page_sys_crops, start=1):
            s["system"] = local_idx
        edited_crops = {**edited_all, "systems": page_sys_crops}

        facs_crops = None
        local_scan = root / "01_scheidt_tabulatura_nova_bsb00023110" / "img" / f"{bsb_stem}.jpg"
        if local_scan.is_file() and zone_systems:
            facs_crops = r3._crop_surface(surf, local_scan, zone_systems, work_render_dir, bsb_stem)

        system_offset = _detect_system_offset(bsb_stem, zone_systems, root=root)
        bundles = build_page_system_bundles(
            work_mei,
            printed_page=printed_page,
            bsb_stem=bsb_stem,
            zone_systems=zone_systems,
            facs_crops=facs_crops,
            verovio_crops=edited_crops,
            gate_report=gate,
            system_offset=system_offset,
        )
        m_mei, m_ev, s_mei, s_ev = extract_edited_mei_details(work_mei, bundles)
        position_data = None
        if position_check and local_scan.is_file() and zone_systems:
            from ai_editorial_loop import notehead_geometry as ng

            page_geom = ng.load_page_for_mei(mei_root, scan_path=local_scan, surface_index=page_idx)
            if page_geom is not None:
                page_mids = {m["measure_id"] for b in bundles for m in b.get("measures", []) if m.get("measure_id")}
                pos_res = ng.score_notes(mei_root, page_geom, measure_ids=page_mids or None)
                position_data = ng.build_workbench_position_data(mei_root, page_geom, pos_res)
        out_html = stage3_dir / f"review_{work_key}_p{page_idx:02d}_{page_no:05d}.html"
        title = f"MEI Review Workbench · {work_mei.stem} p.{page_idx} ({bsb_stem}, DdT p. {printed_page})"
        out_path = build_3pane_review_html(
            title=title,
            bsb_stem=bsb_stem,
            physical_bsb_stem=bsb_stem if re.match(r"^bsb\d+_\d{5}$", bsb_stem) else "",
            unit_id=work_mei.stem,
            printed_page=printed_page,
            bundles=bundles,
            raw_crops=None,
            edited_crops=edited_crops,
            raw_dsl_by_measure={},
            edited_mei_path=work_mei,
            edited_mei_by_measure=m_mei,
            events_by_measure=m_ev,
            edited_mei_by_system=s_mei,
            events_by_system=s_ev,
            facs_crops=facs_crops,
            surface_index=page_idx,
            render_mode="work",
            facs_image_path=None,
            gate_report=gate,
            out_html=out_html,
            position_data=position_data,
        )
        rendered_pages.append({
            "work_key": work_key,
            "page_idx": page_idx,
            "page_no": page_no,
            "printed_page": printed_page,
            "bsb_stem": bsb_stem,
            "out_html": str(out_path.relative_to(root)),
            "bytes": out_path.stat().st_size,
            "systems": len(bundles),
            "bars": sum(len(b.get("measures", [])) for b in bundles),
            "system_offset": system_offset,
        })

    return {
        "work_key": work_key,
        "pages": rendered_pages,
        "gate_passed": bool(gate.get("passed")),
        "blocking_error_count": int(gate.get("blocking_error_count", 0)),
        "warning_count": int(gate.get("warning_count", 0)),
        "elapsed_s": round(time.monotonic() - t0, 2),
    }


def _render_work_worker(payload: tuple[Any, ...]) -> dict[str, Any]:
    work_entry, root_str, require_pass = payload[:3]
    position_check = bool(payload[3]) if len(payload) > 3 else False
    ensure_c_locale()
    return render_work_review_pages(
        work_entry,
        root=Path(root_str),
        require_pass=require_pass,
        position_check=position_check,
    )


def cleanup_legacy_part1_htmls(root: Path = ROOT) -> dict[str, int]:
    """Remove superseded Part I page-mode ``review_*_stage3.html`` files and their render dirs."""
    manifest = json.loads((root / "validation" / "editorial-works.json").read_text(encoding="utf-8"))
    run_dirs: set[Path] = set()
    for w in manifest.get("works", []):
        if w["key"].startswith("part1_"):
            run_dirs.add(resolve_run_root_dir(w["key"], root=root))

    removed_html = 0
    removed_dirs = 0
    for rdir in sorted(run_dirs):
        if not rdir.is_dir():
            continue
        for p in sorted(rdir.glob("review_*_stage3.html")):
            p.unlink()
            removed_html += 1
        for d in sorted(rdir.glob("review_*_stage3_edited_renders")):
            if d.is_dir():
                shutil.rmtree(d)
                removed_dirs += 1
        # Also remove the obsolete v1 Stage 0 HTML in pilot_a.
        stage0_html = rdir / "review_00025_stage0.html"
        if stage0_html.is_file():
            stage0_html.unlink()
            removed_html += 1
    return {"removed_html": removed_html, "removed_dirs": removed_dirs}


def extract_review_meta(html_path: Path) -> dict[str, Any]:
    """Parse ``window.__REVIEW_META__`` from a rendered Review Workbench v3 HTML file."""
    txt = html_path.read_text(encoding="utf-8", errors="replace")
    m = _META_RE.search(txt)
    if not m:
        return {}
    return json.loads(m.group(1))


def _lookup_tracked_page_review(
    page_reviews: Any,
    *,
    review_id: str,
    bsb_stem: str,
    printed_page: Any,
) -> dict[str, Any] | None:
    """Resolve a tracked per-page human review entry from a manifest work object."""
    if not isinstance(page_reviews, dict) or not page_reviews:
        return None
    page_key = str(printed_page) if printed_page is not None else ""
    raw = None
    for candidate in (review_id, bsb_stem, page_key):
        if candidate and isinstance(page_reviews.get(candidate), dict):
            raw = page_reviews[candidate]
            break
    if raw is None:
        return None
    return {
        "status": str(raw.get("status") or ""),
        "reviewer": str(raw.get("reviewer") or ""),
        "date": str(raw.get("date") or ""),
        "systems_passed": int(raw.get("systems_passed") or 0),
        "systems_total": int(raw.get("systems_total") or 0),
        "issues": int(raw.get("issues") or 0),
        "mei_edits": int(raw.get("mei_edits") or 0),
        "notes": str(raw.get("notes") or ""),
    }


def format_layout_label(staff_roles: dict[str, str] | None) -> str:
    staff_roles = staff_roles or {}
    ordered_keys = sorted(staff_roles, key=lambda k: (0, int(k)) if str(k).isdigit() else (1, str(k)))
    role_vals = [staff_roles[key] for key in ordered_keys]
    if role_vals in (["organ_upper", "organ_lower"], ["keyboard_upper", "keyboard_lower"]):
        return "2 staves · keyboard"
    if "organ_pedal" in role_vals:
        return f"{len(role_vals)} staves · organ (pedaliter)"
    return f"{len(role_vals)} staves · open score"


def collect_index_data(root: Path = ROOT, out_html: Path | None = None) -> dict[str, Any]:
    """Collect work catalog metadata and discovered Review Workbench v3 HTML pages."""
    manifest_path = root / "validation" / "editorial-works.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    out_base = (out_html or (root / "validation" / "runs" / "index.html")).resolve().parent

    import build_site

    site_by_key = {w["key"]: w for w in getattr(build_site, "WORKS", [])}

    works_out: list[dict[str, Any]] = []
    total_pages = 0
    total_bars = 0
    total_systems = 0
    for w in manifest.get("works", []):
        key = w["key"]
        site_meta = site_by_key.get(key, {})
        stage3_dir = resolve_stage3_dir(key, root=root)
        m_part = _PART_PREFIX_RE.match(key)
        part_key = m_part.group(1) if m_part else "other"
        part_label, part_subtitle = PART_TITLES.get(part_key, (part_key.title(), ""))

        work_page_reviews = w.get("page_reviews") or {}
        html_files = sorted(stage3_dir.glob(f"review_{key}_p*_*.html")) if stage3_dir.is_dir() else []
        pages_out: list[dict[str, Any]] = []
        for idx, hp in enumerate(html_files, start=1):
            meta = extract_review_meta(hp)
            rel_href = os.path.relpath(hp.resolve(), out_base).replace(os.sep, "/")
            page_bars = int(meta.get("total_bars") or 0)
            page_sys = int(meta.get("total_systems") or 0)
            total_bars += page_bars
            total_systems += page_sys
            review_id = meta.get("review_id") or hp.stem
            bsb_stem = meta.get("bsb_stem") or ""
            printed_page = meta.get("printed_page")
            tracked_review = _lookup_tracked_page_review(
                work_page_reviews,
                review_id=review_id,
                bsb_stem=bsb_stem,
                printed_page=printed_page,
            )
            pages_out.append({
                "page_idx": int(meta.get("surface_index") or idx),
                "printed_page": printed_page,
                "bsb_stem": bsb_stem,
                "physical_bsb_stem": meta.get("physical_bsb_stem") or bsb_stem,
                "unit_id": meta.get("unit_id") or "",
                "review_id": review_id,
                "surface_id": meta.get("surface_id") or "",
                "edited_mei_rel": meta.get("edited_mei_rel") or w["file"],
                "href": rel_href,
                "render_mode": meta.get("render_mode") or "",
                "workbench_version": int(meta.get("workbench_version") or 0),
                "total_systems": page_sys,
                "total_bars": page_bars,
                "total_zones": int(meta.get("total_zones") or 0),
                "gate_passed": bool(meta.get("gate_passed", False)),
                "gate_blocking_errors": int(meta.get("gate_blocking_errors") or 0),
                "gate_warnings": int(meta.get("gate_warnings") or 0),
                "has_audio": bool(meta.get("has_audio", False)),
                "has_interactive_svg": bool(meta.get("has_interactive_svg", False)),
                "tracked_review": tracked_review,
            })
        pages_out.sort(key=lambda p: (p["page_idx"], p["href"]))

        total_pages += len(pages_out)
        pr = w.get("printed_page_range") or {}
        p_from, p_to = str(pr.get("from", "")), str(pr.get("to", ""))
        page_range_label = f"p. {p_from}" if p_from and p_from == p_to else f"pp. {p_from}–{p_to}"

        works_out.append({
            "key": key,
            "part_key": part_key,
            "part_label": part_label,
            "part_subtitle": part_subtitle,
            "label": site_meta.get("label") or key,
            "title": site_meta.get("title") or key,
            "catalogue": w.get("catalogue") or site_meta.get("catalogue") or "",
            "mei_file": w.get("file") or "",
            "page_range": page_range_label,
            "layout_label": format_layout_label(w.get("staff_roles")),
            "editorial_status": w.get("editorial_status") or "ai-audited-pending-human-review",
            "review_note": (w.get("review") or {}).get("notes") or "",
            "review_date": (w.get("review") or {}).get("date") or "",
            "pages": pages_out,
            "total_bars": sum(p["total_bars"] for p in pages_out),
            "total_systems": sum(p["total_systems"] for p in pages_out),
            "all_gate_passed": bool(pages_out) and all(p["gate_passed"] for p in pages_out),
        })

    return {
        "edition": "Samuel Scheidt · Tabulatura Nova (DdT 1, vol. 1, BSB bsb00023110)",
        "total_works": len(works_out),
        "total_pages": total_pages,
        "total_systems": total_systems,
        "total_bars": total_bars,
        "works": works_out,
    }


def build_review_index_html(
    data: dict[str, Any],
    out_html: Path,
) -> Path:
    """Render ``validation/runs/index.html`` with live read-only localStorage review progress."""
    payload_json = _safe_script_json(data)
    parts_seen: list[tuple[str, str, str]] = []
    for w in data["works"]:
        tup = (w["part_key"], w["part_label"], w["part_subtitle"])
        if tup not in parts_seen:
            parts_seen.append(tup)

    part_buttons = ['<button type="button" class="seg-btn active" data-part="all">All Parts</button>']
    for pk, pl, _ in parts_seen:
        cnt = sum(len(w["pages"]) for w in data["works"] if w["part_key"] == pk)
        part_buttons.append(
            f'<button type="button" class="seg-btn" data-part="{html.escape(pk)}">'
            f"{html.escape(pl)} ({cnt}p)</button>"
        )

    doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MEI Review Workbench Index · Scheidt, Tabulatura Nova (DdT 1, vol. 1)</title>
<style>
  :root {{
    --bg: #f4f3ee;
    --surface: #ffffff;
    --surface-soft: #faf9f6;
    --text: #1b1c1f;
    --muted: #5b5e68;
    --line: #d6d3c7;
    --line-strong: #bdb9a8;
    --pass: #15803d; --pass-bg: #dcfce7;
    --minor: #b45309; --minor-bg: #fef3c7;
    --major: #b91c1c; --major-bg: #fee2e2;
    --accent: #1d4ed8; --accent-bg: #dbeafe;
    --edit: #7c3aed; --edit-bg: #ede9fe;
    --mono: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font: 13.5px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
    background: var(--bg);
    color: var(--text);
  }}
  .is-hidden {{ display: none !important; }}
  header.topbar {{
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(255, 255, 255, 0.97);
    backdrop-filter: blur(8px);
    border-bottom: 1px solid var(--line);
    box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
    padding: 10px 18px;
  }}
  .top-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px 16px;
  }}
  .title-block h1 {{
    margin: 0;
    font-size: 16.5px;
    font-weight: 700;
    letter-spacing: -0.01em;
  }}
  .title-block .sub {{
    color: var(--muted);
    font-size: 12px;
  }}
  .summary-pills {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }}
  .pill {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 9px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    background: var(--surface-soft);
    border: 1px solid var(--line);
    color: var(--text);
  }}
  .pill.pass {{ background: var(--pass-bg); border-color: #86efac; color: var(--pass); }}
  .pill.accent {{ background: var(--accent-bg); border-color: #93c5fd; color: var(--accent); }}
  .pill.minor {{ background: var(--minor-bg); border-color: #fcd34d; color: var(--minor); }}
  .pill.edit {{ background: var(--edit-bg); border-color: #c4b5fd; color: var(--edit); }}
  .controls-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px 12px;
    margin-top: 9px;
    padding-top: 8px;
    border-top: 1px solid #ebe8de;
  }}
  .seg {{
    display: inline-flex;
    border: 1px solid var(--line-strong);
    border-radius: 7px;
    overflow: hidden;
    background: var(--surface-soft);
  }}
  .seg-btn {{
    appearance: none;
    border: 0;
    border-right: 1px solid var(--line);
    background: transparent;
    color: var(--text);
    padding: 4px 10px;
    font: inherit;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
  }}
  .seg-btn:last-child {{ border-right: 0; }}
  .seg-btn:hover {{ background: #efede5; }}
  .seg-btn.active {{
    background: var(--accent);
    color: #fff;
    font-weight: 600;
  }}
  input.search {{
    flex: 1 1 200px;
    max-width: 320px;
    padding: 5px 10px;
    border: 1px solid var(--line-strong);
    border-radius: 7px;
    font: inherit;
    font-size: 12.5px;
    background: #fff;
  }}
  .cta-btn {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 11px;
    border-radius: 7px;
    border: 1px solid #1e40af;
    background: var(--accent);
    color: #fff;
    font: inherit;
    font-size: 12.5px;
    font-weight: 600;
    text-decoration: none;
    cursor: pointer;
  }}
  .cta-btn:hover {{ background: #1e40af; }}
  .cta-btn.secondary {{
    background: var(--surface);
    color: var(--text);
    border-color: var(--line-strong);
  }}
  .cta-btn.secondary:hover {{ background: var(--surface-soft); }}
  main {{
    max-width: 1280px;
    margin: 0 auto;
    padding: 16px 18px 48px;
  }}
  .banner {{
    margin-bottom: 14px;
    padding: 9px 12px;
    border-radius: 8px;
    border: 1px solid #fcd34d;
    background: var(--minor-bg);
    color: #78350f;
    font-size: 12.5px;
  }}
  .banner code {{
    font-family: var(--mono);
    background: rgba(255, 255, 255, 0.7);
    padding: 1px 4px;
    border-radius: 4px;
  }}
  details.help-box {{
    margin-bottom: 16px;
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: 9px;
    padding: 8px 13px;
  }}
  details.help-box summary {{
    cursor: pointer;
    font-weight: 600;
    font-size: 12.5px;
    color: var(--muted);
  }}
  details.help-box pre {{
    margin: 8px 0 4px;
    padding: 8px 10px;
    border-radius: 6px;
    background: var(--surface-soft);
    border: 1px solid var(--line);
    font: 12px/1.45 var(--mono);
    overflow-x: auto;
  }}
  .part-section {{ margin-bottom: 24px; }}
  .part-heading {{
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 12px;
    margin: 0 0 10px;
    padding-bottom: 5px;
    border-bottom: 2px solid var(--line-strong);
  }}
  .part-heading h2 {{
    margin: 0;
    font-size: 15.5px;
    font-weight: 700;
  }}
  .part-heading .part-meta {{
    font-size: 12px;
    color: var(--muted);
  }}
  .work-grid {{
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .work-card {{
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: 10px;
    padding: 11px 14px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.03);
  }}
  .work-card.is-corrected {{
    border-left: 4px solid var(--pass);
  }}
  .work-card.has-issues {{
    border-left: 4px solid var(--minor);
  }}
  .work-card.has-major {{
    border-left: 4px solid var(--major);
  }}
  .work-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: 6px 14px;
    margin-bottom: 7px;
  }}
  .work-title-line {{
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 7px;
  }}
  .work-label {{
    font-weight: 700;
    color: var(--accent);
    font-size: 12.5px;
  }}
  .work-title {{
    font-weight: 700;
    font-size: 14px;
  }}
  .work-cat {{
    font-family: var(--mono);
    font-size: 11.5px;
    color: var(--muted);
    background: var(--surface-soft);
    border: 1px solid var(--line);
    padding: 1px 6px;
    border-radius: 5px;
  }}
  .work-stats {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    color: var(--muted);
  }}
  .status-badge {{
    font-size: 11.5px;
    font-weight: 600;
    padding: 2px 7px;
    border-radius: 999px;
    border: 1px solid var(--line);
    background: var(--surface-soft);
    color: var(--muted);
  }}
  .status-badge.corrected {{
    background: var(--pass-bg);
    border-color: #86efac;
    color: var(--pass);
  }}
  .status-badge.pending {{
    background: var(--accent-bg);
    border-color: #bfdbfe;
    color: var(--accent);
  }}
  .progress-track {{
    height: 4px;
    width: 90px;
    background: #e7e5dc;
    border-radius: 999px;
    overflow: hidden;
  }}
  .progress-fill {{
    height: 100%;
    background: var(--pass);
    width: 0%;
    transition: width 0.2s ease;
  }}
  .page-pills {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .page-pill {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 9px;
    border-radius: 7px;
    border: 1px solid var(--line-strong);
    background: var(--surface-soft);
    color: var(--text);
    text-decoration: none;
    font-size: 12.5px;
    transition: background 0.12s ease, border-color 0.12s ease;
  }}
  .page-pill:hover {{
    background: var(--accent-bg);
    border-color: var(--accent);
  }}
  .page-pill.st-done {{
    background: var(--pass-bg);
    border-color: #86efac;
  }}
  .page-pill.st-progress {{
    background: var(--accent-bg);
    border-color: #93c5fd;
  }}
  .page-pill.st-minor {{
    background: var(--minor-bg);
    border-color: #fcd34d;
  }}
  .page-pill.st-major {{
    background: var(--major-bg);
    border-color: #fca5a5;
  }}
  .page-pill .p-num {{ font-weight: 700; }}
  .page-pill .p-meta {{ font-size: 11.5px; color: var(--muted); font-family: var(--mono); }}
  .page-pill .p-badge {{
    font-size: 11px;
    font-weight: 700;
    padding: 0 5px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.8);
    border: 1px solid rgba(0, 0, 0, 0.08);
  }}
  .page-pill .p-badge.edits {{
    background: var(--edit-bg);
    color: var(--edit);
    border-color: #c4b5fd;
  }}
  .empty-state {{
    text-align: center;
    padding: 36px 16px;
    color: var(--muted);
    background: var(--surface);
    border: 1px dashed var(--line-strong);
    border-radius: 10px;
  }}
</style>
</head>
<body>
<header class="topbar">
  <div class="top-row">
    <div class="title-block">
      <h1>MEI Review Workbench Index · Scheidt, <em>Tabulatura Nova</em></h1>
      <div class="sub">{html.escape(data["edition"])} · Work mode (<code>01_scheidt_tabulatura_nova_final/*_corr.mei</code>)</div>
    </div>
    <div class="summary-pills">
      <span class="pill" id="sum-works">{data["total_works"]} works · {data["total_pages"]} pages</span>
      <span class="pill accent" id="sum-systems">Systems: 0 / {data["total_systems"]}</span>
      <span class="pill accent" id="sum-bars">Bars: 0 / {data["total_bars"]}</span>
      <span class="pill pass is-hidden" id="sum-pages-done">Pages complete: 0</span>
      <span class="pill minor is-hidden" id="sum-issues">Issues: 0</span>
      <span class="pill edit is-hidden" id="sum-edits">Pending edits: 0</span>
      <span class="pill is-hidden" id="sum-disk-sync"></span>
    </div>
  </div>
  <div class="controls-row">
    <div class="seg" id="part-filter" role="group" aria-label="Filter by part">
      {"".join(part_buttons)}
    </div>
    <div class="seg" id="status-filter" role="group" aria-label="Filter by review status">
      <button type="button" class="seg-btn active" data-status="all">All</button>
      <button type="button" class="seg-btn" data-status="pending">Pending human review</button>
      <button type="button" class="seg-btn" data-status="in_progress">In progress</button>
      <button type="button" class="seg-btn" data-status="issues">Issues / edits</button>
      <button type="button" class="seg-btn" data-status="done">Done / corrected</button>
    </div>
    <input type="search" id="search-input" class="search" placeholder="Filter by title, SSWV, page (e.g. 11, Passamezzo, Canon)…" aria-label="Search works and pages">
    <a href="#" id="next-page-btn" class="cta-btn is-hidden">Next unreviewed page →</a>
    <button type="button" id="export-all-btn" class="cta-btn secondary">Export All Reviews (JSON)</button>
  </div>
</header>

<main>
  <div class="banner is-hidden" id="file-origin-banner">
    Opened via <code>file://</code> — browser <code>localStorage</code> may not sync between this index and individual workbench pages.
    For disk autosave and live progress tracking, run <code>.venv/bin/python scripts/review_server.py</code> from the repo root and open
    <code>http://localhost:8000/validation/runs/index.html</code>.
  </div>

  <details class="help-box">
    <summary>Workflow commands (serve locally, apply a review bundle, refresh index)</summary>
    <pre># 1. Start the local autosave server on port 8000
.venv/bin/python scripts/review_server.py
# Open: http://localhost:8000/validation/runs/index.html

# 2. Inspect the disk bundle or use a file from Export All Reviews (JSON)
LC_NUMERIC=C MPLCONFIGDIR=.venv/.mplconfig .venv/bin/python scripts/apply_review_exports.py \\
  --review-bundle validation/runs/local_review_state.json --summary-only
# Use --dry-run to validate edited works, then --in-place to apply them.

# 3. Re-render a work after edits and refresh this index
LC_NUMERIC=C MPLCONFIGDIR=.venv/.mplconfig .venv/bin/python scripts/build_review_index.py --render-work &lt;work_key&gt;</pre>
  </details>

  <div id="parts-container"></div>
  <div id="empty-state" class="empty-state is-hidden">No works match the current filters.</div>
</main>

<script type="application/json" id="review-index-data">{payload_json}</script>
<script>
(function () {{
  'use strict';

  const DATA = JSON.parse(document.getElementById('review-index-data').textContent || '{{}}');
  const WORKS = Array.isArray(DATA.works) ? DATA.works : [];
  const PAGES = WORKS.flatMap((w) => w.pages || []);
  const EDIT_KEYS = ['system_mei_edits', 'measure_mei_edits', 'zone_edits', 'facs_links'];
  let diskEntries = {{}};
  let diskSyncAvailable = false;
  let diskRefresh = null;

  if (window.location.protocol === 'file:') {{
    const banner = document.getElementById('file-origin-banner');
    if (banner) banner.classList.remove('is-hidden');
  }}

  const state = {{
    part: 'all',
    status: 'all',
    query: '',
  }};

  function escHtml(s) {{
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }}

  function objectMap(value) {{
    return value && typeof value === 'object' && !Array.isArray(value) ? value : {{}};
  }}

  function storageKey(page, unitId = page.unit_id) {{
    return 'ddt-01-review-v2:' + page.bsb_stem + ':' + (unitId ? unitId + ':' : '') + page.review_id;
  }}

  function readLocalReview(page) {{
    try {{
      const raw = localStorage.getItem(storageKey(page))
        || (page.unit_id ? localStorage.getItem(storageKey(page, '')) : null);
      if (raw) return objectMap(JSON.parse(raw));
      const legacy = localStorage.getItem('ddt-01-3pane-review:' + page.bsb_stem + ':' + page.review_id);
      if (legacy) return {{ grades: objectMap(JSON.parse(legacy)) }};
    }} catch (_err) {{
      // Storage may be disabled or contain a malformed snapshot.
    }}
    return {{}};
  }}

  function gradeOf(rec) {{
    return typeof rec === 'string' ? rec : objectMap(rec).grade;
  }}

  function hasNote(rec) {{
    return typeof rec?.note === 'string' && rec.note.trim() !== '';
  }}

  function hasActivity(entry) {{
    return ['grades', 'system_grades'].some((key) => Object.values(objectMap(entry?.[key])).some((rec) =>
      (typeof gradeOf(rec) === 'string' && gradeOf(rec) !== '') || hasNote(rec)
    )) || EDIT_KEYS.some((key) => Object.keys(objectMap(entry?.[key])).length > 0);
  }}

  function timestamp(entry) {{
    const value = entry?.saved_utc;
    return typeof value === 'string' && /^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T[0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}(?:[.][0-9]+)?(?:Z|[+-][0-9]{{2}}:[0-9]{{2}})$/.test(value)
      ? Date.parse(value) : NaN;
  }}

  function mergedReview(page) {{
    const local = readLocalReview(page);
    const disk = diskEntries[storageKey(page)];
    if (!hasActivity(disk)) return local;
    const localTs = timestamp(local);
    const diskTs = timestamp(disk);
    if (Number.isFinite(localTs) && Number.isFinite(diskTs)) {{
      return diskTs > localTs ? disk : local;
    }}
    return hasActivity(local) ? local : disk;
  }}

  function gradeMap(value) {{
    return Object.fromEntries(Object.entries(objectMap(value)).map(([id, rec]) =>
      [id, typeof rec === 'string' ? {{ grade: rec, note: '' }} : rec]
    ));
  }}

  function bundleEntry(page, saved, savedUtc) {{
    const progress = readPageProgress(saved);
    return {{
      storage_key: storageKey(page),
      saved_utc: savedUtc,
      meta: {{
        edited_mei_rel: page.edited_mei_rel,
        surface_id: page.surface_id,
        surface_index: page.page_idx,
        bsb_stem: page.bsb_stem,
        physical_bsb_stem: page.physical_bsb_stem,
        unit_id: page.unit_id,
        review_id: page.review_id,
        printed_page: page.printed_page,
        total_systems: page.total_systems,
        total_bars: page.total_bars,
        workbench_version: 3,
      }},
      summary: {{
        ...objectMap(saved.summary),
        total: page.total_bars, graded: progress.graded, pass: progress.passed,
        total_systems: page.total_systems, sys_graded: progress.sysGraded, sys_pass: progress.sysPassed,
        mei_edits: progress.meiEdits, zone_edits: progress.zoneEdits,
      }},
      system_grades: gradeMap(saved.system_grades),
      grades: gradeMap(saved.grades),
      ...Object.fromEntries(EDIT_KEYS.map((key) => [key, objectMap(saved[key])])),
      mei_edit_baselines: {{
        measures: objectMap(saved.mei_edit_baselines?.measures),
        systems: objectMap(saved.mei_edit_baselines?.systems),
      }},
      ...(saved.legacy_mei_edit_targets ? {{ legacy_mei_edit_targets: saved.legacy_mei_edit_targets }} : {{}}),
    }};
  }}

  function showDiskStatus(message, pass) {{
    const pill = document.getElementById('sum-disk-sync');
    if (!pill) return;
    pill.textContent = message;
    pill.classList.remove('is-hidden');
    pill.classList.toggle('pass', pass);
    pill.classList.toggle('minor', !pass);
  }}

  async function loadDiskEntries() {{
    const res = await fetch('/api/review-state', {{ cache: 'no-store' }});
    if (!res.ok) throw new Error('Review sync request failed');
    const data = await res.json();
    if (data?.server !== true || data.kind !== 'review-workbench-bundle' || data.format_version !== 1) {{
      throw new Error('Review sync response invalid');
    }}
    diskEntries = objectMap(data.entries);
  }}

  function refreshDisk(initial = false) {{
    if (diskRefresh) return diskRefresh;
    diskRefresh = (async () => {{
      try {{
        await loadDiskEntries();
        diskSyncAvailable = true;
        if (initial) {{
          const entries = {{}};
          for (const page of PAGES) {{
            const key = storageKey(page);
            const local = readLocalReview(page);
            const disk = diskEntries[key];
            const localTs = timestamp(local);
            const diskTs = timestamp(disk);
            if (hasActivity(local) && (!hasActivity(disk) || !Number.isFinite(diskTs) || localTs > diskTs)) {{
              entries[key] = bundleEntry(page, local, local.saved_utc);
            }} else if (!hasActivity(local) && hasActivity(disk) && Number.isFinite(localTs) && (!Number.isFinite(diskTs) || localTs >= diskTs)) {{
              entries[key] = {{ storage_key: key, saved_utc: local.saved_utc, clear: true }};
            }}
          }}
          if (Object.keys(entries).length) {{
            const res = await fetch('/api/review-state', {{
              method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
              body: JSON.stringify({{ entries, mode: 'merge' }}),
            }});
            if (!res.ok || (await res.json())?.ok !== true) throw new Error('Review backfill failed');
            await loadDiskEntries();
          }}
        }}
        showDiskStatus('Disk synced · ' + Object.keys(diskEntries).length + ' reviews', true);
      }} catch (_err) {{
        if (diskSyncAvailable) showDiskStatus('Disk sync failed', false);
      }} finally {{
        diskRefresh = null;
        render();
      }}
    }})();
    return diskRefresh;
  }}

  function readPageProgress(saved) {{
    const out = {{
      graded: 0,
      passed: 0,
      sysGraded: 0,
      sysPassed: 0,
      minor: 0,
      major: 0,
      noteOnly: 0,
      meiEdits: 0,
      zoneEdits: 0,
    }};
    for (const entry of Object.values(objectMap(saved.grades))) {{
      const g = gradeOf(entry);
      if (g === 'pass') {{ out.graded++; out.passed++; }}
      else if (g === 'minor') {{ out.graded++; out.minor++; }}
      else if (g === 'major') {{ out.graded++; out.major++; }}
      if (g !== 'minor' && g !== 'major' && hasNote(entry)) out.noteOnly++;
    }}
    for (const entry of Object.values(objectMap(saved.system_grades))) {{
      const g = gradeOf(entry);
      if (g === 'pass') {{ out.sysGraded++; out.sysPassed++; }}
      else if (g === 'minor') {{ out.sysGraded++; out.minor++; }}
      else if (g === 'major') {{ out.sysGraded++; out.major++; }}
      if (g !== 'minor' && g !== 'major' && hasNote(entry)) out.noteOnly++;
    }}
    out.meiEdits = Object.keys(objectMap(saved.measure_mei_edits)).length
      + Object.keys(objectMap(saved.system_mei_edits)).length;
    out.zoneEdits = Object.keys(objectMap(saved.zone_edits)).length
      + Object.keys(objectMap(saved.facs_links)).length;
    return out;
  }}

  function evaluatePageState(work, page, prog) {{
    const totalBars = Number(page.total_bars || 0);
    const totalSystems = Number(page.total_systems || 0);
    const totalEdits = prog.meiEdits + prog.zoneEdits;
    const hasBlocking = prog.minor > 0 || prog.major > 0 || totalEdits > 0;
    const tr = page.tracked_review && typeof page.tracked_review === 'object' ? page.tracked_review : null;
    const trackedPass = Boolean(
      tr
      && tr.status === 'pass'
      && Number(tr.issues || 0) === 0
      && Number(tr.mei_edits || 0) === 0
    );
    const workCorrected = work.editorial_status === 'corrected';
    const localBarsDone = totalBars > 0 && prog.passed >= totalBars;
    const localSystemsDone = totalSystems > 0 && prog.sysPassed >= totalSystems;
    const isTrackedVerified = workCorrected || trackedPass;
    const isDone = !hasBlocking && (localBarsDone || localSystemsDone || isTrackedVerified);

    let effBars = Math.min(prog.graded, totalBars);
    let effSys = Math.min(prog.sysGraded, totalSystems);
    if (isDone) {{
      effBars = totalBars;
      effSys = totalSystems;
    }} else {{
      if (tr && Number(tr.systems_passed || 0) > effSys) {{
        effSys = Math.min(Number(tr.systems_passed || 0), totalSystems);
      }}
      if (totalSystems > 0 && effSys > 0) {{
        const sysBarEquiv = Math.round((effSys / totalSystems) * totalBars);
        if (sysBarEquiv > effBars) effBars = Math.min(sysBarEquiv, totalBars);
      }}
    }}
    return {{
      totalBars,
      totalSystems,
      totalEdits,
      hasBlocking,
      trackedPass,
      workCorrected,
      isTrackedVerified,
      localBarsDone,
      localSystemsDone,
      isDone,
      effBars,
      effSys,
    }};
  }}

  function render() {{
    const container = document.getElementById('parts-container');
    const emptyEl = document.getElementById('empty-state');
    const q = state.query.trim().toLowerCase();

    let totGraded = 0;
    let totBars = 0;
    let totSysGraded = 0;
    let totSystems = 0;
    let totPagesDone = 0;
    let totIssues = 0;
    let totEdits = 0;
    let totActiveReviews = 0;
    let nextUnreviewed = null;

    const enriched = WORKS.map((w) => {{
      const pages = (w.pages || []).map((p) => {{
        const merged = mergedReview(p);
        if (hasActivity(merged)) totActiveReviews++;
        const prog = readPageProgress(merged);
        const ev = evaluatePageState(w, p, prog);
        totGraded += ev.effBars;
        totBars += ev.totalBars;
        totSysGraded += ev.effSys;
        totSystems += ev.totalSystems;
        if (ev.isDone) totPagesDone++;
        totIssues += prog.minor + prog.major;
        totEdits += ev.totalEdits;
        if (!nextUnreviewed && !ev.isDone && (state.part === 'all' || w.part_key === state.part)) {{
          nextUnreviewed = {{ href: p.href, label: w.label + ' · p. ' + p.printed_page }};
        }}
        return {{ ...p, prog, ...ev }};
      }});
      const wGraded = pages.reduce((acc, p) => acc + p.effBars, 0);
      const wBars = pages.reduce((acc, p) => acc + p.totalBars, 0);
      const wSysGraded = pages.reduce((acc, p) => acc + p.effSys, 0);
      const wSys = pages.reduce((acc, p) => acc + p.totalSystems, 0);
      const wPagesDone = pages.reduce((acc, p) => acc + (p.isDone ? 1 : 0), 0);
      const wMinor = pages.reduce((acc, p) => acc + p.prog.minor, 0);
      const wMajor = pages.reduce((acc, p) => acc + p.prog.major, 0);
      const wNotes = pages.reduce((acc, p) => acc + p.prog.noteOnly, 0);
      const wEdits = pages.reduce((acc, p) => acc + p.totalEdits, 0);
      const hasWorkBlocking = wMinor > 0 || wMajor > 0 || wEdits > 0;
      const wDone = !hasWorkBlocking && (w.editorial_status === 'corrected' || (pages.length > 0 && pages.every((p) => p.isDone)));
      const wInProgress = !wDone && (wPagesDone > 0 || wGraded > 0 || wSysGraded > 0 || hasWorkBlocking);
      return {{ ...w, pages, wGraded, wBars, wSysGraded, wSys, wPagesDone, wMinor, wMajor, wNotes, wEdits, wDone, wInProgress }};
    }});

    const sysEl = document.getElementById('sum-systems');
    if (sysEl) sysEl.textContent = 'Systems: ' + totSysGraded + ' / ' + totSystems;
    document.getElementById('sum-bars').textContent = 'Bars: ' + totGraded + ' / ' + totBars;
    const doneEl = document.getElementById('sum-pages-done');
    doneEl.textContent = 'Pages complete: ' + totPagesDone + ' / ' + (DATA.total_pages || 0);
    doneEl.classList.toggle('is-hidden', totPagesDone === 0);
    const issEl = document.getElementById('sum-issues');
    issEl.textContent = 'Issues: ' + totIssues;
    issEl.classList.toggle('is-hidden', totIssues === 0);
    const edEl = document.getElementById('sum-edits');
    edEl.textContent = 'Pending edits: ' + totEdits;
    edEl.classList.toggle('is-hidden', totEdits === 0);
    const expBtn = document.getElementById('export-all-btn');
    if (expBtn) {{
      expBtn.textContent = totActiveReviews > 0
        ? 'Export All Reviews (' + totActiveReviews + ')'
        : 'Export All Reviews (JSON)';
    }}

    const nextBtn = document.getElementById('next-page-btn');
    if (nextUnreviewed) {{
      nextBtn.href = nextUnreviewed.href;
      nextBtn.textContent = 'Next unreviewed: ' + nextUnreviewed.label + ' →';
      nextBtn.classList.remove('is-hidden');
    }} else {{
      nextBtn.classList.add('is-hidden');
    }}

    const filtered = enriched.filter((w) => {{
      if (state.part !== 'all' && w.part_key !== state.part) return false;
      if (state.status === 'pending' && w.wDone) return false;
      if (state.status === 'in_progress' && !w.wInProgress) return false;
      if (state.status === 'issues' && (w.wMinor + w.wMajor + w.wEdits) === 0) return false;
      if (state.status === 'done' && !w.wDone) return false;
      if (q) {{
        const hay = [
          w.key, w.label, w.title, w.catalogue, w.page_range,
          ...(w.pages || []).map((p) => 'p.' + p.printed_page + ' ' + p.printed_page + ' ' + p.bsb_stem),
        ].join(' ').toLowerCase();
        if (!hay.includes(q)) return false;
      }}
      return true;
    }});

    if (!filtered.length) {{
      container.innerHTML = '';
      emptyEl.classList.remove('is-hidden');
      return;
    }}
    emptyEl.classList.add('is-hidden');

    const byPart = new Map();
    for (const w of filtered) {{
      if (!byPart.has(w.part_key)) byPart.set(w.part_key, []);
      byPart.get(w.part_key).push(w);
    }}

    const chunks = [];
    for (const [, works] of byPart.entries()) {{
      const first = works[0];
      const partPages = works.reduce((acc, w) => acc + w.pages.length, 0);
      const partPagesDone = works.reduce((acc, w) => acc + w.wPagesDone, 0);
      const partSys = works.reduce((acc, w) => acc + w.wSys, 0);
      const partSysGraded = works.reduce((acc, w) => acc + w.wSysGraded, 0);
      const partBars = works.reduce((acc, w) => acc + w.wBars, 0);
      const partGraded = works.reduce((acc, w) => acc + w.wGraded, 0);
      chunks.push('<section class="part-section">');
      chunks.push(
        '<div class="part-heading">'
        + '<h2>' + escHtml(first.part_label)
        + (first.part_subtitle ? ' — <em>' + escHtml(first.part_subtitle) + '</em>' : '')
        + '</h2>'
        + '<span class="part-meta">' + works.length + ' work' + (works.length === 1 ? '' : 's')
        + ' · ' + partPagesDone + '/' + partPages + ' pages · ' + partSysGraded + '/' + partSys + ' sys · ' + partGraded + '/' + partBars + ' bars</span>'
        + '</div>'
      );
      chunks.push('<div class="work-grid">');
      for (const w of works) {{
        const pct = w.wBars > 0
          ? Math.round((w.wGraded / w.wBars) * 100)
          : (w.wSys > 0 ? Math.round((w.wSysGraded / w.wSys) * 100) : 0);
        const cardCls = [
          'work-card',
          w.wDone ? 'is-corrected' : '',
          w.wMajor > 0 ? 'has-major' : ((w.wMinor > 0 || w.wEdits > 0) ? 'has-issues' : ''),
        ].filter(Boolean).join(' ');
        let statusLabel = 'pending human review';
        let statusCls = 'pending';
        if (w.editorial_status === 'corrected' && w.wDone) {{
          statusLabel = 'corrected ✓';
          statusCls = 'corrected';
        }} else if (w.editorial_status === 'corrected') {{
          statusLabel = 'corrected (local issues)';
          statusCls = 'pending';
        }} else if (w.wDone) {{
          statusLabel = 'all pages passed ✓';
          statusCls = 'corrected';
        }} else if (w.wPagesDone > 0) {{
          statusLabel = w.wPagesDone + '/' + w.pages.length + ' pages passed';
          statusCls = 'pending';
        }}

        chunks.push('<article class="' + cardCls + '">');
        chunks.push('<div class="work-head">');
        chunks.push(
          '<div class="work-title-line">'
          + '<span class="work-label">' + escHtml(w.label) + '</span>'
          + '<span class="work-title">' + escHtml(w.title) + '</span>'
          + (w.catalogue ? '<span class="work-cat">' + escHtml(w.catalogue) + '</span>' : '')
          + '</div>'
        );
        const trackTitle = w.wPagesDone + '/' + w.pages.length + ' pages · '
          + w.wSysGraded + '/' + w.wSys + ' sys · '
          + w.wGraded + '/' + w.wBars + ' bars (' + pct + '%)';
        chunks.push(
          '<div class="work-stats">'
          + '<span>' + escHtml(w.page_range) + ' · ' + escHtml(w.layout_label) + ' · ' + w.wBars + ' bars</span>'
          + '<span class="progress-track" title="' + escHtml(trackTitle) + '">'
          + '<span class="progress-fill" style="width:' + pct + '%"></span></span>'
          + '<span class="status-badge ' + statusCls + '">' + escHtml(statusLabel) + '</span>'
          + '</div>'
        );
        chunks.push('</div>');

        chunks.push('<div class="page-pills">');
        for (const p of w.pages) {{
          const pg = p.prog;
          const totalEdits = p.totalEdits;
          let pCls = 'page-pill';
          if (pg.major > 0) pCls += ' st-major';
          else if (pg.minor > 0) pCls += ' st-minor';
          else if (p.isDone) pCls += ' st-done';
          else if (p.effSys > 0 || p.effBars > 0 || totalEdits > 0) pCls += ' st-progress';

          let badgeHtml = '';
          if (p.isDone) {{
            badgeHtml += '<span class="p-badge">✓</span>';
          }} else if (pg.sysGraded > 0 && pg.graded === 0) {{
            badgeHtml += '<span class="p-badge">' + pg.sysGraded + '/' + p.total_systems + 's</span>';
          }} else if (pg.graded > 0 && pg.sysGraded === 0) {{
            badgeHtml += '<span class="p-badge">' + pg.graded + '/' + p.total_bars + '</span>';
          }} else if (pg.sysGraded > 0 && pg.graded > 0) {{
            badgeHtml += '<span class="p-badge">' + pg.sysGraded + '/' + p.total_systems + 's · ' + pg.graded + '/' + p.total_bars + 'b</span>';
          }}
          if (pg.major > 0) badgeHtml += '<span class="p-badge">!' + pg.major + '</span>';
          if (pg.minor > 0) badgeHtml += '<span class="p-badge">~' + pg.minor + '</span>';
          if (pg.noteOnly > 0) badgeHtml += '<span class="p-badge">' + pg.noteOnly + ' note(s)</span>';
          if (totalEdits > 0) badgeHtml += '<span class="p-badge edits">✎' + totalEdits + '</span>';

          const tipParts = [
            'DdT p. ' + p.printed_page + ' (' + p.bsb_stem + ')',
            p.total_systems + ' sys · ' + p.total_bars + ' bars',
            'Gate: ' + (p.gate_passed ? 'PASS' : 'FAIL') + ' (' + p.gate_blocking_errors + ' err, ' + p.gate_warnings + ' warn)',
          ];
          if (p.tracked_review && p.tracked_review.status) {{
            const tr = p.tracked_review;
            const trMeta = [tr.status, tr.date, tr.reviewer].filter(Boolean).join(', ');
            tipParts.push('Tracked review: ' + trMeta);
          }} else if (w.editorial_status === 'corrected') {{
            tipParts.push('Tracked status: corrected' + (w.review_date ? ' (' + w.review_date + ')' : ''));
          }}
          if (pg.sysGraded > 0) {{
            tipParts.push('Local systems: ' + pg.sysPassed + '/' + p.total_systems + ' pass (' + pg.sysGraded + ' graded)');
          }}
          if (pg.graded > 0) {{
            tipParts.push('Local bars: ' + pg.passed + '/' + p.total_bars + ' pass (' + pg.graded + ' graded)');
          }}
          const tip = tipParts.join(' · ');

          chunks.push(
            '<a class="' + pCls + '" href="' + escHtml(p.href) + '" title="' + escHtml(tip) + '">'
            + '<span class="p-num">p. ' + escHtml(p.printed_page) + '</span>'
            + '<span class="p-meta">' + p.total_bars + 'b</span>'
            + badgeHtml
            + '</a>'
          );
        }}
        if (!w.pages.length) {{
          chunks.push('<span class="status-badge">Not rendered yet</span>');
        }}
        chunks.push('</div>');
        chunks.push('</article>');
      }}
      chunks.push('</div></section>');
    }}
    container.innerHTML = chunks.join('');
  }}

  document.getElementById('part-filter').addEventListener('click', (e) => {{
    const btn = e.target.closest('.seg-btn');
    if (!btn) return;
    state.part = btn.dataset.part || 'all';
    for (const b of document.querySelectorAll('#part-filter .seg-btn')) {{
      b.classList.toggle('active', b === btn);
    }}
    render();
  }});

  document.getElementById('status-filter').addEventListener('click', (e) => {{
    const btn = e.target.closest('.seg-btn');
    if (!btn) return;
    state.status = btn.dataset.status || 'all';
    for (const b of document.querySelectorAll('#status-filter .seg-btn')) {{
      b.classList.toggle('active', b === btn);
    }}
    render();
  }});

  document.getElementById('search-input').addEventListener('input', (e) => {{
    state.query = e.target.value || '';
    render();
  }});

  const exportBtn = document.getElementById('export-all-btn');
  exportBtn?.addEventListener('click', async () => {{
    if (diskRefresh) await diskRefresh;
    const now = new Date().toISOString();
    const entries = {{}};
    for (const page of PAGES) {{
      const saved = mergedReview(page);
      if (!hasActivity(saved)) continue;
      const savedUtc = Number.isFinite(timestamp(saved)) ? new Date(saved.saved_utc).toISOString() : now;
      entries[storageKey(page)] = bundleEntry(page, saved, savedUtc);
    }}
    const bundle = {{
      format_version: 1, kind: 'review-workbench-bundle', updated_utc: now,
      source: 'index_export', entries,
    }};
    const blob = new Blob([JSON.stringify(bundle, null, 2) + '\\n'], {{ type: 'application/json' }});
    const href = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = href;
    link.download = 'ddt1_reviews_bundle_' + now.slice(0, 19).replace('T', '_').replace(/[-:]/g, '') + '.json';
    link.click();
    URL.revokeObjectURL(href);
    const count = Object.keys(entries).length;
    exportBtn.textContent = 'Exported ' + count + (count === 1 ? ' review' : ' reviews');
  }});

  window.addEventListener('storage', render);
  document.addEventListener('visibilitychange', () => {{
    if (document.hidden) return;
    render();
    if (diskSyncAvailable) void refreshDisk();
  }});

  render();
  if (typeof fetch === 'function' && ['http:', 'https:'].includes(window.location.protocol)) {{
    void refreshDisk(true);
  }}
}})();
</script>
</body>
</html>
"""
    _atomic_write_text(out_html, doc)
    return out_html


def _select_works(
    manifest_works: list[dict[str, Any]],
    *,
    render_part: str | None,
    render_works: list[str] | None,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    wanted_keys = set(render_works or [])
    for w in manifest_works:
        key = w["key"]
        match_part = bool(
            render_part
            and (render_part == "all" or key.startswith(f"{render_part}_"))
        )
        match_key = key in wanted_keys
        if (match_part or match_key) and key not in seen:
            selected.append(w)
            seen.add(key)
    missing = sorted(wanted_keys - seen)
    if missing:
        raise SystemExit(f"Unknown --render-work key(s): {', '.join(missing)}")
    return selected


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--render-part",
        choices=("part1", "part2", "part3", "all"),
        default=None,
        help="Batch-render all works in the given part in work mode from *_corr.mei",
    )
    ap.add_argument(
        "--render-work",
        action="append",
        default=None,
        help="Render a specific work key in work mode (repeatable)",
    )
    ap.add_argument(
        "--workers",
        type=int,
        default=min(8, os.cpu_count() or 4),
        help="Parallel worker processes for batch rendering (default: min(8, nproc))",
    )
    ap.add_argument(
        "--cleanup-legacy-part1",
        action="store_true",
        help="Remove superseded Part I page-mode review_*_stage3.html and render dirs after rendering",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output index HTML path (default: <root>/validation/runs/index.html)",
    )
    ap.add_argument(
        "--no-index",
        action="store_true",
        help="Skip writing validation/runs/index.html",
    )
    ap.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Repository root (default: project root)",
    )
    ap.add_argument(
        "--position-check",
        action="store_true",
        help="Compute CV notehead-position flags and Staff Ruler overlays for rendered Workbench pages",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ensure_c_locale()
    args = build_arg_parser().parse_args(argv)
    root = args.root.resolve()
    manifest = json.loads((root / "validation" / "editorial-works.json").read_text(encoding="utf-8"))
    to_render = _select_works(
        manifest.get("works", []),
        render_part=args.render_part,
        render_works=args.render_work,
    )

    if to_render:
        t_start = time.monotonic()
        workers = max(1, min(int(args.workers), len(to_render)))
        print(f"Rendering {len(to_render)} work(s) in work mode with {workers} worker(s)...", flush=True)
        payloads = [(w, str(root), True, bool(args.position_check)) for w in to_render]
        results: list[dict[str, Any]] = []
        if workers == 1:
            for item in payloads:
                res = _render_work_worker(item)
                results.append(res)
                print(
                    f"  [ok] {res['work_key']:32s} | {len(res['pages']):2d} page(s) | "
                    f"warn={res['warning_count']:2d} | {res['elapsed_s']:.1f}s",
                    flush=True,
                )
        else:
            with concurrent.futures.ProcessPoolExecutor(max_workers=workers) as ex:
                fut_to_key = {ex.submit(_render_work_worker, item): item[0]["key"] for item in payloads}
                for fut in concurrent.futures.as_completed(fut_to_key):
                    res = fut.result()
                    results.append(res)
                    print(
                        f"  [ok] {res['work_key']:32s} | {len(res['pages']):2d} page(s) | "
                        f"warn={res['warning_count']:2d} | {res['elapsed_s']:.1f}s",
                        flush=True,
                    )
        total_p = sum(len(r["pages"]) for r in results)
        print(
            f"Rendered {total_p} page(s) across {len(results)} work(s) in {time.monotonic() - t_start:.1f}s "
            f"(0 blocking errors).",
            flush=True,
        )

    if args.cleanup_legacy_part1:
        cleaned = cleanup_legacy_part1_htmls(root=root)
        print(
            f"Cleaned legacy Part I page-mode artifacts: {cleaned['removed_html']} HTML(s), "
            f"{cleaned['removed_dirs']} render dir(s).",
            flush=True,
        )

    if not args.no_index:
        out_html = (args.out or (root / "validation" / "runs" / "index.html")).resolve()
        data = collect_index_data(root=root, out_html=out_html)
        build_review_index_html(data, out_html=out_html)
        print(
            f"Wrote review index: {out_html} ({out_html.stat().st_size:,} bytes; "
            f"{data['total_works']} works, {data['total_pages']} pages, {data['total_bars']} bars).",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
