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
from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config
from edition_pipeline.cross_page_ties import (  # noqa: E402
    _effective_staff,
    _flatten_layer_events,
    _match_note_pairs,
    _require_temporal_edge,
    emit_cross_page_tie_elements,
    existing_tie_pairs,
)
from edition_pipeline.work_spec import load_json_strict, require_assembly_date, validate_cross_page_ties  # noqa: E402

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


def _duplicate_xml_ids(elements: list[ET.Element]) -> list[str]:
    seen: dict[str, int] = {}
    for root_el in elements:
        for el in root_el.iter():
            old_id = el.get(XML_ID)
            if not old_id:
                continue
            seen[old_id] = seen.get(old_id, 0) + 1
    return sorted(xid for xid, count in seen.items() if count > 1)


def _parent_map(root: ET.Element) -> dict[ET.Element, ET.Element]:
    return {child: parent for parent in root.iter() for child in parent}


def _enclosing(el: ET.Element, parents: dict[ET.Element, ET.Element], tag: str) -> ET.Element | None:
    cur: ET.Element | None = el
    while cur is not None:
        if _local(cur.tag) == tag:
            return cur
        cur = parents.get(cur)
    return None


def _pitch_set(el: ET.Element) -> set[tuple[str, str]]:
    tag = _local(el.tag)
    if tag == "note":
        return {(str(el.get("pname") or ""), str(el.get("oct") or ""))}
    if tag == "chord":
        return {
            (str(note.get("pname") or ""), str(note.get("oct") or ""))
            for note in el.findall(f"{MEI}note")
        }
    return set()


