#!/usr/bin/env python3
"""Build an interactive MEI Review Workbench (v3) HTML page (Facsimile | AI-Edited MEI [| Raw OMR])."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.dsl import MEI, XML_ID, mei_measure_to_dsl
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.render import crop_facsimile_systems_and_measures, render_mei_page_and_crops
from ai_editorial_loop.review_3pane import (
    VALID_CODE_MODES,
    VALID_LAYOUTS,
    VALID_RAW_MODES,
    VALID_SCOPES,
    VALID_ZONE_MODES,
    VALID_ZOOMS,
    build_3pane_review_html,
    extract_edited_mei_details,
    group_section_measure_slices,
)


def _extract_raw_dsl(raw_mei: Path) -> dict[str, dict[str, list[str]]]:
    root = ET.parse(raw_mei).getroot()
    all_ties = list(root.findall(f".//{MEI}tie"))
    out: dict[str, dict[str, list[str]]] = {}
    for m in root.findall(f".//{MEI}measure"):
        mid = m.get(XML_ID, "")
        if mid:
            out[mid] = mei_measure_to_dsl(m, all_ties=all_ties, include_ids=False)
    return out


ZONE_COORDS = ("ulx", "uly", "lrx", "lry")


def _measure_zones(surface: ET.Element) -> dict[str, dict]:
    return {
        zid: {"zone_id": zid, **{key: int(round(float(zone.get(key) or 0))) for key in ZONE_COORDS}}
        for zone in surface.findall(f"{MEI}zone")
        if zone.get("type") in (None, "measure") and (zid := zone.get(XML_ID))
    }


def _facs_zone_id(measure: ET.Element) -> str:
    links = (measure.get("facs") or "").split()
    return links[0].removeprefix("#") if links else ""


def _crop_surface(
    surface: ET.Element, scan: Path, zone_systems: list[list[dict]], render_dir: Path, stem: str
) -> dict:
    from PIL import Image

    # Preserve the system indices even when a system has no linked scan boxes.
    crop_zones = [[z for z in system if all(k in z for k in ZONE_COORDS)] for system in zone_systems]
    graphic = surface.find(f"{MEI}graphic")
    g_w = int(round(float(graphic.get("width") or 0))) if graphic is not None else 0
    g_h = int(round(float(graphic.get("height") or 0))) if graphic is not None else 0
    has_four = all(surface.get(k) is not None for k in ZONE_COORDS)
    left = int(round(float(surface.get("ulx") or 0))) if has_four else 0
    top = int(round(float(surface.get("uly") or 0))) if has_four else 0
    right = int(round(float(surface.get("lrx") or g_w)))
    bottom = int(round(float(surface.get("lry") or g_h)))
    width, height = right - left, bottom - top
    if width > 0 and height > 0:
        with Image.open(scan) as image:
            image_width, image_height = image.size
        if (left, top, width, height) != (0, 0, image_width, image_height):
            crop_zones = [
                [
                    {
                        **z,
                        "ulx": round((z["ulx"] - left) * image_width / width),
                        "uly": round((z["uly"] - top) * image_height / height),
                        "lrx": round((z["lrx"] - left) * image_width / width),
                        "lry": round((z["lry"] - top) * image_height / height),
                    }
                    for z in system
                ]
                for system in crop_zones
            ]
    return crop_facsimile_systems_and_measures(scan, crop_zones, render_dir / "facs_crops", prefix=f"{stem}_facs")


def _stage_page_facs(
    args: argparse.Namespace, page_entry: dict, render_dir: Path, stem: str
) -> tuple[list[list[dict]], dict | None]:
    original = page_entry["zone_systems"]
    cached = (original, page_entry.get("facs_crops"))
    root = ET.parse(args.edited_mei).getroot()
    section = root.find(f".//{MEI}section")
    surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
    if section is None or not surfaces:
        return cached

    measures = {m.get(XML_ID): m for m in section.findall(f"{MEI}measure") if m.get(XML_ID)}
    links = {mid: zid for mid, measure in measures.items() if (zid := _facs_zone_id(measure))}
    prior_by_zone = {z["zone_id"]: z for system in original for z in system}
    prior_by_measure = {z["measure_id"]: z for z in prior_by_zone.values() if z.get("measure_id")}
    match_ids = set(prior_by_zone) | set(links.values())
    surface = max(surfaces, key=lambda s: len(_measure_zones(s).keys() & match_ids))
    zones = _measure_zones(surface)

    def geometry(records: dict[str, dict]) -> list[tuple]:
        return sorted((zid, *(z.get(key) for key in ZONE_COORDS)) for zid, z in records.items())

    if (links == {mid: z["zone_id"] for mid, z in prior_by_measure.items()}
            and geometry(zones) == geometry(prior_by_zone)):
        return cached
    scan_path = page_entry.get("facs_image")
    candidates = [
        args.facs_image,
        Path(scan_path) if scan_path else None,
        args.stage0_dir / scan_path if scan_path else None,
        (page_entry.get("facs_crops") or {}).get("source_image"),
        ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img" / f"{page_entry['bsb_stem']}.jpg",
    ]
    scan = next((Path(p) for p in candidates if p and Path(p).is_file()), None)
    if scan is None:
        return cached

    # Keep anonymous printed boxes from alignment-review manifests. Such boxes
    # provide facsimile context even when Stage 0 could not pair them to notation.
    if not prior_by_measure and not links:
        rebuilt = [[{**z, **zones[z["zone_id"]]} for z in system if z["zone_id"] in zones] for system in original]
        added = zones.keys() - prior_by_zone.keys()
        if added:
            rebuilt.append([zones[zid] for zid in sorted(added)])
    else:
        surface_id = surface.get(XML_ID) if len(surfaces) > 1 else None
        _, systems = group_section_measure_slices(section, surface_id=surface_id)
        rebuilt = []
        for mids in systems:
            system = []
            for mid in mids:
                zid = links.get(mid, "")
                previous = prior_by_measure.get(mid)
                if previous is None:
                    same_zone = prior_by_zone.get(zid, {})
                    previous = same_zone if same_zone.get("measure_id") not in measures else {}
                metadata = {k: v for k, v in previous.items() if k not in ZONE_COORDS}
                system.append({
                    **metadata, **zones.get(zid, {}),
                    "zone_id": zid, "measure_id": mid, "measure_n": measures[mid].get("n", ""),
                })
            rebuilt.append(system)

    return rebuilt, _crop_surface(surface, scan, rebuilt, render_dir, stem)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", type=int, default=None, help="BSB image number (e.g. 25 for bsb00023110_00025)")
    parser.add_argument("--unit", default=None, help="Optional unit_id key in stage0_manifest.json (for split canon units)")
    parser.add_argument("--stage0-dir", type=Path, default=None, help="Stage 0 output directory containing stage0_manifest.json")
    parser.add_argument("--edited-mei", type=Path, default=None, help="Stage 0 or AI-edited MEI file to review")
    parser.add_argument("--work-mei", type=Path, default=None, help="Optional assembled *_corr.mei work file to review directly (no --stage0-dir required)")
    parser.add_argument("--work-page", type=int, default=1, help="1-based page/surface index within --work-mei (default: 1)")
    parser.add_argument("--system-offset", type=int, default=None, help="Optional 0-based printed-page system offset for --work-mei split canons (auto-detected if omitted)")
    parser.add_argument("--facs-image", type=Path, default=None, help="Optional local BSB scan image path")
    parser.add_argument("--out", type=Path, required=True, help="Output HTML file path")
    parser.add_argument("--render-dir", type=Path, default=None, help="Directory for edited MEI PNG/SVG renders (default: <out_stem>_edited_renders next to HTML)")
    parser.add_argument("--title", default=None, help="Custom page title")
    parser.add_argument("--default-scope", choices=sorted(VALID_SCOPES), default="both", help="Initial review scope (default: both)")
    parser.add_argument("--default-layout", choices=sorted(VALID_LAYOUTS), default="stacked", help="Initial pane layout (default: stacked)")
    parser.add_argument("--default-raw", choices=sorted(VALID_RAW_MODES), default="hidden", help="Initial Raw OMR pane visibility (default: hidden)")
    parser.add_argument("--default-code", choices=sorted(VALID_CODE_MODES), default="mei", help="Initial code drawer view (default: mei)")
    parser.add_argument("--default-zoom", choices=sorted(VALID_ZOOMS), default="m", help="Initial image zoom preset (default: m)")
    parser.add_argument("--default-zones", choices=sorted(VALID_ZONE_MODES), default="view", help="Initial facsimile bounding-box mode (default: view)")
    parser.add_argument("--position-check", action="store_true", help="Compute CV notehead-position flags and Staff Ruler overlay")
    parser.add_argument("--position-json", type=Path, default=None, help="Optional precomputed position-check JSON payload")
    args = parser.parse_args(argv)

    if args.work_mei is not None:
        return _run_work_mei_mode(args, parser)

    if args.stage0_dir is None or args.edited_mei is None:
        parser.error("Either --work-mei OR (--stage0-dir and --edited-mei) must be provided")

    manifest = json.loads((args.stage0_dir / "stage0_manifest.json").read_text(encoding="utf-8"))
    if args.unit:
        page_entry = next((p for p in manifest["pages"] if p.get("unit_id") == args.unit or p["bsb_stem"] == args.unit), None)
        if page_entry is None:
            parser.error(f"Unit {args.unit} not found in {args.stage0_dir / 'stage0_manifest.json'}")
        stem = page_entry.get("unit_id") or page_entry["bsb_stem"]
    elif args.page is not None:
        stem = f"bsb00023110_{args.page:05d}"
        page_entry = next((p for p in manifest["pages"] if p["bsb_stem"] == stem), None)
        if page_entry is None:
            parser.error(f"Page {stem} not found in {args.stage0_dir / 'stage0_manifest.json'}")
    else:
        parser.error("Either --page or --unit must be provided")

    aligned = page_entry.get("facs_systems_aligned", not page_entry.get("zone_mismatch"))
    render_dir = args.render_dir or (args.out.parent / f"{args.out.stem}_edited_renders")
    gate = run_deterministic_gate(
        args.edited_mei,
        staff_roles=page_entry.get("staff_roles"),
        page_mode=True,
        expected_pages=1 if aligned else None,
        expected_systems=page_entry["zone_system_count"] if aligned else None,
        render_dir=render_dir,
        render_prefix=f"{stem}_edited",
        render_measures=True,
    )
    edited_crops = gate.get("verovio") or render_mei_page_and_crops(
        args.edited_mei, render_dir, prefix=f"{stem}_edited", render_measures=True
    )
    zone_systems, facs_crops = _stage_page_facs(args, page_entry, render_dir, stem)
    bundles = build_page_system_bundles(
        args.edited_mei,
        printed_page=page_entry["printed_page"],
        bsb_stem=page_entry["bsb_stem"],
        zone_systems=zone_systems,
        facs_crops=facs_crops,
        verovio_crops=edited_crops,
        gate_report=gate,
        system_offset=int(page_entry.get("system_offset", 0)),
    )
    raw_mei_raw = page_entry.get("raw_mei")
    raw_mei_path = Path(raw_mei_raw) if raw_mei_raw else None
    raw_dsl = _extract_raw_dsl(raw_mei_path) if raw_mei_path and raw_mei_path.is_file() else {}
    m_mei, m_ev, s_mei, s_ev = extract_edited_mei_details(args.edited_mei, bundles)

    position_data = None
    if args.position_json is not None and args.position_json.is_file():
        position_data = json.loads(args.position_json.read_text(encoding="utf-8"))
    elif args.position_check:
        scan_cand = next(
            (
                Path(p)
                for p in (
                    args.facs_image,
                    page_entry.get("facs_image"),
                    (facs_crops or {}).get("source_image"),
                    ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img" / f"{page_entry['bsb_stem']}.jpg",
                )
                if p and Path(p).is_file()
            ),
            None,
        )
        if scan_cand is not None:
            from ai_editorial_loop import notehead_geometry as ng

            page_geom = ng.load_page(scan_cand, zone_systems)
            pos_res = ng.score_notes(args.edited_mei, page_geom)
            position_data = ng.build_workbench_position_data(args.edited_mei, page_geom, pos_res)

    title = args.title or f"MEI Review Workbench · {stem} (DdT p. {page_entry['printed_page']})"
    out_path = build_3pane_review_html(
        title=title,
        bsb_stem=stem,
        physical_bsb_stem=page_entry["bsb_stem"],
        unit_id=page_entry.get("unit_id") or "",
        printed_page=page_entry["printed_page"],
        bundles=bundles,
        raw_crops=page_entry.get("raw_crops"),
        edited_crops=edited_crops,
        raw_dsl_by_measure=raw_dsl,
        edited_mei_path=args.edited_mei,
        edited_mei_by_measure=m_mei,
        events_by_measure=m_ev,
        edited_mei_by_system=s_mei,
        events_by_system=s_ev,
        facs_crops=facs_crops,
        stage0_dir=args.stage0_dir,
        render_mode="page",
        facs_image_path=args.facs_image,
        gate_report=gate,
        out_html=args.out,
        default_scope=args.default_scope,
        default_layout=args.default_layout,
        default_raw=args.default_raw,
        default_code=args.default_code,
        default_zoom=args.default_zoom,
        default_zones=args.default_zones,
        position_data=position_data,
    )
    print(f"Wrote 3-pane review HTML: {out_path} ({out_path.stat().st_size:,} bytes)")
    print(f"Gate passed={gate['passed']} blocking={gate['blocking_error_count']} warnings={gate['warning_count']}")
    return 0


def _run_work_mei_mode(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Render Review Workbench v3 directly for one page/surface of an assembled *_corr.mei work."""
    work_mei = Path(args.work_mei).resolve()
    if not work_mei.is_file():
        parser.error(f"Work MEI not found: {work_mei}")

    root = ET.parse(work_mei).getroot()
    surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
    if not surfaces:
        parser.error(f"No <surface> found in {work_mei}")
    page_idx = int(args.work_page)
    if page_idx < 1 or page_idx > len(surfaces):
        parser.error(f"--work-page {page_idx} out of range (1..{len(surfaces)})")

    surf = surfaces[page_idx - 1]
    surf_id = surf.get(XML_ID, "")
    g_el = surf.find(f"{MEI}graphic")
    g_target = g_el.get("target", "") if g_el is not None else ""
    m_stem = re.search(r"(bsb\d+_(\d{5}))", g_target)
    bsb_stem = m_stem.group(1) if m_stem else work_mei.stem
    printed_page = (int(m_stem.group(2)) - 20) if m_stem else page_idx

    zones_by_id = _measure_zones(surf)

    # Walk <section> to group measures belonging to this surface into <sb/> systems.
    sec = root.find(f".//{MEI}section")
    if sec is None:
        parser.error(f"No <section> found in {work_mei}")
    in_page = False
    cur_sys: list[dict] = []
    zone_systems: list[list[dict]] = []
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
            zid = _facs_zone_id(ch)
            zrec = dict(zones_by_id.get(zid, {"zone_id": zid, "ulx": 0, "uly": 0, "lrx": 100, "lry": 100}))
            zrec["measure_id"] = mid
            zrec["measure_n"] = ch.get("n", "")
            cur_sys.append(zrec)
    if cur_sys:
        zone_systems.append(cur_sys)

    render_dir = args.render_dir or (args.out.parent / f"{args.out.stem}_edited_renders")
    gate = run_deterministic_gate(
        work_mei,
        page_mode=False,
        render_dir=render_dir,
        render_prefix=f"{work_mei.stem}_work",
        render_measures=True,
    )
    edited_all = gate.get("verovio") or render_mei_page_and_crops(
        work_mei, render_dir, prefix=f"{work_mei.stem}_work", render_measures=True
    )
    # Filter Verovio crops to the selected page_idx and renumber systems 1..K locally.
    page_sys_crops = [dict(s) for s in edited_all.get("systems", []) if int(s.get("page", 1)) == page_idx]
    for idx, s in enumerate(page_sys_crops, start=1):
        s["system"] = idx
    edited_crops = {
        **edited_all,
        "systems": page_sys_crops,
    }

    facs_crops = None
    local_scan = (
        Path(os.path.abspath(str(args.facs_image)))
        if args.facs_image is not None
        else (ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img" / f"{bsb_stem}.jpg")
    )
    if local_scan.is_file() and zone_systems:
        facs_crops = _crop_surface(surf, local_scan, zone_systems, render_dir, bsb_stem)

    # Auto-detect printed-page system offset for split works (e.g. Canones aliquot) when not explicit.
    system_offset = int(args.system_offset) if args.system_offset is not None else 0
    if args.system_offset is None and zone_systems:
        ann_xml = ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / f"{bsb_stem}_measure_annotations.xml"
        if ann_xml.is_file():
            try:
                import stage0_prepass as s0
                all_zones, _ = s0.load_annotation_zones(ann_xml, bsb_stem)
                all_page_systems, _ = s0.cluster_zones_into_systems(all_zones)
                first_sys_zids = {z.get("zone_id", "") for z in zone_systems[0] if z.get("zone_id")}
                for idx0, p_sys in enumerate(all_page_systems):
                    p_zids = {z.get("zone_id", "") for z in p_sys}
                    if first_sys_zids & p_zids:
                        system_offset = idx0
                        break
            except Exception:
                system_offset = 0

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
    if args.position_json is not None and args.position_json.is_file():
        position_data = json.loads(args.position_json.read_text(encoding="utf-8"))
    elif args.position_check and local_scan.is_file() and zone_systems:
        from ai_editorial_loop import notehead_geometry as ng

        page_geom = ng.load_page_for_mei(root, scan_path=local_scan, surface_index=page_idx)
        if page_geom is not None:
            page_mids = {m["measure_id"] for b in bundles for m in b.get("measures", []) if m.get("measure_id")}
            pos_res = ng.score_notes(root, page_geom, measure_ids=page_mids or None)
            position_data = ng.build_workbench_position_data(root, page_geom, pos_res)

    title = args.title or f"MEI Review Workbench · {work_mei.stem} p.{page_idx} ({bsb_stem}, DdT p. {printed_page})"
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
        facs_image_path=args.facs_image,
        gate_report=gate,
        out_html=args.out,
        default_scope=args.default_scope,
        default_layout=args.default_layout,
        default_raw=args.default_raw,
        default_code=args.default_code,
        default_zoom=args.default_zoom,
        default_zones=args.default_zones,
        position_data=position_data,
    )
    print(f"Wrote work review HTML: {out_path} ({out_path.stat().st_size:,} bytes)")
    print(f"Gate passed={gate['passed']} blocking={gate['blocking_error_count']} warnings={gate['warning_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
