#!/usr/bin/env python3
"""Build a staff-ruled human verification packet from Band 1 audit evidence."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from fractions import Fraction
from itertools import product
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ai_editorial_loop import notehead_geometry as ng
from ai_editorial_loop.dsl import MEI, VALID_DURS, XML_ID, mei_measure_to_dsl
from ai_editorial_loop.patch_ops import measure_surface_indices
from ai_editorial_loop.render import extract_svg_layout_boxes, render_mei_to_svg_pages

ROOT = Path(__file__).resolve().parents[1]
SVG = "{http://www.w3.org/2000/svg}"
LONGA_TEXT = "Final measure holds a diplomatic longa (dur='long', 16 quarters) in 4/2 cut time (metcon='false')."
LONGA_ANNOTATIONS = {"ann_part1_14_canon_09_2", "ann_part1_14_canon_11_2"}
STRUCTURAL = {
    ("SSWV 107", "181"): "b1yaojbb",
    ("SSWV 156", "118"): "m_placeholder_bsb00023110_00239_zone_a9b5dd2576a04a7e94",
    ("SSWV 156", "201"): "p16o66v",
}
PITCH = re.compile(r"[a-g][0-8]")
CROP_SCALE = 2


def parse_opus(path):
    report = path.read_text(encoding="utf-8")
    appendix = report.split("## Appendix A.", 1)[1].split("## Appendix B.", 1)[0]
    annotations = re.split(r"^### 4\.5\b", report, maxsplit=1, flags=re.M)[1].split("\n### ", 1)[0]
    pitch_rows, annot_rows = defaultdict(list), {}
    for line in appendix.splitlines():
        if re.match(r"^\|\s*\d", line):
            cat, measure, page, staff, onset, published, printed, entered, omr = (
                col.strip() for col in line.strip("|").split("|"))
            key = ("SSWV " + cat.removesuffix("†"), measure)
            pitch_rows[key].append(dict(printed_page=int(page), staff=staff, onset_q=float(onset),
                                        published=published, printed=printed, entered_at=entered, raw_omr=omr))
    special = re.search(r"\*\*One more bar[^\n]*?\*\* SSWV 107 m\. 181[^\n]+", appendix)
    if not special:
        raise ValueError("Missing Opus Appendix A finding for SSWV 107 m. 181")
    pitch_rows["SSWV 107", "181"].append({"printed_page": 44, "note": special.group().split("** ")[-1]})
    for line in annotations.splitlines():
        if match := re.match(r"\|\s*(\d+) m\. (\d+)\s*\|\s*`([^`]+)`\s*\|([^|]+)\|([^|]+)\|", line):
            cat, bar, aid, claim, reading = match.groups()
            annot_rows["SSWV " + cat, bar] = dict(annot_id=aid, published=claim.strip(), printed=reading.strip())
    if not pitch_rows or not annot_rows:
        raise ValueError("Could not parse Opus Appendix A and Section 4.5")
    return pitch_rows, annot_rows


def _clef(element, prefix=""):
    shape, line = element.get(prefix + "shape"), element.get(prefix + "line")
    if shape is None or line is None:
        return None
    dis = {"8": 7, "15": 14}.get(element.get(prefix + "dis"), 0)
    if element.get(prefix + "dis.place") == "below":
        dis = -dis
    return {"shape": shape, "line": int(line), "dis": dis}


def _duration(element, fallback=None):
    dur = element.get("dur")
    if dur is None and fallback is not None:
        element = fallback
        dur = element.get("dur")
    dots = int(element.get("dots", "0"))
    return VALID_DURS.get(dur, Fraction(0)) * (2 - Fraction(1, 2**dots))


def _layer_events(container, onset=Fraction(0), ratio=Fraction(1)):
    """Yield MEI events and their written onsets, including nested beams and tuplets."""
    for child in container:
        kind = child.tag.removeprefix(MEI)
        if kind in {"beam", "tuplet", "bTrem", "fTrem"}:
            scale = Fraction(int(child.get("numbase", "2")), int(child.get("num", "3"))) if kind == "tuplet" else 1
            onset = yield from _layer_events(child, onset, ratio * scale)
        elif kind in {"note", "chord", "rest", "space", "clef", "graceGrp"}:
            yield onset, child
            if kind not in {"clef", "graceGrp"} and "grace" not in child.attrib:
                fallback = child.find(f"{MEI}note") if kind == "chord" else None
                onset += _duration(child, fallback) * ratio
    return onset


def _signature(element, tag, prefix, fields):
    child = element.find(f"{MEI}{tag}")
    if child is None:
        return {key: element.get(f"{prefix}.{key}") for key in fields if element.get(f"{prefix}.{key}") is not None}
    result = {key: value for key, value in child.attrib.items() if key != XML_ID}
    if len(child):
        result["accidentals"] = [{k: v for k, v in member.attrib.items() if k != XML_ID} for member in child]
    return result


def _active_signature(per_staff, global_sig, staves):
    states = {staff: per_staff.get(staff, global_sig) for staff in staves}
    first = next(iter(states.values()), global_sig)
    return dict(first) if all(state == first for state in states.values()) else {"by_staff": states}


def _score_measures(root, wanted):
    clefs, key_sig, meter_sig = {}, {}, {}
    staff_keys, staff_meters = {}, {}
    clef_ids = {c.get(XML_ID): _clef(c) for c in root.iter(f"{MEI}clef") if c.get(XML_ID)}
    ties = list(root.iter(f"{MEI}tie"))
    tied_in = {t.get("endid", "").removeprefix("#") for t in ties}
    tied_out = {t.get("startid", "").removeprefix("#") for t in ties}
    for element in root.find(f".//{MEI}score").iter():
        if element.tag == f"{MEI}scoreDef":
            for tag, prefix, attrs, state, staff_state in (
                ("keySig", "key", ("sig", "mode", "pname"), key_sig, staff_keys),
                ("meterSig", "meter", ("count", "unit", "sym"), meter_sig, staff_meters),
            ):
                if signature := _signature(element, tag, prefix, attrs):
                    state.clear()
                    state.update(signature)
                    staff_state.clear()
                for staff_def in element.iter(f"{MEI}staffDef"):
                    if signature := _signature(staff_def, tag, prefix, attrs):
                        staff_state[staff_def.get("n")] = signature
            for staff_def in element.iter(f"{MEI}staffDef"):
                child = staff_def.find(f"{MEI}clef")
                clef = _clef(child) if child is not None else _clef(staff_def, "clef.")
                if clef is not None:
                    clefs[staff_def.get("n")] = clef
        if element.tag != f"{MEI}measure":
            continue
        mid = element.get(XML_ID)
        entering, changes, notes = dict(clefs), {}, []
        for staff in element.findall(f"{MEI}staff"):
            staff_n = staff.get("n")
            events = []
            for layer in staff.findall(f"{MEI}layer"):
                for onset, event in _layer_events(layer):
                    if event.tag == f"{MEI}clef":
                        clef = _clef(event) or clef_ids.get(event.get("sameas", "").removeprefix("#"))
                        if clef is not None:
                            change = {"onset_q": float(onset), **clef}
                            if change not in events:
                                events.append(change)
                        continue
                    if mid not in wanted:
                        continue
                    if event.tag == f"{MEI}note":
                        members = [event]
                    elif event.tag == f"{MEI}chord":
                        members = event.findall(f"{MEI}note")
                    elif event.tag == f"{MEI}graceGrp":
                        members = list(event.iter(f"{MEI}note"))
                    else:
                        continue
                    for note in members:
                        nid = note.get(XML_ID)
                        accid = note.find(f"{MEI}accid")
                        visual_staff = note.get("staff") or event.get("staff") or staff_n
                        notes.append(dict(note_id=nid, staff=int(visual_staff), home_staff=int(staff_n),
                                          layer=layer.get("n", "1"), onset_q=float(onset),
                                          dur=note.get("dur") or event.get("dur"), dots=int(note.get("dots", event.get("dots", "0"))),
                                          pname=note.get("pname"), oct=int(note.get("oct")),
                                          written_accid=note.get("accid") or (accid.get("accid") if accid is not None else None),
                                          accid_ges=note.get("accid.ges") or (accid.get("accid.ges") if accid is not None else None),
                                          tied_in=nid in tied_in or note.get("tie") in {"t", "m"},
                                          tied_out=nid in tied_out or note.get("tie") in {"i", "m"}))
            if events:
                events.sort(key=lambda event: event["onset_q"])
                changes[staff_n] = events
                clefs[staff_n] = {k: v for k, v in events[-1].items() if k != "onset_q"}
        if mid in wanted:
            staff_numbers = [staff.get("n") for staff in element.findall(f"{MEI}staff")]
            yield element, dict(key_sig=_active_signature(staff_keys, key_sig, staff_numbers),
                                meter_sig=_active_signature(staff_meters, meter_sig, staff_numbers),
                                active_clefs={"entering": entering, "changes": changes, "exiting": dict(clefs)},
                                current_dsl=mei_measure_to_dsl(element, all_ties=ties, include_ids=True),
                                editable_dsl=mei_measure_to_dsl(element, all_ties=ties),
                                notes=notes)


def _proposal(note, pitch):
    return {**{k: note[k] for k in ("note_id", "staff", "layer", "onset_q", "dur",
                                   "written_accid", "accid_ges", "tied_in", "tied_out")},
            "current_pname": note["pname"], "current_oct": note["oct"],
            "proposed_pname": pitch[0], "proposed_oct": int(pitch[1])}


def _match_opus(row, notes, key):
    """Match the quoted sequence of single notes or slash-separated chords."""
    groups = []
    for side in ("published", "printed"):
        sequence = re.sub(r"\s*\([^)]*\)", "", row[side])
        groups.append([part.split("/") for part in sequence.split()])
    old, new = groups
    if len(old) != len(new) or any(len(a) != len(b) for a, b in zip(old, new)):
        raise ValueError(f"{key}: unmatched Opus pitch groups {old} / {new}")
    by_onset = defaultdict(list)
    for note in notes:
        if note["staff"] == int(row["staff"]) and note["onset_q"] >= row["onset_q"]:
            by_onset[note["onset_q"]].append(note)
    onsets = sorted(by_onset)
    if not onsets or onsets[0] != row["onset_q"]:
        raise ValueError(f"{key}: Opus onset {row['onset_q']} not found")
    if any(not PITCH.fullmatch(pitch) for groups_by_side in groups for chord in groups_by_side for pitch in chord):
        raise ValueError(f"{key}: invalid Opus pitches {old} / {new}")

    def match(group_index, after):
        if group_index == len(old):
            yield []
            return
        # A row quotes only the affected notes, with unaffected notes or other
        # voices sometimes interleaved after the stated first onset.
        for loc in (range(1) if group_index == 0 else range(after, len(onsets))):
            simultaneous = by_onset[onsets[loc]]
            options = [[n for n in simultaneous if f"{n['pname']}{n['oct']}" == pitch]
                       for pitch in old[group_index]]
            if not all(options):
                continue
            for chord in product(*options):
                if len({n["note_id"] for n in chord}) != len(chord):
                    continue
                head = [_proposal(n, pitch) for n, pitch in zip(chord, new[group_index])]
                for tail in match(group_index + 1, loc + 1):
                    yield head + tail

    def sequence_onsets(edits):
        return tuple(edit["onset_q"] for edit in edits)

    matches = sorted(match(0, 0), key=sequence_onsets)
    if not matches or (len(matches) > 1 and sequence_onsets(matches[0]) == sequence_onsets(matches[1])):
        raise ValueError(f"{key}: no unique Opus pitch sequence {old} from quarter {row['onset_q']}")
    return matches[0]


def _cv_evidence(cv):
    flags = []
    for note in cv["flagged_notes"]:
        flag = dict(note)
        best = flag.get("best_pos")
        clef = re.fullmatch(r"([CFG])([1-5])", flag.get("clef") or "")
        if "best_pitch_label" not in flag:
            flag["best_pitch_label"] = (
                ng.staff_pos_to_pitch_label(round(best), clef[1], int(clef[2]))
                if best is not None and clef is not None else None
            )
        flags.append(flag)
    return {**cv, "flagged_notes": flags}


def _assets(item):
    iid = item["item_id"]
    return dict(raw_crop=f"crops/{iid}_raw.png", ruler_crop=f"crops/{iid}_ruler.png",
                system_strip=f"systems/{item['work_key']}_s{item['surface_index']}_sys{item['system_index']}.jpg",
                verovio_svg=f"svgs/{iid}.svg")


def _make_items(work, root, audit_surfaces, opus, target_annots, priority_only):
    key, catalog = work["key"], work["catalogue"]
    title = root.findtext(f".//{MEI}work/{MEI}title") or root.findtext(f".//{MEI}titleStmt/{MEI}title") or catalog
    owners = measure_surface_indices(root)
    audit_by_mid = {bar["measure_id"]: (surface, bar) for surface in audit_surfaces for bar in surface["measures"]}
    lookup = {(m.get("n"), audit_by_mid[m.get(XML_ID)][0]["printed_page"]): m.get(XML_ID)
              for m in root.iter(f"{MEI}measure") if m.get(XML_ID) in audit_by_mid}
    priority = {}
    for cat, n in dict.fromkeys([*opus, *target_annots]):
        if cat != catalog:
            continue
        rows = opus.get((cat, n), [])
        target = target_annots.get((cat, n))
        if rows:
            mid = lookup.get((n, rows[0]["printed_page"]))
        else:
            mid = next((m.get(XML_ID) for m in root.iter(f"{MEI}measure")
                        if m.get("n") == n and any(a.get(XML_ID) == target["annot_id"] for a in m.iter(f"{MEI}annot"))), None)
        if not mid:
            raise ValueError(f"{cat} m. {n}: priority bar missing from audit or published MEI")
        priority[mid] = (rows, target)

    if not priority_only:
        extras = {mid for mid, (_, cv) in audit_by_mid.items() if cv["flagged"]}
    else:
        extras = set()
    for measure, score in _score_measures(root, priority.keys() | extras):
        mid, n = measure.get(XML_ID), measure.get("n")
        rows, target = priority.get(mid, ([], None))
        surface, cv = audit_by_mid[mid]
        if owners.get(mid) != surface["surface_index"]:
            raise ValueError(f"{key} {mid}: audit surface disagrees with MEI")
        if (catalog, n) in STRUCTURAL and mid != STRUCTURAL[catalog, n]:
            raise ValueError(f"{key} m. {n}: unexpected structural measure ID {mid}")
        category = ("opus_107_m181" if mid == "b1yaojbb" else "opus_79" if rows
                    else "false_annot_only" if target else "cv_extra")
        annotations = []
        for annot in measure.iter(f"{MEI}annot"):
            aid = annot.get(XML_ID)
            is_target = bool(target and aid == target["annot_id"])
            rewrite = is_target and aid in LONGA_ANNOTATIONS
            annotations.append(dict(annot_id=aid, label=annot.get("label"), resp=annot.get("resp", ""),
                                    plist=annot.get("plist", ""), text=" ".join("".join(annot.itertext()).split()),
                                    is_target=is_target, suggested_action="rewrite" if rewrite else "delete" if is_target else "keep",
                                    suggested_text=LONGA_TEXT if rewrite else ""))
        if target and not any(a["is_target"] for a in annotations):
            raise ValueError(f"{key} {mid}: missing target annotation {target['annot_id']}")

        layer_dsl, measure_dsl = [], None
        edits = []
        claims = [dict(row) for row in rows]
        if mid == "b1yaojbb":
            layer_dsl = [dict(staff_n="2", layer_n="1", dsl="g3:4:up d3:4:up c3:2:up")]
        elif mid == STRUCTURAL["SSWV 156", "118"]:
            measure_dsl = copy.deepcopy(score["editable_dsl"])
            measure_dsl["2"] = measure_dsl["2"][:2]
        elif mid == "p16o66v":
            layer_dsl = [dict(staff_n="2", layer_n="1", dsl="f#3:breve")]
        elif claims:
            for row in claims:
                matched = _match_opus(row, score["notes"], f"{catalog} m. {n}")
                row["matched_note_ids"] = [note["note_id"] for note in matched]
                edits.extend(matched)
        item = dict(item_id=f"{key}__{mid}", category=category, priority=mid in priority,
                    in_corrected_work=catalog in {"SSWV 102", "SSWV 103"}, has_target_annot=bool(target),
                    cv_flagged=cv["flagged"], work_key=key, catalogue=catalog, work_title=title,
                    mei_file=work["file"], printed_page=surface["printed_page"], bsb_stem=surface["bsb_stem"],
                    surface_index=surface["surface_index"], system_index=cv["system"], measure_n=n, measure_id=mid,
                    proposed_note_edits=edits, proposed_layer_dsl=layer_dsl, proposed_measure_dsl=measure_dsl,
                    annotations=annotations, opus_claims=claims + ([target] if target else []),
                    cv_result=_cv_evidence(cv), **score)
        item["assets"] = _assets(item)
        yield item


def _draw_ruler(raw, box, system, item):
    ruler = raw.copy()
    draw = ImageDraw.Draw(ruler, "RGBA")
    left, top, right, _ = box
    active = item["active_clefs"]
    blue = (27, 82, 166, 230)
    labels = ImageFont.load_default(size=23)
    for track in system.staves:
        staff = str(track.staff_n)

        def y_at(pos, absolute_x):
            return (system.crop_uly + track.pos_to_y(pos, absolute_x - system.crop_ulx) - top) * CROP_SCALE

        for pos in range(-2, 11, 2):
            xs = [*range(left, right, 12), right - 1]
            draw.line([((x - left) * CROP_SCALE, y_at(pos, x)) for x in xs],
                      fill=(*blue[:3], 90 if pos in (-2, 10) else 140), width=2)
            for x, state, anchor in ((left + 4, "entering", "lm"), (right - 5, "exiting", "rm")):
                clef = active[state].get(staff)
                if clef:
                    label = ng.staff_pos_to_pitch_label(pos, clef["shape"], clef["line"], clef["dis"])
                    draw.text(((x - left) * CROP_SCALE, y_at(pos, x)), label, font=labels, fill=blue, anchor=anchor,
                              stroke_width=2, stroke_fill=(255, 255, 255, 230))
        for flag in item["cv_result"]["flagged_notes"]:
            if flag["staff_n"] != track.staff_n:
                continue
            x = flag.get("matched_x")
            if x is None:
                x = flag.get("estimated_x")
            x = system.crop_ulx + x if x is not None else (left + right) / 2
            px = (x - left) * CROP_SCALE
            for field, color, radius in (("encoded_pos", (205, 38, 40, 240), 14),
                                         ("best_pos", (21, 143, 57, 240), 18)):
                if flag.get(field) is not None:
                    py = y_at(flag[field], x)
                    draw.ellipse((px - radius, py - radius, px + radius, py + radius), outline=color, width=3)
    return ruler


def _scan_assets(root, items, out_dir, corpus_root):
    by_surface = defaultdict(list)
    for item in items:
        by_surface[item["surface_index"]].append(item)
    for index, bars in by_surface.items():
        page = ng.load_page_for_mei(root, surface_index=index, corpus_root=corpus_root, use_cache=False)
        if page is None:
            raise ValueError(f"{bars[0]['work_key']}: missing scan geometry for surface {index}")
        with Image.open(page.scan_path) as source:
            scan = source.convert("RGB")
        strips = set()
        for item in bars:
            system, zone = page.system_for_measure(item["measure_id"])
            if system is None or zone is None:
                raise ValueError(f"{item['item_id']}: no scan zone")
            if system.system_index != item["system_index"]:
                raise ValueError(f"{item['item_id']}: audit system disagrees with scan geometry")
            paths = item["assets"]
            box = (max(0, zone["ulx"] - 90), max(0, zone["uly"] - 56),
                   min(scan.width, zone["lrx"] + 90), min(scan.height, zone["lry"] + 56))
            raw = scan.crop(box)
            raw = raw.resize((raw.width * CROP_SCALE, raw.height * CROP_SCALE), Image.Resampling.BICUBIC)
            raw.save(out_dir / paths["raw_crop"])
            _draw_ruler(raw, box, system, item).save(out_dir / paths["ruler_crop"])
            if paths["system_strip"] not in strips:
                strip = scan.crop((0, max(0, system.crop_uly - 24), scan.width,
                                   min(scan.height, system.crop_lry + 24)))
                strip.save(out_dir / paths["system_strip"], quality=85)
                strips.add(paths["system_strip"])


def _svg_assets(mei_file, items, out_dir):
    wanted = {item["measure_id"]: out_dir / item["assets"]["verovio_svg"] for item in items}
    pages, _, _ = render_mei_to_svg_pages(mei_file)
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    for page in pages:
        root = ET.fromstring(page)
        systems = root.findall(f".//{SVG}g[@class='system']")
        if not any(m.get("id") in wanted for s in systems for m in s.findall(f".//{SVG}g[@class='measure']")):
            continue
        boxes = extract_svg_layout_boxes(page)["systems"]
        page_transform = root.find(f".//{SVG}g[@class='page-margin']").get("transform", "")
        for bounds in boxes:
            system = systems[bounds["system_index"] - 1]
            for box in bounds["measures"]:
                mid = box["measure_id"]
                if mid not in wanted:
                    continue
                x, y = bounds["x1"] - 480, bounds["content_y1"] - 1200
                width = bounds["x2"] - x + 480
                height = bounds["content_y2"] - y + 1200
                sliced = ET.Element(SVG + "svg", {"id": root.get("id", ""), "viewBox": f"{x:g} {y:g} {width:g} {height:g}"})
                for tag in ("desc", "defs", "style"):
                    for node in root.findall(SVG + tag):
                        sliced.append(node)
                ET.SubElement(sliced, SVG + "rect", x=str(x), y=str(y), width=str(width),
                              height=str(height), fill="white", style="stroke:none")
                ET.SubElement(sliced, SVG + "rect", x=str(box["x1"]), y=str(box["y1"] - 380),
                              width=str(box["x2"] - box["x1"]), height=str(box["y2"] - box["y1"] + 760),
                              rx="120", fill="#9cc5ec", opacity="0.35", style="stroke:none", **{"data-measure": mid})
                group = ET.SubElement(sliced, SVG + "g", {"transform": page_transform})
                group.append(system)
                wanted.pop(mid).write_bytes(ET.tostring(sliced, encoding="utf-8", default_namespace=None))
    if wanted:
        raise ValueError(f"{mei_file}: Verovio did not render system context for {', '.join(wanted)}")


def build_packet(audit, opus_review, out_dir, *, limit_works=None, priority_only=False, root=ROOT, render_assets=True):
    opus, annotations = parse_opus(opus_review)
    audit_by_work = defaultdict(list)
    for surface in json.loads(audit.read_text(encoding="utf-8"))["surfaces"]:
        audit_by_work[surface["work_key"]].append(surface)
    manifest = json.loads((root / "validation/works.json").read_text(encoding="utf-8"))
    works = manifest["works"]
    if limit_works:
        unknown = set(limit_works) - {work["key"] for work in works}
        if unknown:
            raise ValueError(f"Unknown work keys: {', '.join(sorted(unknown))}")
        works = [work for work in works if work["key"] in limit_works]
    else:
        missing = {catalogue for catalogue, _ in opus.keys() | annotations.keys()} - {w["catalogue"] for w in works}
        if missing:
            raise ValueError(f"Opus works missing from manifest: {', '.join(sorted(missing))}")
    for directory in ("crops", "systems", "svgs"):
        (out_dir / directory).mkdir(parents=True, exist_ok=True)
    packet = dict(schema_version=1, packet=out_dir.name, works={}, items=[])
    for work in works:
        path = root / work["file"]
        raw = path.read_bytes()
        mei = ET.fromstring(raw)
        items = list(_make_items(work, mei, audit_by_work[work["key"]], opus, annotations, priority_only))
        if not items:
            continue
        packet["works"][work["key"]] = {"mei_file": work["file"], "input_sha256": hashlib.sha256(raw).hexdigest()}
        packet["items"].extend(items)
        if render_assets:
            _scan_assets(mei, items, out_dir, root)
            _svg_assets(path, items, out_dir)
    packet["items"].sort(key=lambda item: not item["priority"])
    if len({item["item_id"] for item in packet["items"]}) != len(packet["items"]):
        raise ValueError("Duplicate packet item IDs")
    payload = json.dumps(packet, indent=2, ensure_ascii=False, allow_nan=False)
    (out_dir / "packet.json").write_text(payload + "\n", encoding="utf-8")
    _write_index(out_dir, payload)
    return packet


def _write_index(out_dir, payload):
    script = (Path(__file__).parent / "ai_editorial_loop/verification_packet.js").read_text(encoding="utf-8")
    if "</script" in script.lower():
        raise ValueError("Packet script contains an HTML script terminator")
    data = payload.replace("<", "\\u003c")
    (out_dir / "index.html").write_text(HTML_HEAD + '<script type="application/json" id="packet-data">'
                                       + data + '</script><script>' + script + '</script></body></html>\n', encoding="utf-8")


HTML_HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Band 1 print verification</title>
<style>
:root {color-scheme:light; --ink:#1d2730; --muted:#505e6b; --paper:#f6f5f0; --accent:#124c79}
* {box-sizing:border-box} body {margin:0; color:var(--ink); background:var(--paper); font:1rem/1.5 system-ui,sans-serif}
header,main {max-width:96rem; margin:auto; padding:1rem clamp(.8rem,3vw,2.4rem)}
header {border-bottom:1px solid #cbd3da} h1,h2,h3,p {margin:.3rem 0 .65rem}
h1,h2 {font-family:Georgia,serif} h1 {font-size:clamp(1.7rem,4vw,2.65rem)}
nav,.toolbar,.actions {display:flex; flex-wrap:wrap; align-items:center; gap:.45rem; margin:.65rem 0}
button,select,input,textarea {font:inherit; color:inherit} button,select,input:not([type=checkbox]),textarea {border:1px solid #aeb9c4; border-radius:.3rem; padding:.32rem .55rem; background:#fff}
button {cursor:pointer} button[aria-pressed=true], button.primary {background:var(--accent); color:#fff}
button:disabled {opacity:.55; cursor:default} :focus-visible {outline:3px solid #207bb7; outline-offset:2px}
img {display:block; width:100%; height:auto; background:white} figure {margin:.3rem 0 1rem}
figcaption,#progress,#storage-status {color:var(--muted)} .layout {display:grid; grid-template-columns:minmax(0,1.3fr) minmax(0,1fr); gap:1rem}
section.panel {min-width:0; background:#fff; border:1px solid #cbd3da; border-radius:.4rem; padding:1rem}
details {margin:.7rem 0} summary {cursor:pointer; font-weight:600} pre {white-space:pre-wrap; overflow-wrap:anywhere; font-size:.86rem}
table {border-collapse:collapse; width:100%; font-size:.88rem} th,td {padding:.25rem .4rem; text-align:left; border-bottom:1px solid #dfe5e9} th {vertical-align:bottom}
tr.changed {background:#e5f1fb} tr.changed td:first-child {border-left:3px solid var(--accent)}
.badges {display:flex; flex-wrap:wrap; gap:.3rem; margin:.5rem 0 1rem}
.badges span {border:1px solid #b5c8da; border-radius:.25rem; padding:.1rem .42rem; color:#153d5e; background:#eaf3fa; font-size:.72rem; font-weight:700}
.scroll {overflow:auto} .notice {background:#fff0ce; border-left:.25rem solid #936209; padding:.65rem .8rem; margin:.8rem 0}
textarea {width:100%; min-height:4rem} .dsl {font-family:monospace} .pitch {width:4.3rem}
.field {display:block; margin:.55rem 0} #feedback {color:#963126} kbd {font-family:inherit; font-weight:700}
@media (max-width:58rem) {.layout {grid-template-columns:1fr}}
</style></head><body>
<header><h1>Band 1 print verification</h1><nav id="filters" aria-label="Filter bars"></nav>
<div class="toolbar"><button id="prev">Previous · K</button><button id="next">Next · J</button>
<span id="progress"></span><button id="download">Download decisions.json</button>
<button id="import">Import decisions.json</button><input id="import-file" type="file" accept=".json,application/json" hidden>
<span id="storage-status" role="status"></span></div></header>
<main id="item"></main>
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--opus-review", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--limit-works", nargs="+", action="extend")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--priority-only", action="store_true")
    selection.add_argument("--include-extra-cv", action="store_true", help="Include extra CV flags (the default)")
    args = parser.parse_args(argv)
    packet = build_packet(args.audit, args.opus_review, args.out_dir,
                          limit_works=args.limit_works, priority_only=args.priority_only)
    counts = {category: sum(item["category"] == category for item in packet["items"])
              for category in ("opus_79", "opus_107_m181", "false_annot_only", "cv_extra")}
    print(json.dumps({"packet": str(args.out_dir / "packet.json"), "items": len(packet["items"]), **counts}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
