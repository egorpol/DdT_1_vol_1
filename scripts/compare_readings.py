#!/usr/bin/env python3
"""Pure-stdlib comparator of Stage 2 MEI against blind Stage 3a Voice-DSL readings."""
from __future__ import annotations

import argparse
import json
import xml.etree.ElementTree as ET
from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import Any

from ai_editorial_loop.dsl import (
    MEI,
    VALID_DURS,
    XML_ID,
    CompileResult,
    DSLSyntaxError,
    compile_measure_dsl,
    mei_measure_to_dsl,
)
from edition_pipeline.receipts import atomic_write_json

_ACCID_NORM = {
    "##": "x", "x": "x", "ss": "x",
    "#": "s", "s": "s",
    "b": "f", "f": "f",
    "bb": "ff", "ff": "ff",
    "n": "n",
}
_ACCID_DSL = {"x": "x", "s": "#", "f": "b", "ff": "bb", "n": "n", "": ""}
_NON_DSL_TAGS = (
    "dir", "slur", "fing", "dynam", "beamSpan", "arpeg", "repeatMark",
    "harm", "tempo", "ornam", "trill", "mordent", "turn",
)
_TSTAMP_PRESERVE_TAGS = frozenset({"dir", "dynam", "tempo", "harm", "repeatMark"})
_TUPLET_VIS_ATTRS = ("bracket.visible", "num.visible", "num.place", "bracket.place", "num.format")
_PITCH_ORDER = {"c": 0, "d": 1, "e": 2, "f": 3, "g": 4, "a": 5, "b": 6}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _norm_accid(raw: str | None) -> str:
    if not raw:
        return ""
    return _ACCID_NORM.get(str(raw), str(raw))


def _written_accid(note: ET.Element) -> str:
    acc = note.get("accid")
    if not acc:
        for child in note:
            if _local(child.tag) == "accid" and child.get("accid"):
                acc = child.get("accid")
                break
    return _norm_accid(acc)


def _dots(el: ET.Element) -> int:
    raw = el.get("dots") or "0"
    return int(raw) if raw.isdigit() else 0


def _dur_quarters(dur: str | None, dots: int, tuplet: tuple[int, int] | None) -> Fraction:
    base = VALID_DURS.get(dur or "", Fraction(0))
    written = base * (2 - Fraction(1, 2 ** dots)) if dots else base
    if tuplet and tuplet[1]:
        written *= Fraction(tuplet[1], tuplet[0])
    return written


def _meter_quarters_from_meter(meter: dict[str, Any] | None) -> Fraction | None:
    if not meter:
        return None
    try:
        count = sum(int(part) for part in str(meter.get("count") or "").split("+") if part)
        unit = int(meter.get("unit") or 0)
    except (TypeError, ValueError):
        return None
    if count <= 0 or unit <= 0:
        return None
    if meter.get("sym") == "cut" and (count, unit) == (2, 2):
        count = 4
    return Fraction(4 * count, unit)


def _iter_page_meters(root: ET.Element) -> list[tuple[ET.Element, Fraction | None, dict[str, Any]]]:
    meter_q: Fraction | None = Fraction(4)
    meter_info: dict[str, Any] = {"count": "4", "unit": "4"}
    opening = root.find(f".//{MEI}score/{MEI}scoreDef")
    section = root.find(f".//{MEI}section")
    out: list[tuple[ET.Element, Fraction | None, dict[str, Any]]] = []
    children = ([opening] if opening is not None else []) + (list(section) if section is not None else [])
    for child in children:
        if child.tag == f"{MEI}scoreDef":
            sig = child.find(f".//{MEI}meterSig")
            attrs = sig.attrib if sig is not None else {
                "count": child.get("meter.count"),
                "unit": child.get("meter.unit"),
                "sym": child.get("meter.sym"),
            }
            info = {"count": attrs.get("count"), "unit": attrs.get("unit"), "sym": attrs.get("sym")}
            q = _meter_quarters_from_meter(info)
            if q is not None:
                meter_q = q
                meter_info = info
        elif child.tag == f"{MEI}measure":
            out.append((child, meter_q, dict(meter_info)))
        elif _local(child.tag) == "section":
            continue
    if not out:
        for measure in root.iter(f"{MEI}measure"):
            out.append((measure, meter_q, dict(meter_info)))
    return out


def _index_ties(root: ET.Element) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    starts: dict[str, list[str]] = {}
    ends: dict[str, list[str]] = {}
    for tie in root.iter(f"{MEI}tie"):
        sid = (tie.get("startid") or "").removeprefix("#")
        eid = (tie.get("endid") or "").removeprefix("#")
        if sid:
            starts.setdefault(sid, []).append(eid)
        if eid:
            ends.setdefault(eid, []).append(sid)
    return starts, ends


def _measure_ids_and_notes(root: ET.Element) -> tuple[dict[str, str], dict[str, set[str]]]:
    id_to_measure: dict[str, str] = {}
    notes_by_measure: dict[str, set[str]] = {}
    for measure in root.iter(f"{MEI}measure"):
        mid = measure.get(XML_ID) or ""
        ids = {el.get(XML_ID) for el in measure.iter() if el.get(XML_ID)}
        notes_by_measure[mid] = {i for i in ids if i}
        for xid in ids:
            if xid:
                id_to_measure[xid] = mid
        if mid:
            id_to_measure[mid] = mid
    return id_to_measure, notes_by_measure