def _apply_cross_page_ties(
    *,
    ties: list[dict[str, Any]],
    pages: list[int],
    page_id_maps: dict[int, dict[str, str]],
    page_measures: dict[int, list[ET.Element]],
    page_local_ns: dict[int, dict[ET.Element, str]],
    id_index: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
    used_ids: set[str],
    music_el: ET.Element | None = None,
) -> list[str]:
    ties = validate_cross_page_ties(ties, pages=pages)
    applied: list[str] = []
    seam_counts: dict[tuple[int, int, str], int] = {}
    scan_root = music_el if music_el is not None else next(iter(id_index.values()), None)
    existing_pairs: set[tuple[str | None, str | None]] = set()
    if scan_root is not None:
        root_for_scan = scan_root
        while parents.get(root_for_scan) is not None:
            root_for_scan = parents[root_for_scan]
        existing_pairs = existing_tie_pairs(root_for_scan)
    for index, raw in enumerate(ties):
        from_page = raw["from_page"]
        to_page = raw["to_page"]
        start_raw = raw["startid"]
        end_raw = raw["endid"]
        from_map = page_id_maps.get(from_page) or {}
        to_map = page_id_maps.get(to_page) or {}
        if start_raw not in from_map:
            raise ValueError(f"cross_page_ties[{index}]: startid {start_raw!r} is missing on page {from_page}")
        if end_raw not in to_map:
            raise ValueError(f"cross_page_ties[{index}]: endid {end_raw!r} is missing on page {to_page}")
        start_id = from_map[start_raw]
        end_id = to_map[end_raw]
        start_el = id_index.get(start_id)
        end_el = id_index.get(end_id)
        if start_el is None or end_el is None:
            raise ValueError(f"cross_page_ties[{index}]: resolved endpoint elements are missing")
        if _local(start_el.tag) not in {"note", "chord"} or _local(end_el.tag) not in {"note", "chord"}:
            raise ValueError(f"cross_page_ties[{index}]: endpoints must be <note> or <chord>")
        start_measure = _enclosing(start_el, parents, "measure")
        end_measure = _enclosing(end_el, parents, "measure")
        from_measures = page_measures.get(from_page) or []
        to_measures = page_measures.get(to_page) or []
        if start_measure not in from_measures or end_measure not in to_measures:
            raise ValueError(f"cross_page_ties[{index}]: endpoints are not on the declared pages")
        if raw.get("from_measure_local") not in (None, ""):
            local_n = page_local_ns.get(from_page, {}).get(start_measure)
            if str(local_n) != str(raw["from_measure_local"]):
                raise ValueError(
                    f"cross_page_ties[{index}]: startid is not in from_measure_local {raw['from_measure_local']!r}"
                )
        if raw.get("to_measure_local") not in (None, ""):
            local_n = page_local_ns.get(to_page, {}).get(end_measure)
            if str(local_n) != str(raw["to_measure_local"]):
                raise ValueError(
                    f"cross_page_ties[{index}]: endid is not in to_measure_local {raw['to_measure_local']!r}"
                )
        if not from_measures or start_measure is not from_measures[-1]:
            raise ValueError(f"cross_page_ties[{index}]: startid is not in the last measure of page {from_page}")
        if not to_measures or end_measure is not to_measures[0]:
            raise ValueError(f"cross_page_ties[{index}]: endid is not in the first measure of page {to_page}")
        _require_temporal_edge(start_el, parents=parents, edge="last", index=index, label="startid")
        _require_temporal_edge(end_el, parents=parents, edge="first", index=index, label="endid")
        note_pairs = _match_note_pairs(start_el, end_el, parents, index)
        declared_staff = str(raw["staff"]) if "staff" in raw and raw["staff"] not in (None, "") else None
        pair_staves: list[str] = []
        for start_note, end_note in note_pairs:
            s_staff = _effective_staff(start_note, parents)
            e_staff = _effective_staff(end_note, parents)
            if s_staff != e_staff:
                raise ValueError(
                    f"cross_page_ties[{index}]: staff mismatch {s_staff!r} vs {e_staff!r}"
                )
            if declared_staff is not None and declared_staff != s_staff:
                raise ValueError(
                    f"cross_page_ties[{index}]: declared staff {declared_staff!r} does not match effective staff {s_staff!r} "
                    "(use individual note IDs for partial/mixed-staff chord ties)"
                )
            pair_staves.append(s_staff)
        applied.extend(
            emit_cross_page_tie_elements(
                start_measure=start_measure,
                note_pairs=note_pairs,
                pair_staves=pair_staves,
                from_page=from_page,
                to_page=to_page,
                raw=raw,
                used_ids=used_ids,
                existing_pairs=existing_pairs,
                seam_counts=seam_counts,
                index=index,
                id_index=id_index,
            )
        )
    return applied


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


