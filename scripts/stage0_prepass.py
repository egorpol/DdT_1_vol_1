#!/usr/bin/env python3
"""Stage 0 deterministic pre-pass for DdT 1, Vol. 1 (Samuel Scheidt, Tabulatura Nova).

Transforms raw OMR page files into clean, layout-faithful Stage 0 MEI pages and
generates facsimile crops, aligned raw-OMR strips, Stage 0 Verovio renders,
deterministic gate baselines, and per-system context bundles ready for Stage 2
vision-assisted editing.

Deterministic transformations:
  1. Parse *_measure_annotations.xml and cluster zones into printed systems by y-band
     overlap (filtering known/geometric spurious header boxes such as 00071 zone 1).
  2. Strip all raw OMR <sb> and mid-page <pb> elements; insert one opening <pb>
     linked to <surface> and exact zone-system <sb/> breaks (before any system-opening
     mid-section <scoreDef>).
  3. Normalize Staff 2 layer numbers 5–8 -> 1–4.
  4. Normalize cut time (2/2 sym="cut" -> 4/2 sym="cut", never form="sym") and
     propagate active meter across continuation pages whose opening <scoreDef>
     carries no printed @sym (e.g. bsb00023110_00025 -> 00026 mm. 1–5 in 4/2 cut,
     switching at 00026 m. 6 to 4/4 common).
  5. Upgrade schema PIs / meiversion to 5.1+CMN, add IIIF canvas @corresp on <surface>,
     strip stale @ppq / @dur.ppq and bogus OMR metcon="false", strip attribute edge
     whitespace, and regenerate @accid.ges from written notation.
  6. Render BSB facsimile crops, aligned raw-OMR strips, and Stage 0 Verovio renders
     under strict LC_NUMERIC=C, plus run the deterministic gate and emit per-system
     context bundles.
"""
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.context_bundle import build_page_system_bundles, load_kritische_bemerkungen
from ai_editorial_loop.dsl import MEI, MEI_NS, XML_ID
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.locale_guard import ensure_c_locale
from ai_editorial_loop.patch_ops import serialize_mei_with_pis
from ai_editorial_loop.render import (
    crop_facsimile_systems_and_measures,
    render_mei_page_and_crops,
    render_raw_omr_system_strips,
)

DEFAULT_CORPUS_DIR = ROOT / "01_scheidt_tabulatura_nova_bsb00023110"
PAGE_OFFSET = 20  # printed_page = bsb_image_number - 20
CANVAS_PREFIX = "https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/"

# Confirmed non-music spurious measure boxes in *_measure_annotations.xml.
KNOWN_SPURIOUS_ZONES: set[tuple[str, str]] = {
    ("bsb00023110_00071", "zone_a6a4044aa6c7469483"),
}


def parse_page_spec(spec: str) -> list[int]:
    """Parse page lists/ranges such as '25-30', '25,26,71', or '25-27,30'."""
    pages: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s.strip()), int(hi_s.strip())
            if hi < lo:
                raise ValueError(f"Invalid descending page range: {part!r}")
            pages.extend(range(lo, hi + 1))
        else:
            pages.append(int(part))
    return sorted(set(pages))


def parse_meter_spec(spec: str | None) -> dict[str, Any] | None:
    """Parse CLI meter spec like '4/2:cut', '4/4:common', or '3/2'."""
    if not spec:
        return None
    sym = None
    frac = spec
    if ":" in spec:
        frac, sym = spec.split(":", 1)
        sym = sym.strip() or None
    count_s, unit_s = frac.split("/", 1)
    return {"count": count_s.strip(), "unit": unit_s.strip(), "sym": sym}