def index_page_non_dsl_controls(root: ET.Element) -> dict[str, list[dict[str, Any]]]:
    """Map measure_id -> non-DSL controls that live in or point into that measure."""
    id_to_measure, _notes = _measure_ids_and_notes(root)
    parents = {child: parent for parent in root.iter() for child in parent}
    id_to_layer: dict[str, str] = {}
    for measure in root.iter(f"{MEI}measure"):
        for staff in measure.findall(f"{MEI}staff"):
            sn = staff.get("n") or ""
            if not sn:
                continue
            for layer in staff.findall(f"{MEI}layer"):
                ln = layer.get("n") or ""
                if not ln:
                    continue
                layer_key = f"{sn}.{ln}"
                for el in layer.iter():
                    xid = el.get(XML_ID)
                    if xid:
                        id_to_layer[xid] = layer_key

    def _layers_for_refs(refs: list[str]) -> list[str]:
        return sorted({id_to_layer[r] for r in refs if r in id_to_layer})

    def _enclosing_staff_layer(el: ET.Element) -> tuple[str, str]:
        sn = ""
        ln = ""
        cur: ET.Element | None = el
        while cur is not None:
            tag = _local(cur.tag)
            if tag == "layer" and not ln:
                ln = cur.get("n") or ""
            elif tag == "staff" and not sn:
                sn = cur.get("n") or ""
            elif tag == "measure":
                break
            cur = parents.get(cur)
        return sn, ln

    by_measure: dict[str, list[dict[str, Any]]] = {}

    def _add(mid: str, rec: dict[str, Any]) -> None:
        bucket = by_measure.setdefault(mid, [])
        key = (rec.get("tag"), rec.get("xml_id"), rec.get("startid"), rec.get("endid"))
        if any((item.get("tag"), item.get("xml_id"), item.get("startid"), item.get("endid")) == key for item in bucket):
            return
        bucket.append(rec)

    for tag in _NON_DSL_TAGS:
        for el in root.iter(f"{MEI}{tag}"):
            startid = (el.get("startid") or "").removeprefix("#")
            endid = (el.get("endid") or "").removeprefix("#")
            plist = el.get("plist") or ""
            refs = [
                tok for tok in (
                    startid,
                    endid,
                    *(t.removeprefix("#") for t in str(plist).split() if t),
                )
                if tok
            ]
            rec: dict[str, Any] = {
                "tag": tag,
                "xml_id": el.get(XML_ID, ""),
                "staff": el.get("staff") or "",
                "startid": startid,
                "endid": endid,
                "auto_preserved": bool(tag in _TSTAMP_PRESERVE_TAGS and el.get("tstamp") and not refs),
                "layers": _layers_for_refs(refs),
            }
            host_mid = None
            parent_measure = None
            # Resolve the host measure by ancestry so ID-less controls still index.
            cur = el
            while cur is not None:
                if _local(cur.tag) == "measure":
                    parent_measure = cur
                    break
                cur = parents.get(cur)
            if parent_measure is not None:
                host_mid = parent_measure.get(XML_ID) or None
            if host_mid:
                _add(host_mid, rec)
            for ref in refs:
                target_mid = id_to_measure.get(ref)
                if target_mid:
                    _add(target_mid, rec)
    for measure in root.iter(f"{MEI}measure"):
        mid = measure.get(XML_ID)
        if not mid:
            continue
        for tup in measure.iter(f"{MEI}tuplet"):
            vis = {attr: tup.get(attr) for attr in _TUPLET_VIS_ATTRS if tup.get(attr)}
            if vis:
                sn, ln = _enclosing_staff_layer(tup)
                _add(mid, {
                    "tag": "tuplet_visibility",
                    "xml_id": tup.get(XML_ID, ""),
                    "staff": sn,
                    "startid": "",
                    "endid": "",
                    "auto_preserved": False,
                    "layers": [f"{sn}.{ln}"] if (sn and ln) else [],
                })
        for tie in measure.findall(f"{MEI}tie"):
            if tie.get("curvedir"):
                startid = (tie.get("startid") or "").removeprefix("#")
                endid = (tie.get("endid") or "").removeprefix("#")
                refs = [r for r in (startid, endid) if r]
                rec = {
                    "tag": "tie_curvedir",
                    "xml_id": tie.get(XML_ID, ""),
                    "staff": tie.get("staff") or "",
                    "startid": startid,
                    "endid": endid,
                    "auto_preserved": False,
                    "layers": _layers_for_refs(refs),
                }
                _add(mid, rec)
                for ref in refs:
                    target_mid = id_to_measure.get(ref)
                    if target_mid:
                        _add(target_mid, rec)
    return by_measure


def _fermata_ids(measure: ET.Element, root: ET.Element | None = None) -> set[str]:
    ids: set[str] = set()
    sources = [measure]
    if root is not None:
        sources.append(root)
    for src in sources:
        for fermata in src.iter(f"{MEI}fermata"):
            sid = (fermata.get("startid") or "").removeprefix("#")
            if sid:
                ids.add(sid)
    return ids


def _flatten_events(
    container: ET.Element,
) -> list[tuple[ET.Element, tuple[int, int] | None, str, str | None]]:
    events: list[tuple[ET.Element, tuple[int, int] | None, str, str | None]] = []

    def walk(node: ET.Element, tuplet: tuple[int, int] | None, tuplet_id: str, container_staff: str | None) -> None:
        for child in node:
            tag = _local(child.tag)
            staff = child.get("staff") or container_staff
            if tag in {"clef", "custos", "sb", "pb", "barLine"}:
                if tag == "clef" and (child.get("shape") or child.get("sameas")):
                    events.append((child, tuplet, tuplet_id, staff))
                continue
            if tag == "tuplet":
                try:
                    ratio = (int(child.get("num") or 3), int(child.get("numbase") or 2))
                except ValueError:
                    ratio = (3, 2)
                walk(child, ratio, child.get(XML_ID) or f"tuplet-{len(events)}", staff)
                continue
            if tag in {"beam", "bTrem", "fTrem", "ligature"}:
                walk(child, tuplet, tuplet_id, staff)
                continue
            if tag in {"note", "chord", "rest", "mRest", "space", "mSpace"}:
                events.append((child, tuplet, tuplet_id, staff))

    walk(container, None, "", None)
    return events


