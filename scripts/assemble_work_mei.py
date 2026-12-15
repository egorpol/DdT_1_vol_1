#!/usr/bin/env python3
"""Assemble page-level Stage 3 MEI files into a publication-profile work MEI.

Produces a complete MEI 5.1+CMN work file conforming to validation/profile.json
and validation/rules.py:
  - Full <meiHead> instantiated from docs/templates/mei-header-template.xml
  - Exact RELAX NG + Schematron <?xml-model?> declarations
  - Multi-page <facsimile> with work-local surface numbering (1..N) and IIIF links
  - Clean <scoreDef> with per-staff <instrDef> (channels 0/1, GM 19 Pipe Organ)
  - Continuous measure numbering (1..M), deduplicated xml:ids, remapped internal refs
  - Optional Versus headings (<dir>) and Versus-boundary <scoreDef> declarations
  - Editorial <annot> responsibility (#resp.ai_loop) and #src.ddt1892 attribution
  - Whole-work @accid.ges regeneration via scripts/regenerate_accid_ges.py
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import regenerate_accid_ges  # noqa: E402

MEI_NS = "http://www.music-encoding.org/ns/mei"
MEI = f"{{{MEI_NS}}}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"

XML_PROLOG = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" '
    'type="application/xml" schematypens="http://relaxng.org/ns/structure/1.0"?>\n'
    '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" '
    'type="application/xml" schematypens="http://purl.oclc.org/dsdl/schematron"?>\n'
)

REF_ATTRS = ("facs", "startid", "endid", "plist", "tstamp.ges", "sameas", "synch", "next", "prev")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _remap_idrefs(val: str, id_map: dict[str, str]) -> str:
    tokens = val.split()
    out = []
    for tok in tokens:
        if tok.startswith("#"):
            raw = tok[1:]
            out.append("#" + id_map.get(raw, raw))
        else:
            out.append(tok)
    return " ".join(out)


def _uniquify_subtree_ids(
    elements: list[ET.Element],
    *,
    used_ids: set[str],
    prefix: str,
) -> dict[str, str]:
    """Ensure every xml:id across elements is globally unique and remap internal #refs."""
    id_map: dict[str, str] = {}
    for root_el in elements:
        for el in root_el.iter():
            old_id = el.get(XML_ID)
            if not old_id:
                continue
            if old_id in id_map:
                new_id = id_map[old_id]
            elif old_id not in used_ids:
                new_id = old_id
            else:
                cand = f"{prefix}_{old_id}"
                idx = 2
                while cand in used_ids:
                    cand = f"{prefix}_{old_id}_{idx}"
                    idx += 1
                new_id = cand
            id_map[old_id] = new_id
            used_ids.add(new_id)
            el.set(XML_ID, new_id)

    for root_el in elements:
        for el in root_el.iter():
            for attr in REF_ATTRS:
                val = el.get(attr)
                if val and "#" in val:
                    el.set(attr, _remap_idrefs(val, id_map))
    return id_map


def _next_id(prefix: str, used_ids: set[str]) -> str:
    i = 1
    while f"{prefix}{i}" in used_ids:
        i += 1
    cid = f"{prefix}{i}"
    used_ids.add(cid)
    return cid


def _extract_opening_meter(first_root: ET.Element) -> dict[str, str]:
    ms = first_root.find(f".//{MEI}score/{MEI}scoreDef//{MEI}meterSig")
    if ms is None:
        return {"count": "4", "unit": "2", "sym": "cut"}
    attrs = {"count": ms.get("count", "4"), "unit": ms.get("unit", "2")}
    if ms.get("sym"):
        attrs["sym"] = ms.get("sym")
    return attrs


def _extract_opening_key_sig(first_root: ET.Element) -> str:
    top_sd = first_root.find(f".//{MEI}score/{MEI}scoreDef")
    if top_sd is not None:
        ks = top_sd.find(f".//{MEI}keySig")
        if ks is not None and ks.get("sig") is not None:
            return ks.get("sig", "0")
        if top_sd.get("keysig"):
            return top_sd.get("keysig", "0")
    return "0"