def load_annotation_zones(ann_path: Path, bsb_stem: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read measure zones from *_measure_annotations.xml, separating spurious header boxes."""
    root = ET.parse(ann_path).getroot()
    raw_zones: list[dict[str, Any]] = []
    for z in root.findall(f".//{MEI}zone"):
        if z.get("type") not in (None, "measure"):
            continue
        zid = z.get(XML_ID, "")
        ulx = int(float(z.get("ulx", "0")))
        uly = int(float(z.get("uly", "0")))
        lrx = int(float(z.get("lrx", "0")))
        lry = int(float(z.get("lry", "0")))
        raw_zones.append({
            "zone_id": zid,
            "ulx": ulx,
            "uly": uly,
            "lrx": lrx,
            "lry": lry,
            "width": lrx - ulx,
            "height": lry - uly,
        })

    kept: list[dict[str, Any]] = []
    filtered: list[dict[str, Any]] = []
    for z in raw_zones:
        if (bsb_stem, z["zone_id"]) in KNOWN_SPURIOUS_ZONES:
            filtered.append({**z, "reason": "known_spurious_header_box"})
            continue
        kept.append(z)
    return kept, filtered


def cluster_zones_into_systems(
    zones: list[dict[str, Any]],
    *,
    filter_geometric_header: bool = True,
) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """Cluster measure zones into horizontal systems by y-band overlap.

    Returns ``(systems, extra_filtered)`` where each system is sorted left-to-right
    by ``ulx`` and systems are sorted top-to-bottom by mean ``uly``.
    """
    if not zones:
        return [], []

    # Sort primarily by vertical midpoint so rows cluster cleanly regardless of XML order.
    ordered = sorted(zones, key=lambda z: ((z["uly"] + z["lry"]) / 2.0, z["ulx"]))
    raw_systems: list[list[dict[str, Any]]] = []

    for z in ordered:
        ymid = (z["uly"] + z["lry"]) / 2.0
        placed = False
        for sys_group in raw_systems:
            avg_y1 = sum(b["uly"] for b in sys_group) / len(sys_group)
            avg_y2 = sum(b["lry"] for b in sys_group) / len(sys_group)
            # Overlap check: midpoint lies inside the row's vertical band (with 10% tolerance).
            tol = (avg_y2 - avg_y1) * 0.10
            if (avg_y1 - tol) <= ymid <= (avg_y2 + tol):
                sys_group.append(z)
                placed = True
                break
        if not placed:
            raw_systems.append([z])

    for sys_group in raw_systems:
        sys_group.sort(key=lambda z: z["ulx"])
    raw_systems.sort(key=lambda g: sum(b["uly"] for b in g) / len(g))

    extra_filtered: list[dict[str, Any]] = []
    if filter_geometric_header and len(raw_systems) >= 2:
        first = raw_systems[0]
        if len(first) == 1 and first[0]["uly"] < 400 and first[0]["width"] < 900:
            # Verify it is an isolated header box above a normal wide system.
            second_w = max(b["lrx"] for b in raw_systems[1]) - min(b["ulx"] for b in raw_systems[1])
            if second_w > first[0]["width"] * 2.0:
                extra_filtered.append({**first[0], "reason": "geometric_spurious_header_box"})
                raw_systems = raw_systems[1:]

    return raw_systems, extra_filtered


def _set_meter_sig(ms: ET.Element, count: str, unit: str, sym: str | None) -> None:
    ms.set("count", str(count))
    ms.set("unit", str(unit))
    ms.attrib.pop("form", None)
    if sym:
        ms.set("sym", sym)
    else:
        ms.attrib.pop("sym", None)


def _normalize_meter_attrs(ms: ET.Element) -> dict[str, Any]:
    """Normalize raw OMR meterSig: 2/2 sym='cut' -> 4/2 sym='cut', never form='sym'."""
    count = ms.get("count") or "4"
    unit = ms.get("unit") or "4"
    sym = ms.get("sym")
    ms.attrib.pop("form", None)
    if sym == "cut" and count == "2" and unit == "2":
        count, unit = "4", "2"
    _set_meter_sig(ms, count, unit, sym)
    return {"count": count, "unit": unit, "sym": sym}


def _strip_edge_whitespace_on_tree(root: ET.Element) -> int:
    fixed = 0
    for el in root.iter():
        for k, v in list(el.attrib.items()):
            stripped = v.strip()
            if stripped != v:
                el.set(k, stripped)
                fixed += 1
    return fixed


def preprocess_page_mei(
    raw_mei_path: Path,
    ann_path: Path,
    *,
    bsb_stem: str,
    page_num: int,
    out_mei_path: Path,
    incoming_meter: dict[str, Any] | None = None,
    regen_accid_ges: bool = True,
) -> dict[str, Any]:
    """Run all deterministic Stage 0 transforms on one page MEI and write the cleaned file."""
    ET.register_namespace("", MEI_NS)
    root = ET.parse(raw_mei_path).getroot()
    root.set("meiversion", "5.1+CMN")

    # 1. Zones -> ground-truth systems
    zones, filtered_zones = load_annotation_zones(ann_path, bsb_stem)
    zone_systems, geom_filtered = cluster_zones_into_systems(zones)
    filtered_zones.extend(geom_filtered)
    total_zones = sum(len(s) for s in zone_systems)

    # 2. Ensure <surface> has IIIF canvas @corresp and <graphic> has mimetype
    surface = root.find(f".//{MEI}surface")
    surface_id = ""
    if surface is not None:
        surface_id = surface.get(XML_ID, f"surface_{bsb_stem}")
        surface.set(XML_ID, surface_id)
        surface.set("n", "1")
        surface.set("corresp", f"{CANVAS_PREFIX}{page_num}")
        graphic = surface.find(f"{MEI}graphic")
        if graphic is not None and not graphic.get("mimetype"):
            graphic.set("mimetype", "image/jpeg")

    sec = root.find(f".//{MEI}section")
    if sec is None:
        raise ValueError(f"Missing <section> in {raw_mei_path}")

    raw_sbs = len(sec.findall(f"{MEI}sb"))
    raw_pbs = len(sec.findall(f"{MEI}pb"))

    # Map zone_id -> measure element via @facs
    measures = sec.findall(f"{MEI}measure")
    facs_to_measure: dict[str, ET.Element] = {}
    for m in measures:
        fid = (m.get("facs") or "").removeprefix("#")
        if fid:
            facs_to_measure[fid] = m

    zone_mismatch = len(measures) != total_zones or any(
        z["zone_id"] not in facs_to_measure for s in zone_systems for z in s
    )

    # Attach measure_id & measure_n onto zone_systems entries
    for sys_group in zone_systems:
        for z in sys_group:
            m = facs_to_measure.get(z["zone_id"])
            z["measure_id"] = m.get(XML_ID, "") if m is not None else ""
            z["measure_n"] = m.get("n", "") if m is not None else ""

    # Even on partial-mismatch pages that still carry *_facs_zones.mei (e.g. 1 dropped bar
    # out of 38 zones on 00031), we can rebuild exact system breaks whenever every system
    # has at least one @facs-linked measure in strictly increasing document order.
    measure_doc_pos = {m.get(XML_ID, ""): idx for idx, m in enumerate(measures) if m.get(XML_ID)}
    system_first_mids = [
        next((z["measure_id"] for z in s if z.get("measure_id") in measure_doc_pos), None)
        for s in zone_systems
    ]
    facs_systems_aligned = (
        bool(zone_systems)
        and all(mid is not None for mid in system_first_mids)
        and all(
            measure_doc_pos[system_first_mids[i]] < measure_doc_pos[system_first_mids[i + 1]]
            for i in range(len(system_first_mids) - 1)
        )
    )
    unmatched_zone_count = sum(1 for s in zone_systems for z in s if not z.get("measure_id"))

    # 3. Strip ALL raw <sb> and <pb> from <section> and rebuild exact <pb> + zone-system <sb/>
    for ch in list(sec):
        tag = ch.tag.rsplit("}", 1)[-1]
        if tag in ("sb", "pb"):
            sec.remove(ch)

    pb_attrs = {XML_ID: f"pb_{bsb_stem}", "n": "1"}
    if surface_id:
        pb_attrs["facs"] = f"#{surface_id}"
    sec.insert(0, ET.Element(f"{MEI}pb", pb_attrs))

    rebuilt_sbs = 0
    if facs_systems_aligned:
        system_start_mids = [mid for mid in system_first_mids[1:] if mid]
        for idx, start_mid in enumerate(system_start_mids, start=2):
            children = list(sec)
            target_pos = next(
                (i for i, el in enumerate(children) if el.tag == f"{MEI}measure" and el.get(XML_ID) == start_mid),
                None,
            )
            if target_pos is None:
                continue
            # If a mid-section <scoreDef> immediately precedes the first measure of a new system
            # (e.g., 2. Versus on 00026 or 3. Versus on 00027), place <sb/> BEFORE that <scoreDef>
            # so the new meter signature opens the new system instead of printing a cautionary sig
            # at the end of the previous system.
            if target_pos > 0 and children[target_pos - 1].tag == f"{MEI}scoreDef":
                target_pos -= 1
            sb_el = ET.Element(f"{MEI}sb", {XML_ID: f"sb_{bsb_stem}_s{idx:02d}"})
            sec.insert(target_pos, sb_el)
            rebuilt_sbs += 1

    # 4. Normalize Staff 2 layers 5–8 -> 1–4 (generalized: any staff whose numeric layers are all >= 5)
    normalized_layers = 0
    for st in root.findall(f".//{MEI}staff"):
        layers = st.findall(f"{MEI}layer")
        nums = [int(ly.get("n")) for ly in layers if (ly.get("n") or "").isdigit()]
        if nums and min(nums) >= 5:
            for ly in layers:
                n_s = ly.get("n") or ""
                if n_s.isdigit() and int(n_s) >= 5:
                    ly.set("n", str(int(n_s) - 4))
                    normalized_layers += 1

    # 4b. Strip generic OMR "Piano" / "Pno." staffGrp labels (Scheidt is organ/keyboard with no printed label)
    stripped_generic_labels = 0
    for sg in root.findall(f".//{MEI}staffGrp"):
        for tag_name in ("label", "labelAbbr"):
            for lbl in list(sg.findall(f"{MEI}{tag_name}")):
                txt = "".join(lbl.itertext()).strip().lower()
                if txt in ("piano", "pno.", "pno"):
                    sg.remove(lbl)
                    stripped_generic_labels += 1

    # 5. Normalize opening & mid-section meterSigs + propagate incoming meter on continuation pages
    top_sd = root.find(f".//{MEI}score/{MEI}scoreDef")
    opening_meter: dict[str, Any] = {"count": "4", "unit": "4", "sym": None}
    inherited_meter = False
    if top_sd is not None:
        top_ms_list = top_sd.findall(f".//{MEI}meterSig")
        if top_ms_list:
            # Check if OMR detected an explicit printed symbol (cut / common).
            has_printed_sym = any(ms.get("sym") in ("cut", "common") for ms in top_ms_list)
            if not has_printed_sym and incoming_meter is not None:
                inherited_meter = True
                for ms in top_ms_list:
                    _set_meter_sig(ms, incoming_meter["count"], incoming_meter["unit"], incoming_meter.get("sym"))
                opening_meter = dict(incoming_meter)
            else:
                for ms in top_ms_list:
                    opening_meter = _normalize_meter_attrs(ms)

    active_meter = dict(opening_meter)
    for ch in sec:
        if ch.tag == f"{MEI}scoreDef":
            for ms in ch.findall(f".//{MEI}meterSig"):
                active_meter = _normalize_meter_attrs(ms)

    # Determine whether the page ends on a movement-closing final barline (dbl/end)
    last_right = measures[-1].get("right") if measures else None
    outgoing_meter = None if last_right in ("end", "dbl") else dict(active_meter)

    # 6. Drop raw OMR metcon="false" (artifact of mis-encoded 2/2 vs 4/2 meter) and strip edge whitespace
    stripped_metcon = 0
    for m in measures:
        if m.attrib.pop("metcon", None) is not None:
            stripped_metcon += 1

    trimmed_ws = _strip_edge_whitespace_on_tree(root)

    # Serialize with MEI 5.1+CMN xml-model PIs and strip @ppq/@dur.ppq
    xml_out = serialize_mei_with_pis(root, original_text=None)
    from camat.check_mei_consistency import strip_ppq_text
    xml_out, stripped_ppq = strip_ppq_text(xml_out)

    out_mei_path.parent.mkdir(parents=True, exist_ok=True)
    out_mei_path.write_text(xml_out, encoding="utf-8")

    accid_report = None
    if regen_accid_ges:
        import regenerate_accid_ges
        accid_report = regenerate_accid_ges.write_work({"key": bsb_stem, "file": str(out_mei_path.resolve())})

    return {
        "bsb_stem": bsb_stem,
        "bsb_image_number": page_num,
        "printed_page": page_num - PAGE_OFFSET,
        "raw_mei": str(raw_mei_path.resolve()),
        "annotations_xml": str(ann_path.resolve()),
        "stage0_mei": str(out_mei_path.resolve()),
        "measure_count": len(measures),
        "zone_count": total_zones,
        "zone_mismatch": zone_mismatch,
        "facs_systems_aligned": facs_systems_aligned,
        "unmatched_zone_count": unmatched_zone_count,
        "filtered_zones": filtered_zones,
        "raw_sb_count": raw_sbs,
        "raw_pb_count": raw_pbs,
        "rebuilt_sb_count": rebuilt_sbs,
        "zone_system_count": len(zone_systems),
        "bars_per_system": [len(s) for s in zone_systems],
        "zone_systems": zone_systems,
        "normalized_layers": normalized_layers,
        "opening_meter": opening_meter,
        "inherited_opening_meter": inherited_meter,
        "ending_meter": active_meter,
        "outgoing_meter_for_next_page": outgoing_meter,
        "stripped_metcon": stripped_metcon,
        "stripped_ppq_attrs": stripped_ppq,
        "trimmed_edge_whitespace": trimmed_ws,
        "accid_ges": {
            "kept": accid_report["kept"],
            "added": accid_report["added"],
            "removed": accid_report["removed"],
            "unresolved": len(accid_report["unresolved"]),
        } if accid_report else None,
    }


def run_stage0_on_pages(
    pages: list[int],
    *,
    corpus_dir: Path = DEFAULT_CORPUS_DIR,
    out_dir: Path,
    initial_meter: dict[str, Any] | None = None,
    render_crops: bool = True,
    run_gate: bool = True,
) -> dict[str, Any]:
    """Run Stage 0 deterministic pre-pass across a sequence of BSB image numbers."""
    ensure_c_locale()
    corpus_dir = Path(corpus_dir).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    kb_entries = load_kritische_bemerkungen()

    page_results: list[dict[str, Any]] = []
    carry_meter = dict(initial_meter) if initial_meter else None
    prev_page_num: int | None = None

    for page_num in pages:
        stem = f"bsb00023110_{page_num:05d}"
        facs_mei = corpus_dir / f"{stem}_facs_zones.mei"
        raw_mei = facs_mei if facs_mei.is_file() else (corpus_dir / f"{stem}.mei")
        ann_path = corpus_dir / f"{stem}_measure_annotations.xml"
        img_path = corpus_dir / "img" / f"{stem}.jpg"

        if not raw_mei.is_file():
            raise FileNotFoundError(f"Missing raw MEI: {raw_mei}")
        if not ann_path.is_file():
            raise FileNotFoundError(f"Missing measure annotations XML: {ann_path}")

        # Only propagate meter across consecutive pages.
        effective_incoming = carry_meter if (prev_page_num is None or page_num == prev_page_num + 1) else None
        out_mei = out_dir / "mei" / f"{stem}_stage0.mei"

        info = preprocess_page_mei(
            raw_mei,
            ann_path,
            bsb_stem=stem,
            page_num=page_num,
            out_mei_path=out_mei,
            incoming_meter=effective_incoming,
        )
        carry_meter = info["outgoing_meter_for_next_page"]
        prev_page_num = page_num

        facs_crops = None
        raw_crops = None
        stage0_crops = None
        if render_crops:
            if img_path.is_file():
                facs_crops = crop_facsimile_systems_and_measures(
                    img_path,
                    info["zone_systems"],
                    out_dir / "crops" / "facs" / stem,
                    prefix=f"{stem}_facs",
                )
            sys_mids = [[z["measure_id"] for z in s if z.get("measure_id")] for s in info["zone_systems"]]
            if info["facs_systems_aligned"]:
                raw_crops = render_raw_omr_system_strips(
                    raw_mei,
                    sys_mids,
                    out_dir / "crops" / "raw" / stem,
                    prefix=f"{stem}_raw",
                    render_measures=True,
                )
            stage0_crops = render_mei_page_and_crops(
                out_mei,
                out_dir / "crops" / "stage0" / stem,
                prefix=f"{stem}_stage0",
                render_measures=True,
            )

        gate_report = None
        if run_gate:
            gate_report = run_deterministic_gate(
                out_mei,
                page_mode=True,
                expected_pages=1 if info["facs_systems_aligned"] else None,
                expected_systems=info["zone_system_count"] if info["facs_systems_aligned"] else None,
                render_dir=None,  # Already rendered stage0_crops above.
            )
            gate_path = out_dir / "gates" / f"{stem}_stage0_gate.json"
            gate_path.parent.mkdir(parents=True, exist_ok=True)
            gate_path.write_text(json.dumps(gate_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        bundles = build_page_system_bundles(
            out_mei,
            printed_page=info["printed_page"],
            bsb_stem=stem,
            zone_systems=info["zone_systems"],
            facs_crops=facs_crops,
            verovio_crops=stage0_crops,
            gate_report=gate_report,
            kb_entries=kb_entries,
        )
        bundle_path = out_dir / "bundles" / f"{stem}_bundles.json"
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text(json.dumps(bundles, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        info["facs_crops"] = facs_crops
        info["raw_crops"] = raw_crops
        info["stage0_crops"] = stage0_crops
        info["bundles_json"] = str(bundle_path)
        info["gate_summary"] = {
            "passed": gate_report["passed"],
            "blocking_error_count": gate_report["blocking_error_count"],
            "warning_count": gate_report["warning_count"],
            "stages": gate_report["stages"],
        } if gate_report else None
        page_results.append(info)

    manifest = {
        "format_version": 1,
        "corpus_dir": str(corpus_dir),
        "out_dir": str(out_dir),
        "page_count": len(page_results),
        "total_measures": sum(p["measure_count"] for p in page_results),
        "total_zone_systems": sum(p["zone_system_count"] for p in page_results),
        "mismatch_pages": [p["bsb_stem"] for p in page_results if p["zone_mismatch"]],
        "pages": page_results,
    }
    manifest_path = out_dir / "stage0_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pages", required=True, help="BSB image numbers/ranges, e.g. '25-30' or '25'")
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    parser.add_argument("--out", type=Path, default=ROOT / "validation/runs/pilot_a/stage0")
    parser.add_argument("--initial-meter", default=None, help="Optional initial meter override, e.g. '4/2:cut'")
    parser.add_argument("--skip-renders", action="store_true", help="Skip BSB/Verovio PNG cropping")
    parser.add_argument("--skip-gate", action="store_true", help="Skip Stage 0 deterministic gate baseline")
    args = parser.parse_args(argv)

    pages = parse_page_spec(args.pages)
    manifest = run_stage0_on_pages(
        pages,
        corpus_dir=args.corpus_dir,
        out_dir=args.out,
        initial_meter=parse_meter_spec(args.initial_meter),
        render_crops=not args.skip_renders,
        run_gate=not args.skip_gate,
    )
    print(
        f"Stage 0 complete: {manifest['page_count']} pages, "
        f"{manifest['total_measures']} measures, "
        f"{manifest['total_zone_systems']} zone-systems, "
        f"{len(manifest['mismatch_pages'])} mismatches -> {args.out / 'stage0_manifest.json'}"
    )
    for p in manifest["pages"]:
        v_info = p["stage0_crops"]
        v_str = f"verovio={v_info['page_count']}p/{v_info['system_count']}sys" if v_info else "no-render"
        g = p["gate_summary"]
        g_str = f"gate={'PASS' if g['passed'] else 'FAIL'}({g['blocking_error_count']}E/{g['warning_count']}W)" if g else "no-gate"
        print(
            f"  {p['bsb_stem']} (p.{p['printed_page']}): {p['measure_count']}m / "
            f"{p['zone_system_count']}sys (raw_sb={p['raw_sb_count']}->{p['rebuilt_sb_count']}) "
            f"meter={p['opening_meter']['count']}/{p['opening_meter']['unit']}:{p['opening_meter'].get('sym')} "
            f"norm_layers={p['normalized_layers']} {v_str} {g_str}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