def _note_event(
    note: ET.Element,
    *,
    home_staff: str,
    onset: Fraction,
    dur: str | None,
    dots: int,
    tuplet: tuple[int, int] | None,
    tuplet_id: str,
    tie_starts: dict[str, list[str]],
    tie_ends: dict[str, list[str]],
    container_staff: str | None = None,
    fermata_ids: set[str] | None = None,
    is_rest: bool = False,
    rest_kind: str | None = None,
) -> dict[str, Any]:
    nid = note.get(XML_ID, "")
    explicit = note.get("staff") or container_staff or ""
    visual = explicit or home_staff
    fermata = bool(
        (note.get("fermata") not in (None, "", "false"))
        or (nid and fermata_ids and nid in fermata_ids)
    )
    return {
        "visual_staff": str(visual),
        "staff_explicit": str(explicit),
        "home_staff": str(home_staff),
        "onset": onset,
        "pname": (note.get("pname") or "").lower() if not is_rest else "",
        "oct": note.get("oct") or "" if not is_rest else "",
        "accid": _written_accid(note) if not is_rest else "",
        "dur": dur or "",
        "dots": dots,
        "tuplet": tuplet,
        "tuplet_id": tuplet_id,
        "rest": rest_kind if is_rest else "",
        "tie_in": bool(nid and nid in tie_ends),
        "tie_out": bool(nid and nid in tie_starts),
        "tie_in_partners": list(tie_ends.get(nid, [])),
        "tie_out_partners": list(tie_starts.get(nid, [])),
        "clef": "",
        "fermata": fermata,
        "xml_id": nid,
    }


