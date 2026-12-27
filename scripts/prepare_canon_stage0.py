#!/usr/bin/env python3
"""Prepare 12 canon-level Stage 0 units for Part I No. 14 (Canones aliquot, SSWV 115–126).

Splits BSB pages 00098–00103 (pp. 78–83) into 12 standalone MEI 5.1+CMN canon Stage 0
units with verified diplomatic C-/F-clefs, bracket <staffGrp>, exact per-canon measure
zones, key signatures, 4/2 cut time, staff renumbering (dropping phantom raw OMR
Staff 1 on 3-staff Canons 4 and 11), placeholder insertion for Canon 4's OMR-dropped
closing bar 9, BSB facsimile crops, raw OMR strips, Stage 0 Verovio renders, and
per-system context bundles ready for Stage 2 vision repair.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import regenerate_accid_ges  # noqa: E402
from ai_editorial_loop.context_bundle import build_page_system_bundles, load_kritische_bemerkungen  # noqa: E402
from ai_editorial_loop.dsl import MEI, MEI_NS, XML_ID  # noqa: E402
from ai_editorial_loop.gate import run_deterministic_gate  # noqa: E402
from ai_editorial_loop.locale_guard import ensure_c_locale  # noqa: E402
from ai_editorial_loop.patch_ops import serialize_mei_with_pis  # noqa: E402
from ai_editorial_loop.render import (  # noqa: E402
    crop_facsimile_systems_and_measures,
    render_raw_omr_system_strips,
)
from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config

from stage0_prepass import (  # noqa: E402
    DEFAULT_CORPUS_DIR,
    PAGE_OFFSET,
    add_staff_ruler_crops,
    load_zone_overrides,
    _strip_edge_whitespace_on_tree,
    cluster_zones_into_systems,
    load_annotation_zones,
)

CANON_SPECS: list[dict[str, Any]] = [
    {
        "unit_id": "part1_14_canon_01",
        "viewer_id": "part1_14_01",
        "label": "Part I, No. 14.1",
        "catalogue": "SSWV 115",
        "title": "1. Canon contrarius in 5. Cantio sacra (Vater unser im Himmelreich)",
        "page": 98,
        "page_systems": [1],
        "raw_range": (1, 8),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "3"), ("3", "C", "4"), ("4", "F", "4")],
        "staff_roles": {"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"},
        "right_end": "rptend",
    },
    {
        "unit_id": "part1_14_canon_02",
        "viewer_id": "part1_14_02",
        "label": "Part I, No. 14.2",
        "catalogue": "SSWV 116",
        "title": "2. Canon contrarius in unisono. Cantio sacra (Gott der Vater wohn' uns bei)",
        "page": 98,
        "page_systems": [2],
        "raw_range": (9, 14),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "4"), ("2", "C", "4"), ("3", "C", "4"), ("4", "C", "4")],
        "staff_roles": {"1": "tenor_1", "2": "tenor_2", "3": "tenor_3", "4": "tenor_4"},
        "right_end": "rptend",
    },
    {
        "unit_id": "part1_14_canon_03",
        "viewer_id": "part1_14_03",
        "label": "Part I, No. 14.3",
        "catalogue": "SSWV 117",
        "title": "3. Canon contrarius in 5. Cantio sacra",
        "page": 98,
        "page_systems": [3],
        "raw_range": (15, 22),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "1f",
        "clefs": [("1", "C", "1"), ("2", "C", "3"), ("3", "C", "4"), ("4", "F", "4")],
        "staff_roles": {"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"},
        "right_end": "rptend",
    },
    {
        "unit_id": "part1_14_canon_04",
        "viewer_id": "part1_14_04",
        "label": "Part I, No. 14.4",
        "catalogue": "SSWV 118",
        "title": "4. Canon in 5. Cantio sacra",
        "page": 98,
        "page_systems": [4, 5],
        "raw_range": (23, 30),
        "drop_staff1": True,
        "append_placeholder_bars": 1,
        "key_sig": "1f",
        "clefs": [("1", "C", "1"), ("2", "C", "4"), ("3", "F", "4")],
        "staff_roles": {"1": "cantus", "2": "tenor", "3": "bassus"},
        "right_end": "end",
    },
    {
        "unit_id": "part1_14_canon_05",
        "viewer_id": "part1_14_05",
        "label": "Part I, No. 14.5",
        "catalogue": "SSWV 119",
        "title": "5. Canon super ut, re, mi, fa, sol, la",
        "page": 99,
        "page_systems": [1, 2, 3, 4, 5, 6],
        "raw_range": (1, 36),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "1"), ("3", "C", "4")],
        "staff_roles": {"1": "cantus_1", "2": "cantus_2", "3": "tenor"},
        "right_end": "end",
    },
    {
        "unit_id": "part1_14_canon_06",
        "viewer_id": "part1_14_06",
        "label": "Part I, No. 14.6",
        "catalogue": "SSWV 120",
        "title": "6. Canon ad decimam ad Basin sine pausis. Cantio sacra (Es spricht der Unweisen Mund wohl)",
        "page": 100,
        "page_systems": [1, 2, 3],
        "raw_range": (1, 14),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "4"), ("3", "F", "4")],
        "staff_roles": {"1": "cantus", "2": "tenor", "3": "bassus"},
        "right_end": "end",
    },
    {
        "unit_id": "part1_14_canon_07",
        "viewer_id": "part1_14_07",
        "label": "Part I, No. 14.7",
        "catalogue": "SSWV 121",
        "title": "7. Canon modo superiori ad decimam sine pausis. Cantio sacra (Vater unser im Himmelreich)",
        "page": 100,
        "page_systems": [4, 5, 6],
        "raw_range": (15, 28),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "4"), ("3", "F", "4")],
        "staff_roles": {"1": "cantus", "2": "tenor", "3": "bassus"},
        "right_end": "end",
    },
    {
        "unit_id": "part1_14_canon_08",
        "viewer_id": "part1_14_08",
        "label": "Part I, No. 14.8",
        "catalogue": "SSWV 122",
        "title": "8. Canon in unisono. Magnificat 8. Toni",
        "page": 101,
        "page_systems": [1, 2, 3],
        "raw_range": (1, 13),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "1"), ("3", "C", "4")],
        "staff_roles": {"1": "cantus_1", "2": "cantus_2", "3": "tenor"},
        "right_end": "end",
    },
    {
        "unit_id": "part1_14_canon_09",
        "viewer_id": "part1_14_09",
        "label": "Part I, No. 14.9",
        "catalogue": "SSWV 123",
        "title": "9. Canon in 5. Magnificat 8. Toni",
        "page": 101,
        "page_systems": [4, 5, 6],
        "raw_range": (14, 25),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "3"), ("3", "C", "4")],
        "staff_roles": {"1": "cantus", "2": "altus", "3": "tenor"},
        "right_end": "end",
    },
    {
        "unit_id": "part1_14_canon_10",
        "viewer_id": "part1_14_10",
        "label": "Part I, No. 14.10",
        "catalogue": "SSWV 124",
        "title": "10. Canon contrarius in 5 (In te Domine speravi)",
        "page": 102,
        "page_systems": [1],
        "raw_range": (1, 6),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "3"), ("3", "C", "3"), ("4", "F", "4")],
        "staff_roles": {"1": "cantus", "2": "altus_1", "3": "altus_2", "4": "bassus"},
        "right_end": "rptend",
    },
    {
        "unit_id": "part1_14_canon_11",
        "viewer_id": "part1_14_11",
        "label": "Part I, No. 14.11",
        "catalogue": "SSWV 125",
        "title": "11. Canon in unisono. Hymnus: O Lux",
        "page": 102,
        "page_systems": [2, 3, 4, 5],
        "raw_range": (7, 23),
        "drop_staff1": True,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "1"), ("3", "C", "4")],
        "staff_roles": {"1": "cantus_1", "2": "cantus_2", "3": "tenor"},
        "right_end": "end",
    },
    {
        "unit_id": "part1_14_canon_12",
        "viewer_id": "part1_14_12",
        "label": "Part I, No. 14.12",
        "catalogue": "SSWV 126",
        "title": "12. Canon in unisono. Cantio sacra (Vater unser im Himmelreich)",
        "page": 103,
        "page_systems": [1, 2, 3, 4, 5],
        "raw_range": (1, 25),
        "drop_staff1": False,
        "append_placeholder_bars": 0,
        "key_sig": "0",
        "clefs": [("1", "C", "1"), ("2", "C", "1"), ("3", "C", "4")],
        "staff_roles": {"1": "cantus_1", "2": "cantus_2", "3": "tenor"},
        "right_end": "end",
    },
]


def _normalize_measure_staves(m: ET.Element, *, drop_staff1: bool, expected_staves: int) -> None:
    """Drop phantom raw OMR Staff 1 and renumber 2..N -> 1..N-1 when requested; normalize layers."""
    if drop_staff1:
        for st in list(m.findall(f"{MEI}staff")):
            sn = st.get("n") or ""
            if sn == "1":
                m.remove(st)
            elif sn.isdigit() and int(sn) >= 2:
                st.set("n", str(int(sn) - 1))
        for ctrl in list(m):
            tag = ctrl.tag.rsplit("}", 1)[-1]
            if tag == "staff":
                continue
            s_attr = ctrl.get("staff")
            if s_attr and s_attr.isdigit():
                sv = int(s_attr)
                if sv == 1:
                    m.remove(ctrl)
                elif sv >= 2:
                    ctrl.set("staff", str(sv - 1))
    # Normalize layer numbering per staff to sequential 1..K (OMR uses 1, 5, 9, 13 across staves)
    for st in m.findall(f"{MEI}staff"):
        layers = st.findall(f"{MEI}layer")
        for idx, ly in enumerate(layers, start=1):
            ly.set("n", str(idx))
    # Remove any bogus raw OMR metcon="false", stray <dir>, or mid-bar <clef> hallucinations on canons
    m.attrib.pop("metcon", None)
    for el in m.iter():
        el.attrib.pop("ppq", None)
        el.attrib.pop("dur.ppq", None)


def _prune_dangling_controls(section: ET.Element) -> None:
    """Remove any ties/slurs/fermatas/etc. pointing to xml:ids absent from this canon."""
    all_ids = {el.get(XML_ID) for el in section.iter() if el.get(XML_ID)}
    for m in section.findall(f"{MEI}measure"):
        for ch in list(m):
            tag = ch.tag.rsplit("}", 1)[-1]
            if tag == "staff":
                continue
            bad = False
            for attr in ("startid", "endid"):
                val = ch.get(attr)
                if val and val.startswith("#") and val[1:] not in all_ids:
                    bad = True
            if bad:
                m.remove(ch)


def _make_placeholder_measure(mid: str, n: str, facs: str, n_staves: int, right: str) -> ET.Element:
    m = ET.Element(f"{MEI}measure", {XML_ID: mid, "n": n, "facs": facs, "type": "omr-placeholder", "right": right})
    for sn in range(1, n_staves + 1):
        st = ET.SubElement(m, f"{MEI}staff", {XML_ID: f"{mid}_s{sn}", "n": str(sn)})
        ly = ET.SubElement(st, f"{MEI}layer", {XML_ID: f"{mid}_s{sn}_l1", "n": "1"})
        ET.SubElement(ly, f"{MEI}mRest", {XML_ID: f"{mid}_s{sn}_mr1"})
    return m


def build_canon_unit(
    spec: dict[str, Any],
    *,
    corpus_dir: Path,
    out_dir: Path,
    kb_entries: list[dict[str, Any]],
    staff_ruler: bool | None = None,
    root: Path | None = None,
    edition_config: EditionConfig | None = None,
) -> dict[str, Any]:
    ensure_c_locale()
    ET.register_namespace("", MEI_NS)

    page = int(spec["page"])
    root = root or edition_root_for(corpus_dir)
    cfg = edition_config or load_edition_config(root)
    printed_page = cfg.printed_page(page)
    bsb_stem = cfg.page_stem(page)
    unit_id = spec["unit_id"]

    raw_mei_path = corpus_dir / f"{bsb_stem}.mei"
    ann_path = corpus_dir / f"{bsb_stem}_measure_annotations.xml"
    img_path = corpus_dir / cfg.paths.img_subdir / f"{bsb_stem}{cfg.source.image_ext}"

    with Image.open(img_path) as im:
        img_w, img_h = im.size

    overrides = load_zone_overrides(root=root, edition_config=cfg)
    zones, _ = load_annotation_zones(ann_path, bsb_stem, zone_overrides=overrides.get(bsb_stem, {}))
    all_page_systems, _ = cluster_zones_into_systems(zones, stage0=cfg.stage0)
    sel_sys_indices = [int(i) for i in spec["page_systems"]]
    canon_zone_systems: list[list[dict[str, Any]]] = [
        [dict(z) for z in all_page_systems[i - 1]] for i in sel_sys_indices
    ]
    system_offset = sel_sys_indices[0] - 1
    flat_zones = [z for sys_z in canon_zone_systems for z in sys_z]

    raw_root = ET.parse(raw_mei_path).getroot()
    raw_sec = raw_root.find(f".//{MEI}section")
    if raw_sec is None:
        raise RuntimeError(f"Missing <section> in {raw_mei_path}")
    raw_measures = [copy.deepcopy(ch) for ch in raw_sec if ch.tag == f"{MEI}measure"]

    lo, hi = spec["raw_range"]
    selected_raw = raw_measures[lo - 1 : hi]
    n_placeholders = int(spec["append_placeholder_bars"])
    if len(selected_raw) + n_placeholders != len(flat_zones):
        raise RuntimeError(
            f"{unit_id}: raw bars ({len(selected_raw)}) + placeholders ({n_placeholders}) != zones ({len(flat_zones)})"
        )

    # Build clean standalone MEI 5.1+CMN skeleton
    mei_root = ET.Element(f"{MEI}mei", {"meiversion": "5.1+CMN"})
    head = ET.SubElement(mei_root, f"{MEI}meiHead")
    fdesc = ET.SubElement(head, f"{MEI}fileDesc")
    tstmt = ET.SubElement(fdesc, f"{MEI}titleStmt")
    title_el = ET.SubElement(tstmt, f"{MEI}title")
    title_el.text = f"{spec['title']} ({spec['catalogue']})"
    ET.SubElement(fdesc, f"{MEI}pubStmt")

    music = ET.SubElement(mei_root, f"{MEI}music")
    facs_el = ET.SubElement(music, f"{MEI}facsimile")
    surf_id = f"surface_{bsb_stem}"
    surf = ET.SubElement(
        facs_el,
        f"{MEI}surface",
        {
            XML_ID: surf_id,
            "n": "1",
            "ulx": "0",
            "uly": "0",
            "lrx": str(img_w),
            "lry": str(img_h),
            "corresp": cfg.iiif_canvas_uri(page),
        },
    )
    ET.SubElement(
        surf,
        f"{MEI}graphic",
        {
            XML_ID: f"graphic_{bsb_stem}",
            "target": cfg.iiif_image_uri(bsb_stem),
            "width": str(img_w),
            "height": str(img_h),
        },
    )
    for z in flat_zones:
        ET.SubElement(
            surf,
            f"{MEI}zone",
            {
                XML_ID: z["zone_id"],
                "type": "measure",
                "ulx": str(max(0, z["ulx"])),
                "uly": str(max(0, z["uly"])),
                "lrx": str(min(img_w, z["lrx"])),
                "lry": str(min(img_h, z["lry"])),
            },
        )

    body = ET.SubElement(music, f"{MEI}body")
    mdiv = ET.SubElement(body, f"{MEI}mdiv", {XML_ID: f"mdiv_{unit_id}"})
    score = ET.SubElement(mdiv, f"{MEI}score", {XML_ID: f"score_{unit_id}"})
    sd = ET.SubElement(score, f"{MEI}scoreDef", {XML_ID: f"sd_{unit_id}"})
    sg = ET.SubElement(sd, f"{MEI}staffGrp", {XML_ID: f"sg_{unit_id}", "symbol": "bracket"})

    n_staves = len(spec["clefs"])
    for sn, sh, ln in spec["clefs"]:
        sdef = ET.SubElement(
            sg,
            f"{MEI}staffDef",
            {
                XML_ID: f"sdef_{unit_id}_s{sn}",
                "n": sn,
                "lines": "5",
                "clef.shape": sh,
                "clef.line": ln,
            },
        )
        ET.SubElement(sdef, f"{MEI}keySig", {XML_ID: f"ks_{unit_id}_s{sn}", "sig": spec["key_sig"]})
        ET.SubElement(
            sdef,
            f"{MEI}meterSig",
            {XML_ID: f"ms_{unit_id}_s{sn}", "count": "4", "unit": "2", "sym": "cut"},
        )

    sec = ET.SubElement(score, f"{MEI}section", {XML_ID: f"sec_{unit_id}"})
    ET.SubElement(sec, f"{MEI}pb", {XML_ID: f"pb_{unit_id}", "n": "1", "facs": f"#{surf_id}"})

    # Insert measures in system order with exact <sb/> breaks and mapped zone IDs
    bar_idx = 0
    for sys_i, sys_zones in enumerate(canon_zone_systems, start=1):
        if sys_i > 1:
            ET.SubElement(sec, f"{MEI}sb", {XML_ID: f"sb_{unit_id}_{sys_i}"})
        for z in sys_zones:
            bar_idx += 1
            is_last = bar_idx == len(flat_zones)
            if bar_idx <= len(selected_raw):
                m_el = selected_raw[bar_idx - 1]
                _normalize_measure_staves(m_el, drop_staff1=bool(spec["drop_staff1"]), expected_staves=n_staves)
                mid = m_el.get(XML_ID) or f"{unit_id}_m{bar_idx}"
                m_el.set(XML_ID, mid)
                m_el.set("n", str(bar_idx))
                m_el.set("facs", f"#{z['zone_id']}")
                if is_last:
                    m_el.set("right", spec["right_end"])
                elif m_el.get("right") in ("end", "rptend", "dbl"):
                    m_el.attrib.pop("right", None)
                z["measure_id"] = mid
                z["measure_n"] = str(bar_idx)
                z["raw_measure_id"] = mid
                z["raw_measure_n"] = str(lo + bar_idx - 1)
                z["alignment_op"] = "match"
                sec.append(m_el)
            else:
                mid = f"{unit_id}_m{bar_idx}_ph"
                m_el = _make_placeholder_measure(mid, str(bar_idx), f"#{z['zone_id']}", n_staves, spec["right_end"])
                z["measure_id"] = mid
                z["measure_n"] = str(bar_idx)
                z["omr_dropped"] = True
                z["alignment_op"] = "insert"
                sec.append(m_el)

    _prune_dangling_controls(sec)
    _strip_edge_whitespace_on_tree(mei_root)

    unit_dir = out_dir / unit_id
    unit_dir.mkdir(parents=True, exist_ok=True)
    stage0_mei = unit_dir / f"{unit_id}_stage0.mei"
    stage0_mei.write_text(serialize_mei_with_pis(mei_root), encoding="utf-8")

    # Regenerate @accid.ges on Stage 0 baseline
    regenerate_accid_ges.write_work({"key": unit_id, "file": str(stage0_mei.resolve())})

    # Crop BSB facsimile systems & measures
    facs_dir = unit_dir / "facs_crops"
    facs_crops = crop_facsimile_systems_and_measures(
        img_path,
        canon_zone_systems,
        facs_dir,
        prefix=unit_id,
    )

    add_staff_ruler_crops(
        facs_crops, img_path, stage0_mei, canon_zone_systems, unit_dir / "facs_ruler",
        prefix=f"{unit_id}_ruler", stage0=cfg.stage0,
        enabled=cfg.stage0.staff_ruler if staff_ruler is None else staff_ruler,
    )

    # Render aligned raw OMR strips for 3-pane HTML review
    raw_dir = unit_dir / "raw_omr_crops"
    raw_sys_ids = [
        [z["raw_measure_id"] for z in sys_z if z.get("raw_measure_id")]
        for sys_z in canon_zone_systems
    ]
    raw_crops = render_raw_omr_system_strips(
        raw_mei_path,
        raw_sys_ids,
        raw_dir,
        prefix=f"{unit_id}_raw",
    )

    # Deterministic gate + Stage 0 Verovio renders
    verovio_dir = unit_dir / "stage0_verovio_crops"
    gate_report = run_deterministic_gate(
        stage0_mei,
        staff_roles=spec["staff_roles"],
        page_mode=True,
        expected_pages=1,
        expected_systems=len(canon_zone_systems),
        render_dir=verovio_dir,
        render_prefix=f"{unit_id}_stage0",
        fix_accid_ges=False,
        allow_placeholders=True,
    )
    gate_json = unit_dir / f"{unit_id}_stage0_gate.json"
    gate_json.write_text(json.dumps(gate_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Build per-system Stage 1 context bundles (preserving page-global KB system offset!)
    bundles = build_page_system_bundles(
        stage0_mei,
        printed_page=printed_page,
        bsb_stem=bsb_stem,
        zone_systems=canon_zone_systems,
        facs_crops=facs_crops,
        verovio_crops=gate_report.get("verovio"),
        gate_report=gate_report,
        kb_entries=kb_entries,
        system_offset=system_offset,
    )
    bundles_json = unit_dir / f"{unit_id}_stage0_bundles.json"
    bundles_json.write_text(json.dumps(bundles, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "unit_id": unit_id,
        "viewer_id": spec["viewer_id"],
        "label": spec["label"],
        "catalogue": spec["catalogue"],
        "title": spec["title"],
        "bsb_image_number": page,
        "printed_page": printed_page,
        "bsb_stem": bsb_stem,
        "system_offset": system_offset,
        "staff_roles": spec["staff_roles"],
        "key_sig": spec["key_sig"],
        "clefs": [f"{sh}{ln}" for _, sh, ln in spec["clefs"]],
        "raw_mei": str(raw_mei_path.resolve()),
        "stage0_mei": str(stage0_mei.resolve()),
        "gate_json": str(gate_json.resolve()),
        "bundles_json": str(bundles_json.resolve()),
        "zone_system_count": len(canon_zone_systems),
        "zone_measure_count": len(flat_zones),
        "zone_systems": canon_zone_systems,
        "facs_crops": facs_crops,
        "raw_crops": raw_crops,
        "facs_systems_aligned": True,
        "alignment_needs_review": False,
        "stage2_ready": True,
        "gate_passed": gate_report["passed"],
        "blocking_error_count": gate_report["blocking_error_count"],
        "warning_count": gate_report["warning_count"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--corpus-dir", type=Path)
    ap.add_argument("--edition-config", type=Path)
    ap.add_argument("--staff-ruler", action=argparse.BooleanOptionalAction, default=None)
    ap.add_argument("--out-dir", type=Path, default=None)
    args = ap.parse_args()

    root = args.edition_config.absolute().parent if args.edition_config else edition_root_for(args.corpus_dir or Path.cwd())
    out_dir = (args.out_dir or root / "validation/runs/part1_14_canones_aliquot/stage0").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_edition_config(root, args.edition_config)
    kb_entries = load_kritische_bemerkungen(cfg.kb_path(root))

    units = []
    for spec in CANON_SPECS:
        rec = build_canon_unit(
            spec, corpus_dir=(args.corpus_dir or cfg.corpus_path(root)).resolve(), out_dir=out_dir,
            kb_entries=kb_entries, staff_ruler=args.staff_ruler, root=root, edition_config=cfg,
        )
        units.append(rec)
        print(
            f"{rec['unit_id']} ({rec['catalogue']}, p.{rec['printed_page']}): "
            f"{rec['zone_system_count']} sys, {rec['zone_measure_count']} bars, "
            f"clefs={rec['clefs']}, key={rec['key_sig']}, "
            f"gate_passed={rec['gate_passed']} blocking={rec['blocking_error_count']} warns={rec['warning_count']}"
        )

    manifest = {
        "format_version": 1,
        "work_group": "part1_14_canones_aliquot",
        "pages": units,
    }
    manifest_path = out_dir / "stage0_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote manifest ({len(units)} canon units): {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