def _configure_work_header(
    mei: ET.Element, cfg: EditionConfig, profile: dict[str, Any], work_key: str,
) -> None:
    edition = cfg.edition
    head = mei.find(f"{MEI}meiHead")
    default = EditionConfig()
    for composer in head.findall(f".//{MEI}composer/{MEI}persName"):
        if (composer.text or "").strip() != edition.composer:
            composer.attrib.clear()
            composer.text = edition.composer
    source = head.find(f".//{MEI}source[@type='printed-edition']")
    if source is not None:
        source.set(XML_ID, edition.base_source_id)
        bibl = source.find(f"{MEI}bibl")
        if bibl is not None and (cfg.source.scan_prefix, edition.source_label) != (
            default.source.scan_prefix, default.edition.source_label,
        ):
            for tag in ("title", "composer", "editor", "imprint", "physLoc", "ref", "availability"):
                for element in bibl.findall(f"{MEI}{tag}"):
                    bibl.remove(element)
            title = ET.Element(f"{MEI}title")
            title.text = edition.source_label
            composer = ET.Element(f"{MEI}composer")
            composer.text = edition.composer
            bibl[:0] = [title, composer]
            decl = head.find(f".//{MEI}editorialDecl/{MEI}p")
            if decl is not None:
                decl.text = f"Digital encoding of {edition.source_label}."
            init = head.find(f".//{MEI}revisionDesc/{MEI}change/{MEI}changeDesc/{MEI}p")
            if init is not None:
                init.text = f"Initialized the {edition.id} work header."
        if bibl is not None:
            urn = bibl.find(f"{MEI}identifier[@type='URN']")
            if urn is not None and not edition.base_source_urn:
                bibl.remove(urn)
            elif urn is not None:
                urn.text = edition.base_source_urn
    public_base = profile.get("public_base_url")
    if edition.id != default.edition.id and profile.get("id") != edition.id:
        public_base = None
    uri = head.find(f".//{MEI}pubStmt/{MEI}identifier[@type='URI']")
    if uri is not None:
        rel = cfg.final_mei_rel(work_key).as_posix()
        uri.text = f"{public_base.rstrip('/')}/{rel}" if public_base else rel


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
    cross_page_ties: list[dict[str, Any]] | None = None,
    assembly_date: str | None = None,
    printed_from: str | None = None,
    printed_to: str | None = None,
    page_offset: int | None = None,
    root: Path | None = None,
    edition_config: EditionConfig | None = None,
) -> dict[str, Any]:
    ET.register_namespace("", MEI_NS)
    root = root or edition_root_for(out_path, fallback=edition_root_for(stage3_dir))
    cfg = edition_config or load_edition_config(root)
    profile_path = root / cfg.paths.profile
    if not profile_path.is_file() and cfg.paths.profile == load_edition_config(ROOT).paths.profile:
        profile_path = ROOT / cfg.paths.profile
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    event_tags = set(profile["event_elements"])

    if page_offset is None:
        page_offset = cfg.source.page_offset
    if type(page_offset) is not int:
        raise ValueError(f"page_offset must be an integer, got {page_offset!r}")
    from_page = str(printed_from) if printed_from is not None else str(pages[0] - page_offset)
    to_page = str(printed_to) if printed_to is not None else str(pages[-1] - page_offset)
    today = require_assembly_date(assembly_date) if assembly_date is not None else dt.date.today().isoformat()

    template = root / "docs/templates/mei-header-template.xml"
    if not template.is_file():
        template = ROOT / "docs/templates/mei-header-template.xml"
    tpl_text = template.read_text(encoding="utf-8")
    tpl_text = (
        tpl_text.replace("WORK_KEY", work_key)
        .replace("WORK_TITLE", title)
        .replace("SSWV_ID", catalogue)
        .replace("FROM_PAGE", from_page)
        .replace("TO_PAGE", to_page)
    )
    out_root = ET.fromstring(tpl_text.encode("utf-8"))
    _configure_work_header(out_root, cfg, profile, work_key)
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
        img_span = f"{pages[0]:0{cfg.source.page_digits}d}" if len(pages) == 1 else f"{pages[0]:0{cfg.source.page_digits}d}–{pages[-1]:0{cfg.source.page_digits}d}"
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
        page_files = [(p, stage3_dir / f"{cfg.page_stem(p)}_stage3.mei") for p in pages]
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
    page_id_maps: dict[int, dict[str, str]] = {}
    page_measures: dict[int, list[ET.Element]] = {}
    page_local_ns: dict[int, dict[ET.Element, str]] = {}

    for surf_idx, (page_num, proot) in enumerate(page_roots, start=1):
        p_surf_orig = proot.find(f".//{MEI}surface")
        p_sec_orig = proot.find(f".//{MEI}section")
        if p_surf_orig is None or p_sec_orig is None:
            raise ValueError(f"Page {page_num} missing <surface> or <section>")

        surf = copy.deepcopy(p_surf_orig)
        sec_children = [copy.deepcopy(ch) for ch in list(p_sec_orig) if _local(ch.tag) != "pb"]

        duplicates = _duplicate_xml_ids([surf, *sec_children])
        if duplicates:
            raise ValueError(
                f"Page {page_num} has duplicate xml:id value(s) making endpoint lookup ambiguous: {duplicates}"
            )

        # Deduplicate xml:ids across pages while remapping all internal references cleanly.
        page_id_maps[page_num] = _uniquify_subtree_ids(
            [surf, *sec_children], used_ids=used_ids, prefix=f"p{page_num}"
        )
        page_measures[page_num] = [ch for ch in sec_children if _local(ch.tag) == "measure"]
        page_local_ns[page_num] = {ch: str(ch.get("n") or "") for ch in page_measures[page_num]}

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
                            ann.set("source", f"#{cfg.edition.base_source_id}")
            section_el.append(ch)

    # Strip any leftover ppq attributes and ensure every addressable event element has an xml:id.
    for el in music_el.iter():
        el.attrib.pop("ppq", None)
        tag = _local(el.tag)
        if tag in event_tags and not el.get(XML_ID):
            el.set(XML_ID, _next_id(f"{tag}_", used_ids))
        elif tag in ("sb", "pb", "scoreDef", "meterSig", "clef", "keySig", "surface", "graphic", "zone", "repeatMark", "verse", "syl") and not el.get(XML_ID):
            el.set(XML_ID, _next_id(f"{tag}_", used_ids))

    applied_tie_ids: list[str] = []
    if isinstance(cross_page_ties, dict) and "ties" in cross_page_ties:
        cross_page_ties = cross_page_ties["ties"]
    if cross_page_ties is not None:
        parents = _parent_map(out_root)
        id_index = {el.get(XML_ID): el for el in out_root.iter() if el.get(XML_ID)}
        if isinstance(cross_page_ties, dict) and "ties" in cross_page_ties:
            cross_page_ties = cross_page_ties["ties"]
        applied_tie_ids = _apply_cross_page_ties(
            ties=cross_page_ties,
            pages=pages,
            page_id_maps=page_id_maps,
            page_measures=page_measures,
            page_local_ns=page_local_ns,
            id_index=id_index,
            parents=parents,
            used_ids=used_ids,
            music_el=music_el,
        )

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
        "cross_page_ties": len(applied_tie_ids),
        "cross_page_tie_ids": applied_tie_ids,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--work-key", required=True)
    ap.add_argument("--title", required=True)
    ap.add_argument("--catalogue", required=True)
    ap.add_argument("--pages", nargs="+", type=int, required=True)
    ap.add_argument("--stage3-dir", type=Path)
    ap.add_argument("--input-mei", action="append", type=Path, default=None, help="Explicit Stage 3 MEI path(s), matching --pages order")
    ap.add_argument("--staffgrp-symbol", default=None, choices=("brace", "bracket", "bracketsq", "line", "none"), help="Override opening <staffGrp @symbol>")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--edition-config", type=Path)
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
    ap.add_argument("--cross-page-ties", type=Path, default=None, help="JSON list of cross-page tie records")
    ap.add_argument("--assembly-date", default=None, help="Deterministic YYYY-MM-DD assembly date")
    ap.add_argument("--printed-from", default=None, help="Printed page range start for meiHead/revisionDesc")
    ap.add_argument("--printed-to", default=None, help="Printed page range end for meiHead/revisionDesc")
    ap.add_argument("--page-offset", type=int, default=None, help="Override the edition page offset")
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

    root = args.edition_config.absolute().parent if args.edition_config else edition_root_for(Path.cwd())
    cfg = load_edition_config(root, args.edition_config)
    res = assemble_work(
        work_key=args.work_key,
        title=args.title,
        catalogue=args.catalogue,
        pages=args.pages,
        stage3_dir=args.stage3_dir or root / "validation/runs/pilot_a/stage3",
        out_path=args.out or root / cfg.final_mei_rel(args.work_key),
        root=root,
        edition_config=cfg,
        input_meis=args.input_mei,
        staffgrp_symbol=args.staffgrp_symbol,
        versus_headings=headings,
        versus_meter_breaks=meters,
        revision_note=args.revision_note,
        cross_page_ties=(load_json_strict(args.cross_page_ties) if args.cross_page_ties else None),
        assembly_date=args.assembly_date,
        printed_from=getattr(args, "printed_from", None),
        printed_to=getattr(args, "printed_to", None),
        page_offset=args.page_offset,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