def extract_measure_events(
    measure: ET.Element,
    *,
    tie_starts: dict[str, list[str]],
    tie_ends: dict[str, list[str]],
    meter_q: Fraction | None,
    fermata_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    fermata_ids = fermata_ids if fermata_ids is not None else _fermata_ids(measure)
    for staff in measure.findall(f"{MEI}staff"):
        home = staff.get("n") or "?"
        for layer in staff.findall(f"{MEI}layer"):
            onset = Fraction(0)
            layer_events: list[dict[str, Any]] = []
            for el, tuplet, tuplet_id, container_staff in _flatten_events(layer):
                tag = _local(el.tag)
                if tag == "clef":
                    shape = el.get("shape") or ""
                    line = el.get("line") or ""
                    if shape and line:
                        layer_events.append({
                            "visual_staff": home,
                            "staff_explicit": "",
                            "home_staff": home,
                            "onset": onset,
                            "pname": "",
                            "oct": "",
                            "accid": "",
                            "dur": "",
                            "dots": 0,
                            "tuplet": None,
                            "tuplet_id": "",
                            "rest": "",
                            "tie_in": False,
                            "tie_out": False,
                            "tie_in_partners": [],
                            "tie_out_partners": [],
                            "clef": f"{shape}{line}",
                            "fermata": False,
                            "xml_id": el.get(XML_ID, ""),
                            "layer": layer.get("n") or "1",
                            "layer_final": False,
                        })
                    continue
                dur = el.get("dur")
                dots = _dots(el)
                if tag in {"mRest", "mSpace"}:
                    dq = meter_q if meter_q is not None else Fraction(0)
                    rest_kind = "mRest" if tag == "mRest" else "mSpace"
                    layer_events.append({
                        **_note_event(
                            el, home_staff=home, onset=onset, dur=dur, dots=dots, tuplet=tuplet,
                            tuplet_id=tuplet_id, tie_starts=tie_starts, tie_ends=tie_ends,
                            container_staff=container_staff, fermata_ids=fermata_ids,
                            is_rest=True, rest_kind=rest_kind,
                        ),
                        "layer": layer.get("n") or "1",
                    })
                    onset += dq
                    continue
                if tag in {"rest", "space"}:
                    dq = _dur_quarters(dur, dots, tuplet)
                    rest_kind = "rest" if tag == "rest" else "space"
                    layer_events.append({
                        **_note_event(
                            el, home_staff=home, onset=onset, dur=dur, dots=dots, tuplet=tuplet,
                            tuplet_id=tuplet_id, tie_starts=tie_starts, tie_ends=tie_ends,
                            container_staff=container_staff, fermata_ids=fermata_ids,
                            is_rest=True, rest_kind=rest_kind,
                        ),
                        "layer": layer.get("n") or "1",
                    })
                    onset += dq
                    continue
                if tag == "chord":
                    members = list(el.findall(f"{MEI}note"))
                    chord_staff = el.get("staff") or container_staff
                    chord_fermata = bool(
                        (el.get("fermata") not in (None, "", "false"))
                        or ((el.get(XML_ID) or "") in fermata_ids)
                    )
                    for note in members:
                        ev = _note_event(
                            note, home_staff=home, onset=onset, dur=dur or note.get("dur"),
                            dots=dots or _dots(note), tuplet=tuplet, tuplet_id=tuplet_id,
                            tie_starts=tie_starts, tie_ends=tie_ends,
                            container_staff=chord_staff, fermata_ids=fermata_ids,
                        )
                        ev["fermata"] = bool(ev.get("fermata") or chord_fermata)
                        ev["layer"] = layer.get("n") or "1"
                        ev["chord"] = True
                        layer_events.append(ev)
                    onset += _dur_quarters(dur, dots, tuplet)
                    continue
                layer_events.append({
                    **_note_event(
                        el, home_staff=home, onset=onset, dur=dur, dots=dots, tuplet=tuplet,
                        tuplet_id=tuplet_id, tie_starts=tie_starts, tie_ends=tie_ends,
                        container_staff=container_staff, fermata_ids=fermata_ids,
                    ),
                    "layer": layer.get("n") or "1",
                })
                onset += _dur_quarters(dur, dots, tuplet)
            timed = [ev for ev in layer_events if not ev.get("clef")]
            if timed:
                last_onset = timed[-1].get("onset")
                last_ids = {ev.get("xml_id") for ev in timed if ev.get("onset") == last_onset}
                for ev in layer_events:
                    ev["layer_final"] = (not ev.get("clef")) and ev.get("xml_id") in last_ids
            events.extend(layer_events)
    return events


def _tuplet_key(ev: dict[str, Any]) -> tuple:
    raw = ev.get("tuplet")
    return tuple(raw) if raw else ()


def _event_key(ev: dict[str, Any], *, drop_ties: bool = False) -> tuple:
    return (
        ev.get("visual_staff"),
        ev.get("home_staff"),
        str(ev.get("onset")),
        ev.get("pname"),
        ev.get("oct"),
        ev.get("accid"),
        ev.get("dur"),
        int(ev.get("dots") or 0),
        _tuplet_key(ev),
        ev.get("rest") or "",
        False if drop_ties else bool(ev.get("tie_in")),
        False if drop_ties else bool(ev.get("tie_out")),
        ev.get("clef") or "",
        bool(ev.get("fermata")),
    )


def _staff_multiset(events: list[dict[str, Any]], home: str) -> list[tuple]:
    keys = [
        (
            str(ev.get("onset")),
            ev.get("pname"), ev.get("oct"), ev.get("accid"), ev.get("dur"),
            int(ev.get("dots") or 0), ev.get("rest") or "",
            bool(ev.get("tie_in")), bool(ev.get("tie_out")), ev.get("clef") or "",
            ev.get("visual_staff"), _tuplet_key(ev), bool(ev.get("fermata")),
        )
        for ev in events if ev.get("home_staff") == home and not ev.get("clef")
    ]
    return sorted(keys)


def _canonical_token(ev: dict[str, Any]) -> str:
    if ev.get("clef"):
        return f"clef({ev['clef']})"
    ferm = "@fermata" if ev.get("fermata") else ""
    if ev.get("rest") == "mRest":
        return f"mRest{ferm}"
    if ev.get("rest") == "mSpace":
        return f"mSpace{ferm}"
    prefix = "~" if ev.get("tie_in") else ""
    suffix = "~" if ev.get("tie_out") else ""
    dots = "." * int(ev.get("dots") or 0)
    cs = ""
    if ev.get("visual_staff") and ev.get("visual_staff") != ev.get("home_staff"):
        cs = f"@s{ev['visual_staff']}"
    if ev.get("rest"):
        kind = "r" if ev.get("rest") == "rest" else "s"
        return f"{kind}:{ev.get('dur') or '?'}{dots}{cs}{ferm}"
    acc = _ACCID_DSL.get(ev.get("accid") or "", ev.get("accid") or "")
    return f"{prefix}{ev.get('pname')}{acc}{ev.get('oct')}:{ev.get('dur') or '?'}{dots}{suffix}{cs}{ferm}"


def _wrap_tuplet(tokens: list[str], sample: dict[str, Any]) -> str:
    ratio = sample.get("tuplet") or (3, 2)
    return f"tuplet({ratio[0]}:{ratio[1]})[" + " ".join(tokens) + "]"


def canonical_reading_from_events(
    events: list[dict[str, Any]],
    *,
    right: str | None,
    left: str | None,
    metcon: str | None,
) -> dict[str, Any]:
    staff_dsl: dict[str, list[str]] = {}
    by_staff_layer: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for ev in events:
        by_staff_layer.setdefault((str(ev.get("home_staff")), str(ev.get("layer") or "1")), []).append(ev)
    staffs = sorted({s for s, _ in by_staff_layer}, key=lambda s: int(s) if str(s).isdigit() else 99)
    for staff in staffs:
        layers = sorted({ly for s, ly in by_staff_layer if s == staff}, key=lambda n: int(n) if str(n).isdigit() else 99)
        staff_dsl[staff] = []
        for layer in layers:
            layer_events = by_staff_layer[(staff, layer)]
            tokens: list[str] = []
            i = 0
            while i < len(layer_events):
                ev = layer_events[i]
                tuplet_id = ev.get("tuplet_id") or ""
                group_tokens: list[str] = []
                group_sample = ev
                j = i
                while j < len(layer_events) and (layer_events[j].get("tuplet_id") or "") == tuplet_id:
                    cur = layer_events[j]
                    if cur.get("chord"):
                        chord_group = [cur]
                        k = j + 1
                        while (
                            k < len(layer_events)
                            and layer_events[k].get("chord")
                            and layer_events[k].get("onset") == cur.get("onset")
                            and (layer_events[k].get("tuplet_id") or "") == tuplet_id
                        ):
                            chord_group.append(layer_events[k])
                            k += 1
                        chord_group.sort(key=lambda e: (_PITCH_ORDER.get(e.get("pname") or "c", 9), int(e.get("oct") or 0), e.get("accid") or ""))
                        members = []
                        for item in chord_group:
                            prefix = "~" if item.get("tie_in") else ""
                            suffix = "~" if item.get("tie_out") else ""
                            acc = _ACCID_DSL.get(item.get("accid") or "", item.get("accid") or "")
                            members.append(f"{prefix}{item.get('pname')}{acc}{item.get('oct')}{suffix}")
                        dots = "." * int(cur.get("dots") or 0)
                        cs = ""
                        if cur.get("visual_staff") and cur.get("visual_staff") != cur.get("home_staff"):
                            cs = f"@s{cur['visual_staff']}"
                        ferm = "@fermata" if any(g.get("fermata") for g in chord_group) else ""
                        group_tokens.append(f"({' '.join(members)}):{cur.get('dur') or '?'}{dots}{cs}{ferm}")
                        j = k
                        continue
                    group_tokens.append(_canonical_token(cur))
                    j += 1
                if tuplet_id:
                    tokens.append(_wrap_tuplet(group_tokens, group_sample))
                else:
                    tokens.extend(group_tokens)
                i = j
            staff_dsl[staff].append(" ".join(tokens) if tokens else "mRest")
    return {
        "staff_dsl": staff_dsl,
        "right": right,
        "left": left,
        "metcon": metcon,
    }


def _external_tie(partners: list[str], measure_ids: set[str]) -> bool:
    if not partners:
        return False
    return any((not p) or p == "open" or p not in measure_ids for p in partners)


def _strip_page_edge_ties(
    events: list[dict[str, Any]],
    *,
    measure_ids: set[str],
    first: bool,
    last: bool,
) -> list[dict[str, Any]]:
    out = []
    for ev in events:
        item = dict(ev)
        if first and item.get("onset") == 0 and _external_tie(list(item.get("tie_in_partners") or []), measure_ids):
            item["tie_in"] = False
        if last and item.get("layer_final") and _external_tie(list(item.get("tie_out_partners") or []), measure_ids):
            item["tie_out"] = False
        out.append(item)
    return out


def _dispute_categories(s2: list[dict[str, Any]], s3: list[dict[str, Any]]) -> list[str]:
    cats: list[str] = []
    k2 = [_event_key(ev) for ev in s2]
    k3 = [_event_key(ev) for ev in s3]
    if sorted(k2) == sorted(k3):
        return cats
    pitches2 = sorted((e.get("pname"), e.get("oct"), str(e.get("onset")), e.get("home_staff")) for e in s2 if e.get("pname"))
    pitches3 = sorted((e.get("pname"), e.get("oct"), str(e.get("onset")), e.get("home_staff")) for e in s3 if e.get("pname"))
    oct2 = sorted((e.get("pname"), e.get("oct")) for e in s2 if e.get("pname"))
    oct3 = sorted((e.get("pname"), e.get("oct")) for e in s3 if e.get("pname"))
    if sorted((p, o) for p, o, *_ in pitches2) != sorted((p, o) for p, o, *_ in pitches3) and oct2 != oct3:
        if sorted(p for p, _o in oct2) != sorted(p for p, _o in oct3):
            cats.append("pitch")
        else:
            cats.append("octave")
    elif pitches2 != pitches3:
        cats.append("pitch")

    acc_staff2 = Counter((e.get("home_staff"), str(e.get("onset")), e.get("accid")) for e in s2 if e.get("accid"))
    acc_staff3 = Counter((e.get("home_staff"), str(e.get("onset")), e.get("accid")) for e in s3 if e.get("accid"))
    matched2 = {(e.get("home_staff"), str(e.get("onset")), e.get("pname"), e.get("oct")): e.get("accid") for e in s2 if e.get("pname")}
    matched3 = {(e.get("home_staff"), str(e.get("onset")), e.get("pname"), e.get("oct")): e.get("accid") for e in s3 if e.get("pname")}
    pitch_acc_diff = any(
        matched2[key] != matched3[key]
        for key in set(matched2) & set(matched3)
        if (matched2[key] or matched3[key])
    )
    if acc_staff2 != acc_staff3 or pitch_acc_diff:
        cats.append("accidental")

    rhy2 = sorted((str(e.get("onset")), e.get("dur"), e.get("dots"), _tuplet_key(e), e.get("rest"), e.get("home_staff")) for e in s2 if not e.get("clef"))
    rhy3 = sorted((str(e.get("onset")), e.get("dur"), e.get("dots"), _tuplet_key(e), e.get("rest"), e.get("home_staff")) for e in s3 if not e.get("clef"))
    if rhy2 != rhy3:
        cats.append("rhythm")
    # Compare tie flags independently of pitch identity so a pure pitch change is not a tie dispute.
    tie_flags2 = sorted(
        (str(e.get("onset")), bool(e.get("tie_in")), bool(e.get("tie_out")), e.get("home_staff"))
        for e in s2 if e.get("tie_in") or e.get("tie_out")
    )
    tie_flags3 = sorted(
        (str(e.get("onset")), bool(e.get("tie_in")), bool(e.get("tie_out")), e.get("home_staff"))
        for e in s3 if e.get("tie_in") or e.get("tie_out")
    )
    if tie_flags2 != tie_flags3:
        cats.append("tie")
    vis2 = Counter(
        (e.get("home_staff"), str(e.get("onset")), e.get("visual_staff"))
        for e in s2 if not e.get("clef") and e.get("visual_staff") != e.get("home_staff")
    )
    vis3 = Counter(
        (e.get("home_staff"), str(e.get("onset")), e.get("visual_staff"))
        for e in s3 if not e.get("clef") and e.get("visual_staff") != e.get("home_staff")
    )
    if vis2 != vis3:
        cats.append("cross_staff")
    clef2 = sorted((str(e.get("onset")), e.get("clef"), e.get("home_staff")) for e in s2 if e.get("clef"))
    clef3 = sorted((str(e.get("onset")), e.get("clef"), e.get("home_staff")) for e in s3 if e.get("clef"))
    if clef2 != clef3:
        cats.append("clef")
    ferm2 = sorted((e.get("home_staff"), str(e.get("onset"))) for e in s2 if e.get("fermata"))
    ferm3 = sorted((e.get("home_staff"), str(e.get("onset"))) for e in s3 if e.get("fermata"))
    if ferm2 != ferm3:
        cats.append("other")
    if not cats:
        cats.append("other")
    # Preserve first-seen order while dropping duplicates.
    ordered: list[str] = []
    for cat in cats:
        if cat not in ordered:
            ordered.append(cat)
    return ordered


def _layer_assignment_only(s2: list[dict[str, Any]], s3: list[dict[str, Any]]) -> bool:
    staffs = {e.get("home_staff") for e in s2} | {e.get("home_staff") for e in s3}
    if not staffs:
        return False
    for staff in staffs:
        if _staff_multiset(s2, str(staff)) != _staff_multiset(s3, str(staff)):
            return False
    layers2 = sorted((e.get("home_staff"), e.get("layer"), str(e.get("onset")), e.get("pname"), e.get("oct")) for e in s2)
    layers3 = sorted((e.get("home_staff"), e.get("layer"), str(e.get("onset")), e.get("pname"), e.get("oct")) for e in s3)
    return layers2 != layers3


def _norm_barline(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("", "single"):
        return None
    return text


def _norm_metcon(value: Any) -> str | None:
    if value is None or value is True:
        return None
    if value is False:
        return "false"
    text = str(value).strip().lower()
    if text in ("", "true"):
        return None
    return text


def _executable_reading(staff_dsl: Any, *, right: Any, left: Any, metcon: Any) -> dict[str, Any]:
    return {"staff_dsl": staff_dsl, "right": right, "left": left, "metcon": metcon}


def _finding(
    *,
    measure_id: str,
    measure_n: str,
    system: int,
    severity: str,
    category: str,
    description: str,
    stage2_reading: dict[str, Any] | None,
    stage3a_reading: dict[str, Any] | None,
    dispute_categories: list[str],
    controls: list[dict[str, str]],
    comparator_status: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec = {
        "measure_id": measure_id,
        "measure_n": measure_n,
        "system": system,
        "staff": "",
        "layer": "",
        "severity": severity,
        "category": category,
        "description": description,
        "suggested_dsl_or_fix": "",
        "stage2_reading": stage2_reading,
        "stage3a_reading": stage3a_reading,
        "dispute_categories": dispute_categories,
        "stage2_has_non_dsl_controls": bool(controls),
        "stage2_non_dsl_controls": controls,
    }
    if comparator_status:
        rec["comparator_status"] = comparator_status
    if extra:
        rec.update(extra)
    return rec


def compare_unit_readings(
    stage2_mei: Path,
    blind_measures: list[dict[str, Any]],
    *,
    stem: str,
    printed_page: int | None = None,
    bundles: list[dict[str, Any]] | None = None,
    page_edge_ties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root = ET.parse(stage2_mei).getroot()
    tie_starts, tie_ends = _index_ties(root)
    metered = _iter_page_meters(root)
    measures_by_id = {m.get(XML_ID): (m, meter_q, meter_info) for m, meter_q, meter_info in metered}
    ordered_ids = [m.get(XML_ID) for m, _q, _i in metered if m.get(XML_ID)]
    first_id = ordered_ids[0] if ordered_ids else None
    last_id = ordered_ids[-1] if ordered_ids else None
    page_controls = index_page_non_dsl_controls(root)
    page_ties = list(root.iter(f"{MEI}tie"))
    fermata_ids = _fermata_ids(root, root)

    bundle_meta: dict[str, dict[str, Any]] = {}
    if bundles:
        for bundle in bundles:
            sys_no = int(bundle.get("system") or 0)
            for item in bundle.get("measures") or []:
                bundle_meta[str(item.get("measure_id"))] = {
                    "system": sys_no,
                    "measure_n": str(item.get("measure_n") or ""),
                    "meter": item.get("meter") or {},
                    "right_barline": item.get("right_barline"),
                    "left_barline": item.get("left_barline"),
                    "metcon": item.get("metcon"),
                }

    blind_by_id: dict[str, dict[str, Any]] = {}
    duplicate_ids: list[str] = []
    for reading in blind_measures:
        mid = str(reading.get("measure_id") or "")
        if not mid:
            continue
        if mid in blind_by_id:
            duplicate_ids.append(mid)
            continue
        blind_by_id[mid] = reading

    findings: list[dict[str, Any]] = []
    exact = 0
    compared = 0

    expected_ids = list(bundle_meta) if bundle_meta else [mid for mid in measures_by_id if mid]
    for mid in expected_ids:
        compared += 1
        meta = bundle_meta.get(mid) or {}
        measure_pack = measures_by_id.get(mid)
        measure_n = str(meta.get("measure_n") or (measure_pack[0].get("n") if measure_pack else "") or "")
        system = int(meta.get("system") or 0)
        controls = page_controls.get(mid) or []
        reading = blind_by_id.get(mid)
        measure_ids = {el.get(XML_ID) for el in (measure_pack[0].iter() if measure_pack else []) if el.get(XML_ID)}
        s2_events = extract_measure_events(
            measure_pack[0], tie_starts=tie_starts, tie_ends=tie_ends, meter_q=measure_pack[1],
            fermata_ids=fermata_ids,
        ) if measure_pack else []
        s2_reading = canonical_reading_from_events(
            s2_events,
            right=(measure_pack[0].get("right") if measure_pack else None),
            left=(measure_pack[0].get("left") if measure_pack else None),
            metcon=(measure_pack[0].get("metcon") if measure_pack else None),
        ) if measure_pack else None
        s2_exec = _executable_reading(
            mei_measure_to_dsl(measure_pack[0], all_ties=page_ties, include_ids=False) if measure_pack else {},
            right=(measure_pack[0].get("right") if measure_pack else None),
            left=(measure_pack[0].get("left") if measure_pack else None),
            metcon=(measure_pack[0].get("metcon") if measure_pack else None),
        ) if measure_pack else None

        if mid in duplicate_ids:
            findings.append(_finding(
                measure_id=mid, measure_n=measure_n, system=system, severity="major", category="other",
                description=f"Stage 3a reported duplicate readings for measure {mid}",
                stage2_reading=s2_reading, stage3a_reading=None, dispute_categories=["other"],
                controls=controls, comparator_status="duplicate_reading",
                extra={"stage2_executable_reading": s2_exec, "stage3a_executable_reading": None},
            ))

        if reading is None:
            findings.append(_finding(
                measure_id=mid, measure_n=measure_n, system=system, severity="major", category="other",
                description=f"Stage 3a omitted a reading for measure {mid}",
                stage2_reading=s2_reading, stage3a_reading=None, dispute_categories=["other"],
                controls=controls, comparator_status="missing_reading",
                extra={"stage2_executable_reading": s2_exec, "stage3a_executable_reading": None},
            ))
            continue

        staff_dsl = reading.get("staff_dsl") or {}
        meter_q = None
        if measure_pack:
            meter_q = measure_pack[1]
        elif meta.get("meter"):
            meter_q = _meter_quarters_from_meter(meta.get("meter"))
        try:
            compiled: CompileResult = compile_measure_dsl(
                staff_dsl,
                measure_id=mid,
                measure_n=str(reading.get("measure_n") or measure_n or "0"),
                right=reading.get("right_barline"),
                left=reading.get("left_barline"),
                meter_quarters=meter_q,
            )
        except (DSLSyntaxError, ValueError, TypeError, KeyError) as exc:
            findings.append(_finding(
                measure_id=mid, measure_n=measure_n, system=system, severity="major", category="other",
                description=f"Stage 3a DSL failed to compile: {exc}",
                stage2_reading=s2_reading,
                stage3a_reading={"staff_dsl": staff_dsl, "error": str(exc)},
                dispute_categories=["other"],
                controls=controls,
                comparator_status="parse_error",
                extra={
                    "raw_stage3a_dsl": staff_dsl,
                    "stage2_executable_reading": s2_exec,
                    "stage3a_executable_reading": None,
                },
            ))
            continue

        if reading.get("metcon") in ("true", "false"):
            compiled.measure.set("metcon", reading["metcon"])
        metcon = compiled.measure.get("metcon") or reading.get("metcon")
        duration_bad = False
        if meter_q is not None and str(metcon or "").lower() != "false":
            for (_staff, _layer), dur in compiled.layer_durations.items():
                if dur is not None and dur != meter_q:
                    duration_bad = True
                    break
        c_starts, c_ends = _index_ties(compiled.measure)
        for item in compiled.open_ties_in:
            nid = item.get("note_id")
            if nid:
                c_ends.setdefault(nid, []).append("open")
        for item in compiled.open_ties_out:
            nid = item.get("note_id")
            if nid:
                c_starts.setdefault(nid, []).append("open")
        s3_fermata = _fermata_ids(compiled.measure)
        s3_events = extract_measure_events(
            compiled.measure, tie_starts=c_starts, tie_ends=c_ends, meter_q=meter_q, fermata_ids=s3_fermata,
        )
        s3_reading = canonical_reading_from_events(
            s3_events,
            right=compiled.measure.get("right") or reading.get("right_barline"),
            left=compiled.measure.get("left") or reading.get("left_barline"),
            metcon=metcon,
        )
        s3_exec = _executable_reading(
            staff_dsl,
            right=reading.get("right_barline"),
            left=reading.get("left_barline"),
            metcon=reading.get("metcon"),
        )
        extra_exec = {
            "stage2_executable_reading": s2_exec,
            "stage3a_executable_reading": s3_exec,
        }

        s2c = _strip_page_edge_ties(
            s2_events, measure_ids=measure_ids, first=mid == first_id, last=mid == last_id,
        )
        compiled_ids = {el.get(XML_ID) for el in compiled.measure.iter() if el.get(XML_ID)}
        s3c = _strip_page_edge_ties(
            s3_events, measure_ids=compiled_ids, first=mid == first_id, last=mid == last_id,
        )
        barline_diff = (
            _norm_barline((s2_reading or {}).get("right")) != _norm_barline(s3_reading.get("right"))
            or _norm_barline((s2_reading or {}).get("left")) != _norm_barline(s3_reading.get("left"))
            or _norm_metcon((s2_reading or {}).get("metcon")) != _norm_metcon(s3_reading.get("metcon"))
        )
        keys_equal = sorted(_event_key(e) for e in s2c) == sorted(_event_key(e) for e in s3c)
        cats = [] if keys_equal and not barline_diff and not duration_bad else _dispute_categories(s2c, s3c)
        if barline_diff:
            cats.append("barline")
        if duration_bad and "rhythm" not in cats:
            cats.append("rhythm")

        if keys_equal and not barline_diff and not duration_bad:
            if _layer_assignment_only(s2c, s3c):
                findings.append(_finding(
                    measure_id=mid, measure_n=measure_n, system=system, severity="minor", category="voice_layer",
                    description="Same pitches/rhythms with swapped voice-layer assignment",
                    stage2_reading=s2_reading, stage3a_reading=s3_reading,
                    dispute_categories=["voice_layer"], controls=controls, extra=extra_exec,
                ))
            else:
                exact += 1
            continue

        if _layer_assignment_only(s2c, s3c) and not cats:
            cats = ["voice_layer"]
        sev = "minor" if cats == ["voice_layer"] else "major"
        status = "duration_mismatch" if duration_bad else None
        desc = (
            "Stage 3a layer durations do not match the active meter"
            if duration_bad and cats == ["rhythm"]
            else "Blind Stage 3a reading differs from Stage 2 MEI"
        )
        if duration_bad and cats != ["rhythm"]:
            desc = "Stage 3a reading differs from Stage 2 MEI and layer durations do not match the active meter"
        findings.append(_finding(
            measure_id=mid,
            measure_n=str(reading.get("measure_n") or measure_n),
            system=int(reading.get("system") or system),
            severity=sev,
            category=cats[0] if cats else "other",
            description=desc,
            stage2_reading=s2_reading,
            stage3a_reading=s3_reading,
            dispute_categories=cats or ["other"],
            controls=controls,
            comparator_status=status,
            extra=extra_exec,
        ))

    disputed = len(findings)
    return {
        "bsb_stem": stem,
        "page": printed_page,
        "measures_compared": compared,
        "exact_matches": exact,
        "disputed_measures": disputed,
        "page_edge_ties": page_edge_ties or {},
        "findings": findings,
    }


def _load_blind_payload(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("slices"), list):
        return raw["slices"]
    raise ValueError(f"Unsupported blind readings JSON shape in {path}")


def _union_preserve(existing: list[Any], incoming: list[Any]) -> list[Any]:
    out = list(existing)
    for item in incoming:
        if item not in out:
            out.append(item)
    return out


def _merge_unit_slices(slices: list[dict[str, Any]]) -> dict[str, Any]:
    measures: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    duplicates: list[str] = []
    edge = {"m1_incoming": [], "last_bar_outgoing": []}
    page = None
    stem = ""
    for sl in slices:
        stem = str(sl.get("bsb_stem") or sl.get("unit_id") or stem)
        if page is None:
            page = sl.get("page")
        sl_edge = sl.get("page_edge_ties") or {}
        edge["m1_incoming"] = _union_preserve(edge["m1_incoming"], list(sl_edge.get("m1_incoming") or []))
        edge["last_bar_outgoing"] = _union_preserve(edge["last_bar_outgoing"], list(sl_edge.get("last_bar_outgoing") or []))
        for measure in sl.get("measures") or []:
            mid = str(measure.get("measure_id") or "")
            if mid and mid in seen:
                duplicates.append(mid)
                continue
            if mid:
                seen[mid] = len(measures)
            measures.append(measure)
    return {
        "bsb_stem": stem,
        "page": page,
        "measures": measures,
        "page_edge_ties": edge,
        "duplicate_ids": duplicates,
    }


def compare_readings_files(
    *,
    stage2_dir: Path,
    stage3_dir: Path,
    readings_path: Path | None = None,
    out_path: Path | None = None,
    stem: str | None = None,
) -> dict[str, Any]:
    readings_path = readings_path or (stage3_dir / "stage3_blind_readings.json")
    slices_in = _load_blind_payload(readings_path)
    grouped: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for sl in slices_in:
        unit = str(stem or sl.get("bsb_stem") or sl.get("unit_id") or "")
        if unit not in grouped:
            grouped[unit] = []
            order.append(unit)
        grouped[unit].append(sl)

    out_slices: list[dict[str, Any]] = []
    page_edge: dict[str, Any] = {}
    total_compared = total_exact = total_disputed = 0
    for unit in order:
        merged = _merge_unit_slices(grouped[unit])
        mei = stage2_dir / f"{unit}_stage2.mei"
        if not mei.is_file():
            raise FileNotFoundError(f"Missing Stage 2 MEI for {unit}: {mei}")
        bundles = None
        report = stage2_dir / f"{unit}_stage2_report.json"
        if report.is_file():
            rep = json.loads(report.read_text(encoding="utf-8"))
            bundles_json = (rep.get("final_summary") or {}).get("bundles_json")
            if bundles_json and Path(bundles_json).is_file():
                bundles = json.loads(Path(bundles_json).read_text(encoding="utf-8"))
            elif (stage2_dir / Path(str(bundles_json)).name).is_file() if bundles_json else False:
                bundles = json.loads((stage2_dir / Path(str(bundles_json)).name).read_text(encoding="utf-8"))
        sl_edge = merged.get("page_edge_ties") or {}
        page_edge[unit] = sl_edge
        compared = compare_unit_readings(
            mei,
            list(merged.get("measures") or []),
            stem=unit,
            printed_page=merged.get("page"),
            bundles=bundles,
            page_edge_ties=sl_edge,
        )
        if merged.get("duplicate_ids"):
            for mid in merged["duplicate_ids"]:
                if not any(f.get("measure_id") == mid and f.get("comparator_status") == "duplicate_reading" for f in compared["findings"]):
                    compared["findings"].append(_finding(
                        measure_id=mid, measure_n="", system=0, severity="major", category="other",
                        description=f"Stage 3a reported duplicate readings for measure {mid}",
                        stage2_reading=None, stage3a_reading=None, dispute_categories=["other"],
                        controls=[], comparator_status="duplicate_reading",
                    ))
                    compared["disputed_measures"] = len(compared["findings"])
        total_compared += int(compared["measures_compared"])
        total_exact += int(compared["exact_matches"])
        total_disputed += int(compared["disputed_measures"])
        out_slices.append(compared)

    payload = {
        "mode": "blind_comparison",
        "summary": {
            "measures_compared": total_compared,
            "exact_matches": total_exact,
            "disputed_measures": total_disputed,
            "slice_count": len(out_slices),
        },
        "page_edge_ties": page_edge,
        "slices": out_slices,
    }
    dest = out_path or (stage3_dir / "stage3_comparison_findings.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(dest, payload)
    return payload


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--stage2-dir", type=Path, required=True)
    ap.add_argument("--stage3-dir", type=Path, required=True)
    ap.add_argument("--readings", type=Path, default=None)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--stem", default=None)
    args = ap.parse_args()
    payload = compare_readings_files(
        stage2_dir=args.stage2_dir,
        stage3_dir=args.stage3_dir,
        readings_path=args.readings,
        out_path=args.out,
        stem=args.stem,
    )
    print(json.dumps(payload["summary"], indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