def _extract_opening_clefs(first_root: ET.Element) -> dict[str, tuple[str, str]]:
    clefs: dict[str, tuple[str, str]] = {}
    top_sd = first_root.find(f".//{MEI}score/{MEI}scoreDef")
    if top_sd is not None:
        for sdef in top_sd.findall(f".//{MEI}staffDef"):
            sn = sdef.get("n")
            if not sn:
                continue
            sh = sdef.get("clef.shape")
            ln = sdef.get("clef.line")
            if not sh:
                cl = sdef.find(f"{MEI}clef")
                if cl is not None:
                    sh = cl.get("shape")
                    ln = cl.get("line")
            if sh and ln:
                clefs[sn] = (sh, ln)
    return clefs or {"1": ("G", "2"), "2": ("F", "4")}


def _extract_opening_staffgrp_symbol(first_root: ET.Element) -> str:
    sg = first_root.find(f".//{MEI}score/{MEI}scoreDef/{MEI}staffGrp")
    if sg is not None and sg.get("symbol") in ("brace", "bracket", "bracketsq", "line", "none"):
        return str(sg.get("symbol"))
    return "brace"


def assemble_work(
    *,
    work_key: str,
    title: str,
    catalogue: str,
    pages: list[int],
    stage3_dir: Path,
    out_path: Path,
    input_meis: list[Path] | None = None,
    staffgrp_symbol: str | None = None,
    versus_headings: dict[tuple[int, str], str] | None = None,
    versus_meter_breaks: dict[tuple[int, str], dict[str, str]] | None = None,
    revision_note: str | None = None,
) -> dict[str, Any]:
    ET.register_namespace("", MEI_NS)
    profile = json.loads((ROOT / "validation" / "profile.json").read_text(encoding="utf-8"))
    event_tags = set(profile["event_elements"])

    from_page = str(pages[0] - 20)
    to_page = str(pages[-1] - 20)
    today = dt.date.today().isoformat()

    tpl_text = (ROOT / "docs" / "templates" / "mei-header-template.xml").read_text(encoding="utf-8")
    tpl_text = (
        tpl_text.replace("WORK_KEY", work_key)
        .replace("WORK_TITLE", title)
        .replace("SSWV_ID", catalogue)
        .replace("FROM_PAGE", from_page)
        .replace("TO_PAGE", to_page)
    )
    out_root = ET.fromstring(tpl_text.encode("utf-8"))
    if from_page == to_page:
        for bscope in out_root.findall(f".//{MEI}biblScope[@unit='page']"):
            bscope.text = f"p. {from_page}"

    # Update pubStmt date and revisionDesc
    pub_date = out_root.find(f".//{MEI}pubStmt/{MEI}date")
    if pub_date is not None:
        pub_date.set("isodate", today)
        pub_date.text = today
    rev_desc = out_root.find(f".//{MEI}revisionDesc")
    if rev_desc is not None:
        change = ET.SubElement(rev_desc, f"{MEI}change", {"isodate": today, "resp": "#resp.ai_loop"})
        cdesc = ET.SubElement(change, f"{MEI}changeDesc")
        p_el = ET.SubElement(cdesc, f"{MEI}p")
        page_span = f"p. {from_page}" if from_page == to_page else f"pp. {from_page}–{to_page}"
        img_span = f"{pages[0]:05d}" if len(pages) == 1 else f"{pages[0]:05d}–{pages[-1]:05d}"
        p_el.text = revision_note or (
            f"Assembled {catalogue} ({page_span}, BSB image{'s' if len(pages) > 1 else ''} {img_span}) "
            "from Stage 2 closed-loop vision repair and Stage 3 independent visual audit."
        )

    used_ids: set[str] = {el.get(XML_ID) for el in out_root.iter() if el.get(XML_ID)}

    music_el = out_root.find(f"{MEI}music")
    if music_el is None:
        music_el = ET.SubElement(out_root, f"{MEI}music")
    else:
        music_el.clear()

    facs_el = ET.SubElement(music_el, f"{MEI}facsimile")
    body_el = ET.SubElement(music_el, f"{MEI}body")
    mdiv_el = ET.SubElement(
        body_el,
        f"{MEI}mdiv",
        {XML_ID: _next_id("mdiv_", used_ids), "decls": f"#work.{work_key}"},
    )
    score_el = ET.SubElement(mdiv_el, f"{MEI}score")

    page_roots: list[tuple[int, ET.Element]] = []
    if input_meis is not None:
        if len(input_meis) != len(pages):
            raise ValueError(f"--input-mei count ({len(input_meis)}) must match --pages count ({len(pages)})")
        page_files = list(zip(pages, input_meis))
    else:
        page_files = [(p, stage3_dir / f"bsb00023110_{p:05d}_stage3.mei") for p in pages]
    for p, mei_file in page_files:
        if not mei_file.is_file():
            raise FileNotFoundError(f"Missing Stage 3 MEI: {mei_file}")
        page_root = ET.parse(mei_file).getroot()
        placeholder = page_root.find(f".//{MEI}measure[@type='omr-placeholder']")
        if placeholder is not None:
            raise ValueError(f"{mei_file}: unresolved OMR placeholder {placeholder.get(XML_ID) or placeholder.get('n')}")
        page_roots.append((p, page_root))

    opening_meter = _extract_opening_meter(page_roots[0][1])
    opening_clefs = _extract_opening_clefs(page_roots[0][1])
    opening_key_sig = _extract_opening_key_sig(page_roots[0][1])
    sg_sym = staffgrp_symbol or _extract_opening_staffgrp_symbol(page_roots[0][1])

    sd_open = ET.SubElement(score_el, f"{MEI}scoreDef", {XML_ID: _next_id("scoredef_", used_ids)})
    sg_open = ET.SubElement(sd_open, f"{MEI}staffGrp", {XML_ID: _next_id("staffgrp_", used_ids), "symbol": sg_sym})
    ordered_staves = sorted(opening_clefs.keys(), key=lambda k: (0, int(k)) if k.isdigit() else (1, 0))
    for ch_idx, sn in enumerate(ordered_staves):
        sh, ln = opening_clefs[sn]
        sdef = ET.SubElement(
            sg_open,
            f"{MEI}staffDef",
            {
                XML_ID: _next_id(f"staffdef_s{sn}_", used_ids),
                "n": sn,
                "lines": "5",
                "clef.shape": sh,
                "clef.line": ln,
            },
        )
        ET.SubElement(
            sdef,
            f"{MEI}instrDef",
            {XML_ID: _next_id(f"instr_s{sn}_", used_ids), "midi.channel": str(ch_idx), "midi.instrnum": "19"},
        )
        ET.SubElement(sdef, f"{MEI}keySig", {XML_ID: _next_id(f"ks_s{sn}_", used_ids), "sig": opening_key_sig})
        ms_attrs = {XML_ID: _next_id(f"ms_s{sn}_", used_ids), **opening_meter}
        ET.SubElement(sdef, f"{MEI}meterSig", ms_attrs)

    section_el = ET.SubElement(score_el, f"{MEI}section", {XML_ID: _next_id("section_", used_ids)})

    versus_headings = versus_headings or {}
    versus_meter_breaks = versus_meter_breaks or {}
    global_measure_n = 0
    total_annots = 0

    for surf_idx, (page_num, proot) in enumerate(page_roots, start=1):
        p_surf_orig = proot.find(f".//{MEI}surface")
        p_sec_orig = proot.find(f".//{MEI}section")
        if p_surf_orig is None or p_sec_orig is None:
            raise ValueError(f"Page {page_num} missing <surface> or <section>")

        surf = copy.deepcopy(p_surf_orig)
        sec_children = [copy.deepcopy(ch) for ch in list(p_sec_orig) if _local(ch.tag) != "pb"]

        # Deduplicate xml:ids across pages while remapping all internal references cleanly.
        _uniquify_subtree_ids([surf, *sec_children], used_ids=used_ids, prefix=f"p{page_num}")

        # Normalize surface numbering & bounds so every zone sits strictly inside surface box.
        surf.set("n", str(surf_idx))
        if not surf.get(XML_ID):
            surf.set(XML_ID, _next_id(f"surface_p{page_num}_", used_ids))
        g_el = surf.find(f"{MEI}graphic")
        w_max = int(float(surf.get("lrx") or (g_el.get("width") if g_el is not None else "0") or 0))
        h_max = int(float(surf.get("lry") or (g_el.get("height") if g_el is not None else "0") or 0))
        if g_el is not None:
            gw = int(float(g_el.get("width") or w_max))
            gh = int(float(g_el.get("height") or h_max))
            w_max = max(w_max, gw)
            h_max = max(h_max, gh)
            if not g_el.get("mimetype"):
                g_el.set("mimetype", "image/jpeg")
            g_target = g_el.get("target") or ""
            if w_max and g_target.endswith("/full/full/0/default.jpg"):
                g_el.set("target", g_target.replace("/full/full/0/default.jpg", f"/full/{w_max},/0/default.jpg"))
            surf.set("ulx", "0")
            surf.set("uly", "0")
            surf.set("lrx", str(w_max))
            surf.set("lry", str(h_max))

        # Keep only referenced measure zones (prevent unused_measure_zone) and clamp coords.
        used_zone_ids = {
            tok.removeprefix("#")
            for ch in sec_children
            if _local(ch.tag) == "measure"
            for tok in (ch.get("facs") or "").split()
        }
        for z in list(surf.findall(f"{MEI}zone")):
            if z.get("type") == "measure":
                if z.get(XML_ID) not in used_zone_ids:
                    surf.remove(z)
                    continue
                for coord, bound in (("ulx", 0), ("uly", 0)):
                    if z.get(coord) is not None and float(z.get(coord)) < bound:
                        z.set(coord, str(bound))
                if w_max and z.get("lrx") is not None and float(z.get("lrx")) > w_max:
                    z.set("lrx", str(w_max))
                if h_max and z.get("lry") is not None and float(z.get("lry")) > h_max:
                    z.set("lry", str(h_max))

        facs_el.append(surf)

        # Page break pointing to this surface
        ET.SubElement(
            section_el,
            f"{MEI}pb",
            {XML_ID: _next_id(f"pb_p{page_num}_", used_ids), "n": str(surf_idx), "facs": f"#{surf.get(XML_ID)}"},
        )

        for ch in sec_children:
            tag = _local(ch.tag)
            if tag == "measure":
                local_n = ch.get("n", "")
                key = (page_num, local_n)
                if key in versus_meter_breaks:
                    mb = versus_meter_breaks[key]
                    sd = ET.SubElement(section_el, f"{MEI}scoreDef", {XML_ID: _next_id(f"sd_p{page_num}_", used_ids)})
                    ET.SubElement(sd, f"{MEI}meterSig", {XML_ID: _next_id(f"ms_p{page_num}_", used_ids), **mb})
                global_measure_n += 1
                ch.set("n", str(global_measure_n))
                if key in versus_headings:
                    heading_txt = versus_headings[key]
                    existing_dirs = {" ".join("".join(d.itertext()).split()) for d in ch.findall(f"{MEI}dir")}
                    if heading_txt not in existing_dirs:
                        d_el = ET.SubElement(
                            ch,
                            f"{MEI}dir",
                            {
                                XML_ID: _next_id(f"dir_v_", used_ids),
                                "staff": "1",
                                "place": "above",
                                "tstamp": "1",
                            },
                        )
                        d_el.text = heading_txt
                for ann in ch.findall(f"{MEI}annot"):
                    if ann.get("type") == "editorial":
                        total_annots += 1
                        if not ann.get("resp"):
                            ann.set("resp", "#resp.ai_loop")
                        if ann.get("label") == "source-reading" and not ann.get("source"):
                            ann.set("source", "#src.ddt1892")
            section_el.append(ch)

    # Strip any leftover ppq attributes and ensure every addressable event element has an xml:id.
    for el in music_el.iter():
        el.attrib.pop("ppq", None)
        tag = _local(el.tag)
        if tag in event_tags and not el.get(XML_ID):
            el.set(XML_ID, _next_id(f"{tag}_", used_ids))
        elif tag in ("sb", "pb", "scoreDef", "meterSig", "clef", "keySig", "surface", "graphic", "zone", "repeatMark", "verse", "syl") and not el.get(XML_ID):
            el.set(XML_ID, _next_id(f"{tag}_", used_ids))

    ET.indent(out_root, space="   ")
    xml_body = ET.tostring(out_root, encoding="unicode")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(XML_PROLOG + xml_body + "\n", encoding="utf-8")

    # Recompute @accid.ges across the whole assembled work.
    accid_report = regenerate_accid_ges.write_work({"key": out_path.stem, "file": str(out_path.resolve())})

    return {
        "output": str(out_path),
        "pages": pages,
        "printed_pages": f"{from_page}-{to_page}",
        "total_measures": global_measure_n,
        "editorial_annots": total_annots,
        "accid_ges": accid_report,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work-key", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--catalogue", required=True)
    ap.add_argument("--pages", nargs="+", type=int, required=True)
    ap.add_argument("--stage3-dir", type=Path, default=Path("validation/runs/pilot_a/stage3"))
    ap.add_argument("--input-mei", action="append", type=Path, default=None, help="Explicit Stage 3 MEI path(s), matching --pages order")
    ap.add_argument("--staffgrp-symbol", default=None, choices=("brace", "bracket", "bracketsq", "line", "none"), help="Override opening <staffGrp @symbol>")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument(
        "--versus-heading",
        action="append",
        default=[],
        help="Format: PAGE:LOCAL_M=Heading text (e.g. 25:1=1. Versus. Choralis in Cantu.)",
    )
    ap.add_argument(
        "--versus-meter",
        action="append",
        default=[],
        help="Format: PAGE:LOCAL_M=COUNT/UNIT[:SYM] (e.g. 29:1=4/4:common)",
    )
    ap.add_argument(
        "--revision-note",
        default=None,
        help="Optional custom <revisionDesc> change description text",
    )
    args = ap.parse_args()

    headings: dict[tuple[int, str], str] = {}
    for item in args.versus_heading:
        loc, txt = item.split("=", 1)
        p_s, m_s = loc.split(":", 1)
        headings[(int(p_s), m_s)] = txt.strip()

    meters: dict[tuple[int, str], dict[str, str]] = {}
    for item in args.versus_meter:
        loc, spec = item.split("=", 1)
        p_s, m_s = loc.split(":", 1)
        parts = spec.split(":")
        cu = parts[0].split("/")
        d = {"count": cu[0], "unit": cu[1]}
        if len(parts) > 1 and parts[1]:
            d["sym"] = parts[1]
        meters[(int(p_s), m_s)] = d

    res = assemble_work(
        work_key=args.work_key,
        title=args.title,
        catalogue=args.catalogue,
        pages=args.pages,
        stage3_dir=args.stage3_dir,
        out_path=args.out,
        input_meis=args.input_mei,
        staffgrp_symbol=args.staffgrp_symbol,
        versus_headings=headings,
        versus_meter_breaks=meters,
        revision_note=args.revision_note,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
