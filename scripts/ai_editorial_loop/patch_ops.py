"""Transactional typed JSON patch operations for MEI 5.1 editorial repair.

Preserves existing @xml:id and @facs pointers whenever possible, and integrates
seamlessly with the compact per-voice DSL compiler for scrambled/dropped bars.
"""
from __future__ import annotations

import copy
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path
from statistics import fmean
from typing import Any

from edition_pipeline.cross_page_ties import (
    _effective_staff as _cpt_effective_staff,
    _flatten_layer_events as _cpt_flatten_layer_events,
    _match_note_pairs,
    _require_temporal_edge,
    emit_cross_page_tie_elements,
    existing_tie_pairs,
)
from .dsl import (
    ACCID_TO_MEI,
    MEI,
    MEI_NS,
    VALID_DURS,
    XML_ID,
    DSLSyntaxError,
    _IdAllocator,
    compile_layer_dsl,
    compile_measure_dsl,
    sync_staff_midbar_clefs,
    validate_staff_key,
)
from .op_registry import CONSERVATION_CATEGORIES, OpValidationError, validate_ops

VALID_CLEF_SHAPES = {"G", "F", "C"}
VALID_CLEF_LINES = {"1", "2", "3", "4", "5"}
VALID_PNAMES = {"a", "b", "c", "d", "e", "f", "g"}
VALID_BARLINES = {
    "single", "dbl", "end", "rptstart", "rptend", "rptboth", "invis", "dashed", "dotted", None, ""
}
MOVABLE_LAYER_EVENTS = {"note", "chord", "rest", "space", "beam", "tuplet", "clef"}


class PatchError(ValueError):
    """Raised when a typed patch operation is invalid or references a missing target."""


def _require_staff_n(value: Any, *, op: str, allow_missing: bool = False) -> str | None:
    """Validate a patch-op ``staff_n`` as a canonical positive ASCII integer string."""
    if value is None or value == "":
        if allow_missing:
            return None
        raise PatchError(f"{op}: staff_n is required")
    try:
        return validate_staff_key(value)
    except DSLSyntaxError as exc:
        raise PatchError(f"{op}: invalid staff_n {value!r}") from exc


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _build_indexes(root: ET.Element) -> tuple[dict[str, ET.Element], dict[ET.Element, ET.Element], set[str]]:
    by_id: dict[str, ET.Element] = {}
    parents: dict[ET.Element, ET.Element] = {}
    used_ids: set[str] = set()
    for el in root.iter():
        xid = el.get(XML_ID)
        if xid:
            by_id[xid] = el
            used_ids.add(xid)
        for ch in el:
            parents[ch] = el
    return by_id, parents, used_ids


def _enclosing(el: ET.Element, parents: dict[ET.Element, ET.Element], tag_name: str) -> ET.Element | None:
    cur: ET.Element | None = el
    while cur is not None:
        if _local(cur.tag) == tag_name:
            return cur
        cur = parents.get(cur)
    return None


def _collect_subtree_ids(el: ET.Element) -> set[str]:
    return {node.get(XML_ID) for node in el.iter() if node.get(XML_ID)}


def _cleanup_empty_containers(
    start_parent: ET.Element | None,
    parents: dict[ET.Element, ET.Element],
) -> set[str]:
    """Remove now-empty <beam>, <chord>, or <tuplet> containers upward and return their IDs."""
    removed_ids: set[str] = set()
    cur = start_parent
    while cur is not None and _local(cur.tag) in ("beam", "chord", "tuplet") and len(cur) == 0:
        gp = parents.get(cur)
        if gp is None:
            break
        removed_ids.update(_collect_subtree_ids(cur))
        gp.remove(cur)
        cur = gp
    return removed_ids


_DANGLING_CONTROL_TAGS = frozenset({
    "tie", "slur", "fermata", "beamSpan", "fing", "arpeg", "dynam", "dir", "harm",
    "tempo", "repeatMark", "ornam", "trill", "mordent", "turn",
})
_TSTAMP_PRESERVE_TAGS = frozenset({"dir", "dynam", "tempo", "harm", "repeatMark"})
_IDREF_ATTRS = ("startid", "endid", "plist", "synch", "sameas")
_TUPLET_VIS_ATTRS = ("bracket.visible", "num.visible", "num.place", "bracket.place", "num.format")


def _idref_tokens(el: ET.Element) -> set[str]:
    tokens: set[str] = set()
    for attr in _IDREF_ATTRS:
        raw = el.get(attr)
        if not raw:
            continue
        for tok in str(raw).split():
            xid = tok.removeprefix("#")
            if xid:
                tokens.add(xid)
    return tokens


def _cleanup_dangling_controls(root: ET.Element, removed_ids: set[str]) -> int:
    """Remove musical controls whose startid/endid/plist pointed to removed IDs."""
    if not removed_ids:
        return 0
    removed = 0
    for parent in root.iter():
        to_drop: list[ET.Element] = []
        for ch in parent:
            tag = _local(ch.tag)
            if tag in _DANGLING_CONTROL_TAGS and (_idref_tokens(ch) & removed_ids):
                to_drop.append(ch)
        for ch in to_drop:
            parent.remove(ch)
            removed += 1
    return removed


def _ensure_staff(measure: ET.Element, staff_n: str, alloc: _IdAllocator) -> ET.Element:
    for st in measure.findall(f"{MEI}staff"):
        if st.get("n") == str(staff_n):
            return st
    st = ET.Element(f"{MEI}staff", {XML_ID: alloc.next_id("st"), "n": str(staff_n)})
    # Insert before control elements (after existing staffs in numeric order).
    insert_at = 0
    for idx, ch in enumerate(measure):
        if _local(ch.tag) == "staff":
            n_val = ch.get("n") or "0"
            if n_val.isdigit() and str(staff_n).isdigit() and int(n_val) < int(staff_n):
                insert_at = idx + 1
            elif n_val.isdigit() and str(staff_n).isdigit() and int(n_val) > int(staff_n):
                break
            else:
                insert_at = idx + 1
        else:
            break
    measure.insert(insert_at, st)
    return st


def _ensure_layer(staff: ET.Element, layer_n: str, alloc: _IdAllocator) -> ET.Element:
    for ly in staff.findall(f"{MEI}layer"):
        if ly.get("n") == str(layer_n):
            return ly
    ly = ET.Element(f"{MEI}layer", {XML_ID: alloc.next_id("ly"), "n": str(layer_n)})
    insert_at = len(staff)
    for idx, ch in enumerate(staff):
        if _local(ch.tag) == "layer":
            n_val = ch.get("n") or "0"
            if n_val.isdigit() and str(layer_n).isdigit() and int(n_val) > int(layer_n):
                insert_at = idx
                break
    staff.insert(insert_at, ly)
    return ly


def _normalize_accid(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    if value in ("s", "f", "n", "ss", "ff"):
        return value
    if value in ACCID_TO_MEI:
        return ACCID_TO_MEI[value]
    raise PatchError(f"Invalid accidental value: {value!r}")


def _set_note_accid(note: ET.Element, accid_val: str | None, alloc: _IdAllocator, *, accid_ges: str | None = ...) -> None:
    """Set or clear written accidental cleanly without duplicating attribute + child <accid>."""
    norm = _normalize_accid(accid_val)
    note.attrib.pop("accid", None)
    children = [ch for ch in note if _local(ch.tag) == "accid"]
    if norm is None:
        for ch in children:
            ch.attrib.pop("accid", None)
            if not ch.get("accid.ges"):
                note.remove(ch)
    else:
        if children:
            children[0].set("accid", norm)
            children[0].attrib.pop("accid.ges", None)
            for extra in children[1:]:
                note.remove(extra)
        else:
            ET.SubElement(note, f"{MEI}accid", {XML_ID: alloc.next_id("a"), "accid": norm})
        note.attrib.pop("accid.ges", None)

    if accid_ges is not ...:
        ges_norm = _normalize_accid(accid_ges)
        note.attrib.pop("accid.ges", None)
        children = [ch for ch in note if _local(ch.tag) == "accid"]
        if ges_norm is None:
            for ch in children:
                ch.attrib.pop("accid.ges", None)
                if not ch.get("accid"):
                    note.remove(ch)
        else:
            if children:
                children[0].set("accid.ges", ges_norm)
            else:
                note.set("accid.ges", ges_norm)


def _insert_into_layer(
    layer: ET.Element,
    element: ET.Element,
    *,
    before_id: str | None = None,
    after_id: str | None = None,
    position: str = "end",
    by_id: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
) -> None:
    if before_id:
        ref = by_id.get(before_id)
        if ref is None:
            raise PatchError(f"before_id {before_id!r} not found")
        parent = parents.get(ref)
        if parent is None:
            raise PatchError(f"before_id {before_id!r} has no parent")
        idx = list(parent).index(ref)
        parent.insert(idx, element)
        return
    if after_id:
        ref = by_id.get(after_id)
        if ref is None:
            raise PatchError(f"after_id {after_id!r} not found")
        parent = parents.get(ref)
        if parent is None:
            raise PatchError(f"after_id {after_id!r} has no parent")
        idx = list(parent).index(ref)
        parent.insert(idx + 1, element)
        return
    if position == "start":
        layer.insert(0, element)
    else:
        layer.append(element)


def _apply_one_op(root: ET.Element, op_spec: dict[str, Any], op_idx: int) -> dict[str, Any]:
    if not isinstance(op_spec, dict) or not op_spec.get("op"):
        raise PatchError(f"Op #{op_idx} must be a dict with an 'op' field.")
    op = str(op_spec["op"])
    by_id, parents, used_ids = _build_indexes(root)
    alloc = _IdAllocator(f"ed{op_idx}", used_ids)

    if op == "set_pitch":
        nid = op_spec.get("note_id")
        note = by_id.get(str(nid))
        if note is None or _local(note.tag) != "note":
            raise PatchError(f"set_pitch: note_id {nid!r} not found")
        pname = str(op_spec.get("pname", "")).lower()
        if pname not in VALID_PNAMES:
            raise PatchError(f"set_pitch: invalid pname {pname!r}")
        oct_val = op_spec.get("oct")
        if oct_val is None or not re.fullmatch(r"[0-8]", str(oct_val)):
            raise PatchError(f"set_pitch: invalid oct {oct_val!r}")
        note.set("pname", pname)
        note.set("oct", str(oct_val))
        if "accid" in op_spec:
            _set_note_accid(note, op_spec["accid"], alloc)
        return {"op": op, "note_id": nid, "pname": pname, "oct": str(oct_val)}

    if op == "set_dur":
        eid = op_spec.get("event_id") or op_spec.get("note_id")
        el = by_id.get(str(eid))
        if el is None or _local(el.tag) not in ("note", "chord", "rest", "space"):
            raise PatchError(f"set_dur: timed event {eid!r} not found")
        dur = str(op_spec.get("dur", ""))
        if dur not in VALID_DURS:
            raise PatchError(f"set_dur: invalid dur {dur!r}")
        el.set("dur", dur)
        el.attrib.pop("dur.ppq", None)
        if "dots" in op_spec:
            dots = op_spec["dots"]
            if dots in (None, 0, "0", ""):
                el.attrib.pop("dots", None)
            elif str(dots) in ("1", "2"):
                el.set("dots", str(dots))
            else:
                raise PatchError(f"set_dur: invalid dots {dots!r}")
        return {"op": op, "event_id": eid, "dur": dur}

    if op == "set_accid":
        nid = op_spec.get("note_id")
        note = by_id.get(str(nid))
        if note is None or _local(note.tag) != "note":
            raise PatchError(f"set_accid: note_id {nid!r} not found")
        if "accid_ges" in op_spec:
            _set_note_accid(note, op_spec.get("accid"), alloc, accid_ges=op_spec.get("accid_ges"))
        else:
            _set_note_accid(note, op_spec.get("accid"), alloc)
        return {"op": op, "note_id": nid, "accid": op_spec.get("accid")}

    if op == "add_tie":
        sid = str(op_spec.get("startid", "")).removeprefix("#")
        eid = str(op_spec.get("endid", "")).removeprefix("#")
        start_el = by_id.get(sid)
        end_el = by_id.get(eid)
        if start_el is None or end_el is None:
            raise PatchError(f"add_tie: startid={sid!r} or endid={eid!r} not found")
        incoming_curvedir = op_spec.get("curvedir")
        for existing in root.iter(f"{MEI}tie"):
            if (existing.get("startid") or "").removeprefix("#") == sid and (existing.get("endid") or "").removeprefix("#") == eid:
                existing_cd = existing.get("curvedir")
                if incoming_curvedir in (None, "") or incoming_curvedir == existing_cd:
                    return {"op": op, "tie_id": existing.get(XML_ID, ""), "duplicate": True}
                if not existing_cd:
                    existing.set("curvedir", str(incoming_curvedir))
                    return {"op": op, "tie_id": existing.get(XML_ID, ""), "curvedir_updated": True}
                raise PatchError(
                    f"add_tie: existing tie {existing.get(XML_ID)!r} already has curvedir={existing_cd!r}; "
                    f"use set_curvedir to change it to {incoming_curvedir!r}"
                )
        mid = op_spec.get("measure_id")
        measure = by_id.get(str(mid)) if mid else _enclosing(start_el, parents, "measure")
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"add_tie: enclosing measure not found for {sid!r}")
        tid = alloc.next_id("tie")
        attrs = {XML_ID: tid, "startid": f"#{sid}", "endid": f"#{eid}"}
        if incoming_curvedir in ("above", "below"):
            attrs["curvedir"] = str(incoming_curvedir)
        ET.SubElement(measure, f"{MEI}tie", attrs)
        return {"op": op, "tie_id": tid, "startid": sid, "endid": eid}

    if op == "remove_tie":
        tid = op_spec.get("tie_id")
        if tid:
            tie = by_id.get(str(tid))
            if tie is None or _local(tie.tag) != "tie":
                raise PatchError(f"remove_tie: tie_id {tid!r} not found")
            parent = parents[tie]
            parent.remove(tie)
            return {"op": op, "removed": [tid]}
        sid = str(op_spec.get("startid", "")).removeprefix("#")
        eid = str(op_spec.get("endid", "")).removeprefix("#")
        if not sid or not eid:
            raise PatchError("remove_tie requires tie_id or both startid and endid")
        removed_ids: list[str] = []
        for parent in root.iter():
            for ch in list(parent):
                if _local(ch.tag) == "tie":
                    if (ch.get("startid") or "").removeprefix("#") == sid and (ch.get("endid") or "").removeprefix("#") == eid:
                        removed_ids.append(ch.get(XML_ID, ""))
                        parent.remove(ch)
        if not removed_ids:
            raise PatchError(f"remove_tie: no tie found from {sid!r} to {eid!r}")
        return {"op": op, "removed": removed_ids}

    if op == "add_slur":
        sid = str(op_spec.get("startid", "")).removeprefix("#")
        eid = str(op_spec.get("endid", "")).removeprefix("#")
        start_el = by_id.get(sid)
        end_el = by_id.get(eid)
        if start_el is None or end_el is None:
            raise PatchError(f"add_slur: startid={sid!r} or endid={eid!r} not found")
        for existing in root.iter(f"{MEI}slur"):
            if (existing.get("startid") or "").removeprefix("#") == sid and (existing.get("endid") or "").removeprefix("#") == eid:
                return {"op": op, "slur_id": existing.get(XML_ID, ""), "duplicate": True}
        mid = op_spec.get("measure_id")
        measure = by_id.get(str(mid)) if mid else _enclosing(start_el, parents, "measure")
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"add_slur: enclosing measure not found for {sid!r}")
        slur_id = alloc.next_id("slur")
        attrs = {XML_ID: slur_id, "startid": f"#{sid}", "endid": f"#{eid}"}
        if op_spec.get("staff_n") is not None:
            attrs["staff"] = _require_staff_n(op_spec.get("staff_n"), op="add_slur")
        curvedir = op_spec.get("curvedir")
        if curvedir is not None:
            if curvedir not in ("above", "below"):
                raise PatchError(f"add_slur: invalid curvedir {curvedir!r}")
            attrs["curvedir"] = curvedir
        ET.SubElement(measure, f"{MEI}slur", attrs)
        return {"op": op, "slur_id": slur_id, "startid": sid, "endid": eid}

    if op == "remove_slur":
        slur_id = op_spec.get("slur_id")
        if not slur_id:
            raise PatchError("remove_slur requires slur_id")
        slur = by_id.get(str(slur_id))
        if slur is None or _local(slur.tag) != "slur":
            raise PatchError(f"remove_slur: slur_id {slur_id!r} not found")
        parents[slur].remove(slur)
        return {"op": op, "removed": [str(slur_id)]}

    if op == "add_dir":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"add_dir: measure_id {mid!r} not found")
        text_val = str(op_spec.get("text", "")).strip()
        if not text_val:
            raise PatchError("add_dir requires non-empty text")
        did = alloc.next_id("dir")
        attrs = {
            XML_ID: did,
            "staff": _require_staff_n(op_spec.get("staff_n", "1"), op="add_dir"),
            "place": str(op_spec.get("place", "above")),
            "tstamp": str(op_spec.get("tstamp", "1")),
        }
        dir_el = ET.SubElement(measure, f"{MEI}dir", attrs)
        dir_el.text = text_val
        return {"op": op, "dir_id": did, "measure_id": mid, "text": text_val}

    if op == "insert_breve_rest":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"insert_breve_rest: measure_id {mid!r} not found")
        staff_n = str(op_spec.get("staff_n", "1"))
        layer_n = str(op_spec.get("layer_n", "1"))
        staff = _ensure_staff(measure, staff_n, alloc)
        layer = _ensure_layer(staff, layer_n, alloc)
        rid = alloc.next_id("rbreve")
        rest = ET.Element(f"{MEI}rest", {XML_ID: rid, "dur": "breve"})
        _insert_into_layer(
            layer,
            rest,
            before_id=op_spec.get("before_id"),
            after_id=op_spec.get("after_id"),
            position=str(op_spec.get("position", "start")),
            by_id=by_id,
            parents=parents,
        )
        return {"op": op, "rest_id": rid, "measure_id": mid, "staff_n": staff_n, "layer_n": layer_n}

    if op == "remove_space":
        sp_id = op_spec.get("space_id")
        if sp_id:
            el = by_id.get(str(sp_id))
            if el is None or _local(el.tag) not in ("space", "mSpace"):
                raise PatchError(f"remove_space: space_id {sp_id!r} not found")
            parent = parents.get(el)
            if parent is None:
                raise PatchError(f"remove_space: space_id {sp_id!r} has no parent")
            removed_ids = _collect_subtree_ids(el)
            parent.remove(el)
            removed_ids.update(_cleanup_empty_containers(parent, parents))
            _cleanup_dangling_controls(root, removed_ids)
            return {"op": op, "removed": [sp_id]}
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError("remove_space requires space_id or measure_id")
        staff_filter = str(op_spec["staff_n"]) if op_spec.get("staff_n") is not None else None
        layer_filter = str(op_spec["layer_n"]) if op_spec.get("layer_n") is not None else None
        removed: list[str] = []
        removed_ids: set[str] = set()
        for st in measure.findall(f"{MEI}staff"):
            if staff_filter and st.get("n") != staff_filter:
                continue
            for ly in st.findall(f"{MEI}layer"):
                if layer_filter and ly.get("n") != layer_filter:
                    continue
                for parent in [ly, *ly.iter()]:
                    for ch in list(parent):
                        if _local(ch.tag) in ("space", "mSpace"):
                            removed.append(ch.get(XML_ID, ""))
                            removed_ids.update(_collect_subtree_ids(ch))
                            parent.remove(ch)
                            removed_ids.update(_cleanup_empty_containers(parent, parents))
        _cleanup_dangling_controls(root, removed_ids)
        return {"op": op, "removed": removed}

    if op == "replace_with_mrest":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"replace_with_mrest: measure_id {mid!r} not found")
        staff_n = _require_staff_n(op_spec.get("staff_n"), op="replace_with_mrest")
        staff = _ensure_staff(measure, staff_n, alloc)
        removed_ids = _collect_subtree_ids(staff) - ({staff.get(XML_ID)} if staff.get(XML_ID) else set())
        for ch in list(staff):
            staff.remove(ch)
        ly = ET.SubElement(staff, f"{MEI}layer", {XML_ID: alloc.next_id("ly"), "n": "1"})
        mr_id = alloc.next_id("mrest")
        ET.SubElement(ly, f"{MEI}mRest", {XML_ID: mr_id})
        _cleanup_dangling_controls(root, removed_ids)
        if measure.get("type") == "omr-placeholder":
            measure.attrib.pop("type")
        return {"op": op, "measure_id": mid, "staff_n": staff_n, "mrest_id": mr_id}

    if op == "set_clef":
        shape = str(op_spec.get("shape", "")).upper()
        line = str(op_spec.get("line", ""))
        staff_n = str(op_spec.get("staff_n", ""))
        if shape not in VALID_CLEF_SHAPES or line not in VALID_CLEF_LINES or not staff_n:
            raise PatchError(f"set_clef: invalid shape={shape!r}, line={line!r}, staff_n={staff_n!r}")
        target = str(op_spec.get("target", "measure" if op_spec.get("measure_id") else "scoreDef"))
        if target == "scoreDef":
            sd = root.find(f".//{MEI}score/{MEI}scoreDef")
            if sd is None:
                raise PatchError("set_clef: opening <scoreDef> not found")
            sdef = next((s for s in sd.findall(f".//{MEI}staffDef") if s.get("n") == staff_n), None)
            if sdef is None:
                raise PatchError(f"set_clef: staffDef n={staff_n!r} not found")
            cl = sdef.find(f"{MEI}clef")
            if cl is not None:
                cl.set("shape", shape)
                cl.set("line", line)
            else:
                sdef.set("clef.shape", shape)
                sdef.set("clef.line", line)
            return {"op": op, "target": "scoreDef", "staff_n": staff_n, "shape": shape, "line": line}
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"set_clef: measure_id {mid!r} not found")
        layer_n = str(op_spec.get("layer_n", "1"))
        staff = _ensure_staff(measure, staff_n, alloc)
        layer = _ensure_layer(staff, layer_n, alloc)
        cid = alloc.next_id("cl")
        clef_el = ET.Element(f"{MEI}clef", {XML_ID: cid, "shape": shape, "line": line})
        _insert_into_layer(
            layer,
            clef_el,
            before_id=op_spec.get("before_id"),
            after_id=op_spec.get("after_id"),
            position=str(op_spec.get("position", "start")),
            by_id=by_id,
            parents=parents,
        )
        sync_staff_midbar_clefs(staff, used_ids)
        return {"op": op, "target": "measure", "clef_id": cid, "measure_id": mid, "staff_n": staff_n}

    if op == "move_note_layer":
        eid = str(op_spec.get("event_id") or op_spec.get("note_id") or "")
        el = by_id.get(eid)
        if el is None:
            raise PatchError(f"move_note_layer: event_id {eid!r} not found")
        if _local(el.tag) not in MOVABLE_LAYER_EVENTS:
            raise PatchError(
                f"move_note_layer: element {eid!r} (<{_local(el.tag)}>) cannot be moved into a <layer>"
            )
        old_parent = parents.get(el)
        measure = _enclosing(el, parents, "measure")
        old_staff = _enclosing(el, parents, "staff")
        if old_parent is None or measure is None or old_staff is None:
            raise PatchError(f"move_note_layer: event {eid!r} is not inside a measure/staff")
        target_staff_n = str(op_spec.get("target_staff_n") or old_staff.get("n") or "1")
        target_layer_n = str(op_spec.get("target_layer_n", ""))
        if not target_layer_n:
            raise PatchError("move_note_layer requires target_layer_n")
        # If moving a <note> out of a <chord>, inherit the chord's @dur/@dots when absent on the note.
        if _local(el.tag) == "note" and _local(old_parent.tag) == "chord":
            if not el.get("dur") and old_parent.get("dur"):
                el.set("dur", old_parent.get("dur", "4"))
            if not el.get("dots") and old_parent.get("dots"):
                el.set("dots", old_parent.get("dots", ""))
        target_staff = _ensure_staff(measure, target_staff_n, alloc)
        target_layer = _ensure_layer(target_staff, target_layer_n, alloc)
        old_parent.remove(el)
        removed_containers = _cleanup_empty_containers(old_parent, parents)
        _cleanup_dangling_controls(root, removed_containers)
        _insert_into_layer(
            target_layer,
            el,
            before_id=op_spec.get("before_id"),
            after_id=op_spec.get("after_id"),
            position=str(op_spec.get("position", "end")),
            by_id=by_id,
            parents=parents,
        )
        return {"op": op, "event_id": eid, "target_staff_n": target_staff_n, "target_layer_n": target_layer_n}

    if op == "delete_event":
        eid = str(op_spec.get("event_id", ""))
        el = by_id.get(eid)
        if el is None:
            raise PatchError(f"delete_event: event_id {eid!r} not found")
        parent = parents.get(el)
        if parent is None:
            raise PatchError(f"delete_event: cannot delete root element {eid!r}")
        removed_ids = _collect_subtree_ids(el)
        parent.remove(el)
        removed_ids.update(_cleanup_empty_containers(parent, parents))
        _cleanup_dangling_controls(root, removed_ids)
        return {"op": op, "deleted": eid}

    if op == "set_barline":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"set_barline: measure_id {mid!r} not found")
        for attr in ("right", "left"):
            if attr in op_spec:
                val = op_spec[attr]
                if val not in VALID_BARLINES:
                    raise PatchError(f"set_barline: invalid {attr}={val!r}")
                if not val:
                    measure.attrib.pop(attr, None)
                else:
                    measure.set(attr, val)
        return {"op": op, "measure_id": mid, "right": measure.get("right"), "left": measure.get("left")}

    if op == "set_meter":
        count = str(op_spec.get("count", ""))
        unit = str(op_spec.get("unit", ""))
        sym = op_spec.get("sym")
        if not re.fullmatch(r"[1-9][0-9]*", count) or not re.fullmatch(r"[1-9][0-9]*", unit):
            raise PatchError(f"set_meter: count={count!r}, unit={unit!r} must be positive digits")
        if sym not in (None, "", "cut", "common"):
            raise PatchError(f"set_meter: invalid sym={sym!r} (never use form='sym')")
        mid = op_spec.get("measure_id")
        if mid:
            measure = by_id.get(str(mid))
            if measure is None or _local(measure.tag) != "measure":
                raise PatchError(f"set_meter: measure_id {mid!r} not found")
            sec = parents.get(measure)
            if sec is None:
                raise PatchError("set_meter: measure has no parent section")
            idx = list(sec).index(measure)
            if idx > 0 and _local(sec[idx - 1].tag) == "scoreDef":
                sd = sec[idx - 1]
                ms = sd.find(f"{MEI}meterSig")
                if ms is None:
                    ms = ET.SubElement(sd, f"{MEI}meterSig", {XML_ID: alloc.next_id("ms")})
            else:
                sd = ET.Element(f"{MEI}scoreDef", {XML_ID: alloc.next_id("sd")})
                ms = ET.SubElement(sd, f"{MEI}meterSig", {XML_ID: alloc.next_id("ms")})
                sec.insert(idx, sd)
            ms.set("count", count)
            ms.set("unit", unit)
            ms.attrib.pop("form", None)
            if sym:
                ms.set("sym", sym)
            else:
                ms.attrib.pop("sym", None)
        else:
            top_sd = root.find(f".//{MEI}score/{MEI}scoreDef")
            if top_sd is None:
                raise PatchError("set_meter: opening <scoreDef> not found")
            for ms in top_sd.findall(f".//{MEI}meterSig"):
                ms.set("count", count)
                ms.set("unit", unit)
                ms.attrib.pop("form", None)
                if sym:
                    ms.set("sym", sym)
                else:
                    ms.attrib.pop("sym", None)
        return {"op": op, "count": count, "unit": unit, "sym": sym, "measure_id": mid}

    if op == "add_fermata":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"add_fermata: measure_id {mid!r} not found")
        sid = str(op_spec.get("startid", "")).removeprefix("#")
        if sid not in by_id:
            raise PatchError(f"add_fermata: startid {sid!r} not found")
        staff_n = _require_staff_n(op_spec.get("staff_n", "1"), op="add_fermata")
        fid = alloc.next_id("fm")
        ET.SubElement(measure, f"{MEI}fermata", {XML_ID: fid, "staff": staff_n, "startid": f"#{sid}"})
        return {"op": op, "fermata_id": fid, "startid": sid}

    if op == "add_editorial_annot":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"add_editorial_annot: measure_id {mid!r} not found")
        label = str(op_spec.get("label", "encoding-note"))
        text_val = str(op_spec.get("text", "")).strip()
        plist = op_spec.get("plist", "")
        if isinstance(plist, list):
            plist = " ".join(p if str(p).startswith("#") else f"#{p}" for p in plist if str(p).strip())
        elif isinstance(plist, str):
            plist = " ".join(tok if tok.startswith("#") else f"#{tok}" for tok in plist.split())
        if not text_val or not plist:
            raise PatchError("add_editorial_annot requires non-empty text and plist")
        explicit_aid = op_spec.get("annot_id")
        if explicit_aid is not None:
            aid = str(explicit_aid)
            if aid in used_ids:
                raise PatchError(f"add_editorial_annot: duplicate annot_id {aid!r}")
        else:
            aid = alloc.next_id("annot")
        attrs = {
            XML_ID: str(aid),
            "type": "editorial",
            "label": label,
            "plist": str(plist),
        }
        resp_val = op_spec.get("resp")
        if resp_val is None and "resp.ai_loop" in used_ids:
            resp_val = "#resp.ai_loop"
        if resp_val:
            attrs["resp"] = str(resp_val)
        if op_spec.get("source"):
            attrs["source"] = str(op_spec["source"])
        annot = ET.SubElement(measure, f"{MEI}annot", attrs)
        annot.text = text_val
        return {"op": op, "annot_id": aid, "measure_id": mid}

    if op in ("remove_editorial_annot", "update_editorial_annot"):
        aid = op_spec.get("annot_id")
        annot = by_id.get(str(aid))
        if not aid or annot is None or annot.tag != f"{MEI}annot":
            raise PatchError(f"{op}: annot_id {aid!r} not found")
        if op == "remove_editorial_annot":
            parent = parents.get(annot)
            if parent is None:
                raise PatchError(f"{op}: annot_id {aid!r} has no parent")
            parent.remove(annot)
            return {"op": op, "annot_id": aid}
        updates = {key: op_spec[key] for key in ("text", "resp", "plist", "label", "source") if key in op_spec}
        if not updates:
            raise PatchError(f"{op}: supply at least one annotation field")
        for key, value in updates.items():
            if key == "plist" and isinstance(value, list) and all(isinstance(p, str) for p in value):
                value = " ".join(value)
            if key == "source" and value is None:
                annot.attrib.pop(key, None)
                continue
            if not isinstance(value, str):
                raise PatchError(f"{op}: {key} must be a string")
            value = value.strip()
            if key in ("text", "plist", "resp", "label") and not value:
                raise PatchError(f"{op}: {key} must be non-empty")
            if key == "plist":
                tokens = value.split()
                if "#" in tokens:
                    raise PatchError(f"{op}: plist contains an empty pointer")
                value = " ".join("#" + tok.removeprefix("#") for tok in tokens)
            if key == "resp":
                pointers = value.split()
                if any(not p.startswith("#") or by_id.get(p[1:]) is None
                       or by_id[p[1:]].tag != f"{MEI}respStmt" for p in pointers):
                    raise PatchError(f"{op}: resp must point to local respStmt elements")
                value = " ".join(pointers)
            updates[key] = value
            if key == "text":
                for child in list(annot):
                    annot.remove(child)
                annot.text = value
            elif key == "source" and not value:
                annot.attrib.pop(key, None)
            else:
                annot.set(key, value)
        return {"op": op, "annot_id": aid, **updates}

    if op == "set_cross_staff":
        raw_ids = op_spec.get("event_ids")
        if raw_ids is None:
            single = op_spec.get("event_id") or op_spec.get("note_id")
            raw_ids = [single] if single else []
        if not isinstance(raw_ids, list) or not raw_ids:
            raise PatchError("set_cross_staff requires event_id or non-empty event_ids")
        if "staff_n" not in op_spec or op_spec.get("staff_n") is None:
            staff_n = None
        else:
            staff_n = _require_staff_n(op_spec.get("staff_n"), op="set_cross_staff")
        has_stem_dir = "stem_dir" in op_spec
        stem_dir = op_spec.get("stem_dir")
        if stem_dir is not None and stem_dir not in ("up", "down", ""):
            raise PatchError(f"set_cross_staff: invalid stem_dir {stem_dir!r}")
        ploc = op_spec.get("ploc")
        oloc = op_spec.get("oloc")
        if (ploc is None) != (oloc is None):
            raise PatchError("set_cross_staff: ploc and oloc must be provided together")
        if ploc is not None:
            ploc = str(ploc).lower()
            if ploc not in VALID_PNAMES or not re.fullmatch(r"[0-8]", str(oloc)):
                raise PatchError(f"set_cross_staff: invalid ploc={ploc!r}, oloc={oloc!r}")
        updated: list[str] = []
        for raw_id in raw_ids:
            eid = str(raw_id)
            el = by_id.get(eid)
            if el is None or _local(el.tag) not in ("note", "rest", "chord", "beam"):
                raise PatchError(f"set_cross_staff: event_id {eid!r} not found or unsupported")
            if staff_n is not None:
                el.set("staff", str(staff_n))
            if has_stem_dir and _local(el.tag) in ("note", "chord"):
                if stem_dir in (None, ""):
                    el.attrib.pop("stem.dir", None)
                else:
                    el.set("stem.dir", stem_dir)
            if ploc is not None and _local(el.tag) == "rest":
                el.set("ploc", ploc)
                el.set("oloc", str(oloc))
            updated.append(eid)
        return {"op": op, "event_ids": updated, "staff_n": staff_n, "stem_dir": stem_dir, "ploc": ploc, "oloc": oloc}

    if op == "replace_layer_dsl":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"replace_layer_dsl: measure_id {mid!r} not found")
        staff_n = _require_staff_n(op_spec.get("staff_n", "1"), op="replace_layer_dsl")
        layer_n = str(op_spec.get("layer_n", "1"))
        dsl_text = str(op_spec.get("dsl", ""))
        staff = _ensure_staff(measure, staff_n, alloc)
        old_layer = next((ly for ly in staff.findall(f"{MEI}layer") if ly.get("n") == layer_n), None)
        removed_ids: set[str] = set()
        if old_layer is not None:
            removed_ids = _collect_subtree_ids(old_layer)
            insert_idx = list(staff).index(old_layer)
            staff.remove(old_layer)
        else:
            insert_idx = len(staff)
            for idx, ch in enumerate(staff):
                if _local(ch.tag) == "layer":
                    n_val = ch.get("n") or "0"
                    if n_val.isdigit() and layer_n.isdigit() and int(n_val) > int(layer_n):
                        insert_idx = idx
                        break
        # Clean dangling controls BEFORE inserting newly compiled elements so reused
        # deterministic IDs never cause freshly generated ties/fermatas to be deleted.
        _cleanup_dangling_controls(root, removed_ids)
        new_layer, controls, open_out, open_in, dur_q = compile_layer_dsl(
            dsl_text,
            measure_id=mid,
            staff_n=staff_n,
            layer_n=layer_n,
            existing_ids=used_ids - removed_ids,
        )
        staff.insert(insert_idx, new_layer)
        sync_staff_midbar_clefs(staff, used_ids)
        for ctrl in controls:
            measure.append(ctrl)
        if measure.get("type") == "omr-placeholder":
            measure.attrib.pop("type")
        return {
            "op": op,
            "measure_id": mid,
            "staff_n": staff_n,
            "layer_n": layer_n,
            "duration_quarters": str(dur_q) if dur_q is not None else None,
            "open_ties_out": open_out,
            "open_ties_in": open_in,
        }

    if op == "replace_measure_dsl":
        mid = str(op_spec.get("measure_id", ""))
        measure = by_id.get(mid)
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"replace_measure_dsl: measure_id {mid!r} not found")
        staff_dsl = op_spec.get("staff_dsl")
        if not isinstance(staff_dsl, dict) or not staff_dsl:
            raise PatchError("replace_measure_dsl requires non-empty staff_dsl dict")
        right_val = op_spec.get("right", measure.get("right"))
        left_val = op_spec.get("left", measure.get("left"))
        if right_val not in VALID_BARLINES:
            raise PatchError(f"replace_measure_dsl: invalid right={right_val!r}")
        if left_val not in VALID_BARLINES:
            raise PatchError(f"replace_measure_dsl: invalid left={left_val!r}")
        sec = parents.get(measure)
        if sec is None:
            raise PatchError(f"replace_measure_dsl: measure {mid!r} has no parent")
        removed_ids = _collect_subtree_ids(measure) - {mid}
        preserved_annots = [copy.deepcopy(a) for a in measure.findall(f"{MEI}annot")]
        rebuilt_staff_ns = {str(k) for k in staff_dsl}
        preserved_controls: list[ET.Element] = []
        for ch in list(measure):
            if _local(ch.tag) not in _TSTAMP_PRESERVE_TAGS:
                continue
            if not ch.get("tstamp"):
                continue
            if _idref_tokens(ch) & removed_ids:
                continue
            staff_attr = ch.get("staff")
            if staff_attr:
                staffs = [tok for tok in str(staff_attr).split() if tok]
                if not staffs or any(s not in rebuilt_staff_ns for s in staffs):
                    continue
            preserved_controls.append(copy.deepcopy(ch))
        preserved_ids: set[str] = set()
        for el in (*preserved_annots, *preserved_controls):
            preserved_ids.update(_collect_subtree_ids(el))
        removed_ids -= preserved_ids
        idx = list(sec).index(measure)
        sec.remove(measure)
        # Clean dangling controls across the rest of the score BEFORE inserting the
        # replacement measure so reused deterministic IDs never delete new ties/fermatas.
        _cleanup_dangling_controls(root, removed_ids)
        res = compile_measure_dsl(
            staff_dsl,
            measure_id=mid,
            measure_n=measure.get("n", ""),
            facs=measure.get("facs"),
            right=right_val,
            left=left_val,
            existing_ids=used_ids - removed_ids,
        )
        if "type" in measure.attrib and measure.get("type") != "omr-placeholder":
            res.measure.set("type", measure.get("type"))
        metcon_val = op_spec.get("metcon", measure.get("metcon"))
        if metcon_val in ("true", "false"):
            res.measure.set("metcon", metcon_val)
        elif metcon_val not in (None, ""):
            raise PatchError(f"replace_measure_dsl: invalid metcon={metcon_val!r}")
        for annot in preserved_annots:
            res.measure.append(annot)
        for ctrl in preserved_controls:
            res.measure.append(ctrl)
        sec.insert(idx, res.measure)
        return {
            "op": op,
            "measure_id": mid,
            "layer_durations": {f"{s}.{l}": (str(d) if d is not None else None) for (s, l), d in res.layer_durations.items()},
            "open_ties_out": res.open_ties_out,
            "open_ties_in": res.open_ties_in,
        }

    if op == "set_breaksec":
        eid = str(op_spec.get("event_id") or op_spec.get("note_id") or "")
        el = by_id.get(eid)
        if el is None or _local(el.tag) not in ("note", "chord"):
            raise PatchError(f"set_breaksec: event_id {eid!r} is not a <note> or <chord>")
        if _enclosing(el, parents, "beam") is None:
            raise PatchError(f"set_breaksec: {eid!r} is not inside a <beam>")
        value = op_spec.get("breaksec")
        if value is None:
            el.attrib.pop("breaksec", None)
        else:
            el.set("breaksec", str(value))
        return {"op": op, "event_id": eid, "breaksec": value}

    if op == "set_tuplet_visibility":
        tid = str(op_spec.get("tuplet_id") or "")
        tup = by_id.get(tid)
        if tup is None or _local(tup.tag) != "tuplet":
            raise PatchError(f"set_tuplet_visibility: tuplet_id {tid!r} not found")
        mapping = {
            "num_visible": "num.visible",
            "bracket_visible": "bracket.visible",
            "num_place": "num.place",
            "bracket_place": "bracket.place",
            "num_format": "num.format",
        }
        updated: dict[str, Any] = {}
        for src, dest in mapping.items():
            if src not in op_spec:
                continue
            value = op_spec.get(src)
            if value is None:
                tup.attrib.pop(dest, None)
            elif src in ("num_visible", "bracket_visible"):
                tup.set(dest, "true" if value else "false")
            else:
                tup.set(dest, str(value))
            updated[src] = value
        return {"op": op, "tuplet_id": tid, **updated}

    if op == "set_curvedir":
        target = _resolve_curvedir_target(root, by_id, op_spec)
        value = op_spec.get("curvedir")
        if value is None:
            target.attrib.pop("curvedir", None)
        else:
            target.set("curvedir", str(value))
        return {"op": op, "control_id": target.get(XML_ID, ""), "curvedir": value}

    if op == "add_beam_span":
        sid = str(op_spec.get("startid", "")).removeprefix("#")
        eid = str(op_spec.get("endid", "")).removeprefix("#")
        start_el = by_id.get(sid)
        end_el = by_id.get(eid)
        if start_el is None or end_el is None:
            raise PatchError(f"add_beam_span: startid={sid!r} or endid={eid!r} not found")
        for el, label in ((start_el, "startid"), (end_el, "endid")):
            if _local(el.tag) not in ("note", "chord", "rest"):
                raise PatchError(f"add_beam_span: {label} {el.get(XML_ID)!r} is not a timed layer event")
            if _enclosing(el, parents, "layer") is None:
                raise PatchError(f"add_beam_span: {label} is not inside a <layer>")
            if _enclosing(el, parents, "beam") is not None:
                raise PatchError(f"add_beam_span: {label} is already enclosed in a <beam>")
        explicit_id = op_spec.get("beam_span_id")
        if explicit_id:
            if str(explicit_id) in used_ids:
                raise PatchError(f"add_beam_span: beam_span_id {explicit_id!r} already exists")
            bsid = str(explicit_id)
        else:
            bsid = None
        plist = op_spec.get("plist")
        plist_ids: list[str] = []
        if plist:
            raw_tokens = plist if isinstance(plist, list) else str(plist).split()
            for tok in raw_tokens:
                pid = str(tok).removeprefix("#")
                if pid not in by_id:
                    raise PatchError(f"add_beam_span: plist target {pid!r} not found")
                plist_ids.append(pid)
        staff_val = _require_staff_n(op_spec.get("staff_n"), op="add_beam_span") if op_spec.get("staff_n") not in (None, "") else None
        layer_val = str(op_spec.get("layer_n")) if op_spec.get("layer_n") not in (None, "") else None
        wanted_plist = " ".join("#" + pid for pid in plist_ids) if plist_ids else None
        for existing in root.iter(f"{MEI}beamSpan"):
            if (existing.get("startid") or "").removeprefix("#") != sid or (existing.get("endid") or "").removeprefix("#") != eid:
                continue
            existing_plist = existing.get("plist")
            existing_staff = existing.get("staff")
            existing_layer = existing.get("layer")
            existing_id = existing.get(XML_ID, "")
            conflict = False
            def _norm_plist(raw: str | None) -> tuple[str, ...]:
                if not raw:
                    return ()
                return tuple("#" + tok.removeprefix("#") for tok in str(raw).split() if tok)

            if wanted_plist is not None and _norm_plist(existing_plist) != _norm_plist(wanted_plist):
                conflict = True
            if staff_val is not None and existing_staff != staff_val:
                conflict = True
            if layer_val is not None and existing_layer != layer_val:
                conflict = True
            if explicit_id and existing_id != str(explicit_id):
                conflict = True
            if conflict:
                raise PatchError(
                    f"add_beam_span: existing beamSpan {existing_id!r} from {sid!r} to {eid!r} "
                    "conflicts with supplied plist/staff/layer/id"
                )
            return {"op": op, "beam_span_id": existing_id, "duplicate": True}
        if bsid is None:
            bsid = alloc.next_id("bspan")
        mid = op_spec.get("measure_id")
        measure = by_id.get(str(mid)) if mid else _enclosing(start_el, parents, "measure")
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"add_beam_span: enclosing measure not found for {sid!r}")
        attrs = {XML_ID: bsid, "startid": f"#{sid}", "endid": f"#{eid}"}
        if wanted_plist:
            attrs["plist"] = wanted_plist
        if staff_val:
            attrs["staff"] = staff_val
        if layer_val:
            attrs["layer"] = layer_val
        ET.SubElement(measure, f"{MEI}beamSpan", attrs)
        return {"op": op, "beam_span_id": bsid, "startid": sid, "endid": eid}

    if op == "remove_beam_span":
        bsid = op_spec.get("beam_span_id")
        if bsid:
            span = by_id.get(str(bsid))
            if span is None or _local(span.tag) != "beamSpan":
                raise PatchError(f"remove_beam_span: beam_span_id {bsid!r} not found")
            parents[span].remove(span)
            return {"op": op, "removed": [str(bsid)]}
        sid = str(op_spec.get("startid", "")).removeprefix("#")
        eid = str(op_spec.get("endid", "")).removeprefix("#")
        removed_ids: list[str] = []
        for parent in root.iter():
            for ch in list(parent):
                if _local(ch.tag) == "beamSpan":
                    if (ch.get("startid") or "").removeprefix("#") == sid and (ch.get("endid") or "").removeprefix("#") == eid:
                        removed_ids.append(ch.get(XML_ID, ""))
                        parent.remove(ch)
        if not removed_ids:
            raise PatchError(f"remove_beam_span: no beamSpan found from {sid!r} to {eid!r}")
        return {"op": op, "removed": removed_ids}

    if op == "add_cross_page_tie":
        return _apply_cross_page_tie(root, op_spec, by_id, parents, used_ids)

    raise PatchError(f"Unknown patch operation: {op!r}")


def _resolve_curvedir_target(
    root: ET.Element,
    by_id: dict[str, ET.Element],
    op_spec: dict[str, Any],
) -> ET.Element:
    for key, expected in (("control_id", None), ("tie_id", "tie"), ("slur_id", "slur")):
        raw = op_spec.get(key)
        if raw:
            el = by_id.get(str(raw).removeprefix("#"))
            if el is None or _local(el.tag) not in ("tie", "slur"):
                raise PatchError(f"set_curvedir: {key} {raw!r} is not a <tie> or <slur>")
            if expected and _local(el.tag) != expected:
                raise PatchError(f"set_curvedir: {key} {raw!r} is not a <{expected}>")
            return el
    sid = str(op_spec.get("startid", "")).removeprefix("#")
    eid = str(op_spec.get("endid", "")).removeprefix("#")
    tags = (op_spec.get("target_tag"),) if op_spec.get("target_tag") in ("tie", "slur") else ("tie", "slur")
    matches: list[ET.Element] = []
    for tag in tags:
        for el in root.iter(f"{MEI}{tag}"):
            if (el.get("startid") or "").removeprefix("#") == sid and (el.get("endid") or "").removeprefix("#") == eid:
                matches.append(el)
    if not matches:
        raise PatchError(f"set_curvedir: no tie/slur found from {sid!r} to {eid!r}")
    if len(matches) > 1:
        raise PatchError(
            f"set_curvedir: ambiguous endpoints {sid!r}->{eid!r} match {len(matches)} controls; supply target_tag or control_id"
        )
    return matches[0]


_BSB_PAGE_RE = re.compile(r"bsb\d+_(\d{5})")
_CANVAS_PAGE_RE = re.compile(r"/canvas/(\d+)")


def _surface_bsb_page(surface: ET.Element) -> int | None:
    graphic = surface.find(f"{MEI}graphic")
    blob = " ".join(
        part for part in (
            graphic.get("target") if graphic is not None else "",
            surface.get("corresp") or "",
            surface.get(XML_ID) or "",
        ) if part
    )
    bsb = _BSB_PAGE_RE.search(blob)
    canvas = _CANVAS_PAGE_RE.search(blob)
    if bsb and canvas and int(bsb.group(1)) != int(canvas.group(1)):
        raise PatchError(
            f"facsimile surface page mismatch: BSB {int(bsb.group(1))} vs canvas {int(canvas.group(1))}"
        )
    if bsb:
        return int(bsb.group(1))
    if canvas:
        return int(canvas.group(1))
    return None


def _apply_cross_page_tie(
    root: ET.Element,
    op_spec: dict[str, Any],
    by_id: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
    used_ids: set[str],
) -> dict[str, Any]:
    sid = str(op_spec.get("startid", "")).removeprefix("#")
    eid = str(op_spec.get("endid", "")).removeprefix("#")
    start_el = by_id.get(sid)
    end_el = by_id.get(eid)
    if start_el is None or end_el is None:
        raise PatchError(f"add_cross_page_tie: startid={sid!r} or endid={eid!r} not found")
    if _local(start_el.tag) not in ("note", "chord") or _local(end_el.tag) not in ("note", "chord"):
        raise PatchError("add_cross_page_tie: endpoints must be <note> or <chord>")
    start_measure = _enclosing(start_el, parents, "measure")
    end_measure = _enclosing(end_el, parents, "measure")
    if start_measure is None or end_measure is None:
        raise PatchError("add_cross_page_tie: endpoints must sit inside <measure> elements")
    owners_by_el = _measure_surface_by_element(root)
    start_surf = owners_by_el.get(id(start_measure))
    end_surf = owners_by_el.get(id(end_measure))
    if start_surf is None or end_surf is None:
        raise PatchError("add_cross_page_tie: could not resolve facsimile surfaces for both endpoints")
    if end_surf != start_surf + 1:
        raise PatchError(
            f"add_cross_page_tie: endpoints are not on consecutive page surfaces ({start_surf} -> {end_surf})"
        )
    all_measures = list(root.iter(f"{MEI}measure"))
    try:
        start_idx = all_measures.index(start_measure)
        end_idx = all_measures.index(end_measure)
    except ValueError as exc:
        raise PatchError("add_cross_page_tie: endpoint measures are not in score order") from exc
    if end_idx != start_idx + 1:
        raise PatchError(
            "add_cross_page_tie: start and end measures are not adjacent in forward score order"
        )
    start_page_measures = [m for m in all_measures if owners_by_el.get(id(m)) == start_surf]
    end_page_measures = [m for m in all_measures if owners_by_el.get(id(m)) == end_surf]
    if not start_page_measures or start_measure is not start_page_measures[-1]:
        raise PatchError("add_cross_page_tie: startid is not in the last measure of its page surface")
    if not end_page_measures or end_measure is not end_page_measures[0]:
        raise PatchError("add_cross_page_tie: endid is not in the first measure of the next page surface")
    surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
    if 1 <= start_surf <= len(surfaces) and 1 <= end_surf <= len(surfaces):
        from_bsb = _surface_bsb_page(surfaces[start_surf - 1])
        to_bsb = _surface_bsb_page(surfaces[end_surf - 1])
        if from_bsb is not None and from_bsb != int(op_spec["from_page"]):
            raise PatchError(
                f"add_cross_page_tie: from_page {op_spec['from_page']} does not match surface BSB page {from_bsb}"
            )
        if to_bsb is not None and to_bsb != int(op_spec["to_page"]):
            raise PatchError(
                f"add_cross_page_tie: to_page {op_spec['to_page']} does not match surface BSB page {to_bsb}"
            )
    if op_spec.get("from_measure_local") not in (None, ""):
        supplied = str(op_spec["from_measure_local"])
        local_pos = str(len(start_page_measures))
        if supplied not in {local_pos, str(start_measure.get("n") or "")}:
            raise PatchError(
                f"add_cross_page_tie: from_measure_local {op_spec['from_measure_local']!r} "
                f"does not match page-local {local_pos!r} or start measure n={start_measure.get('n')!r}"
            )
    if op_spec.get("to_measure_local") not in (None, ""):
        supplied = str(op_spec["to_measure_local"])
        if supplied not in {"1", str(end_measure.get("n") or "")}:
            raise PatchError(
                f"add_cross_page_tie: to_measure_local {op_spec['to_measure_local']!r} "
                f"does not match page-local '1' or end measure n={end_measure.get('n')!r}"
            )
    try:
        _require_temporal_edge(start_el, parents=parents, edge="last", index=0, label="startid")
        _require_temporal_edge(end_el, parents=parents, edge="first", index=0, label="endid")
        note_pairs = _match_note_pairs(start_el, end_el, parents, 0)
    except ValueError as exc:
        raise PatchError(str(exc)) from exc
    declared_staff = str(op_spec["staff"]) if op_spec.get("staff") not in (None, "") else None
    pair_staves: list[str] = []
    for start_note, end_note in note_pairs:
        s_staff = _cpt_effective_staff(start_note, parents)
        e_staff = _cpt_effective_staff(end_note, parents)
        if s_staff != e_staff:
            raise PatchError(f"add_cross_page_tie: staff mismatch {s_staff!r} vs {e_staff!r}")
        if declared_staff is not None and declared_staff != s_staff:
            raise PatchError(
                f"add_cross_page_tie: declared staff {declared_staff!r} does not match effective staff {s_staff!r}"
            )
        pair_staves.append(s_staff)
    existing_pairs = existing_tie_pairs(root)
    try:
        applied_ids = emit_cross_page_tie_elements(
            start_measure=start_measure,
            note_pairs=note_pairs,
            pair_staves=pair_staves,
            from_page=int(op_spec["from_page"]),
            to_page=int(op_spec["to_page"]),
            raw=op_spec,
            used_ids=used_ids,
            existing_pairs=existing_pairs,
            seam_counts={},
            index=0,
            id_index=by_id,
        )
    except ValueError as exc:
        raise PatchError(str(exc)) from exc
    return {
        "op": "add_cross_page_tie",
        "tie_ids": applied_ids,
        "startid": sid,
        "endid": eid,
        "measure_id": start_measure.get(XML_ID, ""),
        "from_page": op_spec["from_page"],
        "to_page": op_spec["to_page"],
    }


_CONSERVATION_CONTROL_TAGS = (
    "slur", "fing", "beamSpan", "arpeg", "dynam", "dir", "harm",
    "tempo", "repeatMark", "ornam", "trill", "mordent", "turn",
)


def _measure_staff_ns(measure: ET.Element) -> set[str]:
    return {str(st.get("n")) for st in measure.findall(f"{MEI}staff") if st.get("n")}


def _layer_scope_ids(measure: ET.Element, staff_n: str | None, layer_n: str | None) -> set[str]:
    ids: set[str] = set()
    for staff in measure.findall(f"{MEI}staff"):
        if staff_n and staff.get("n") != str(staff_n):
            continue
        for layer in staff.findall(f"{MEI}layer"):
            if layer_n and layer.get("n") != str(layer_n):
                continue
            ids.update(_collect_subtree_ids(layer))
            if layer.get(XML_ID):
                ids.add(layer.get(XML_ID))
    if not staff_n and not layer_n:
        ids.update(_collect_subtree_ids(measure))
    return ids


def _endpoint_notes(el: ET.Element | None) -> list[ET.Element]:
    if el is None:
        return []
    if _local(el.tag) == "note":
        return [el]
    if _local(el.tag) == "chord":
        return list(el.findall(f"{MEI}note"))
    return [n for n in el.iter(f"{MEI}note")]


def _tie_identity(
    tie: ET.Element,
    by_id: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
) -> list[tuple[str, str, str, str, str]]:
    sid = (tie.get("startid") or "").removeprefix("#")
    eid = (tie.get("endid") or "").removeprefix("#")
    start_el, end_el = by_id.get(sid), by_id.get(eid)
    start_m = _enclosing(start_el, parents, "measure") if start_el is not None else None
    end_m = _enclosing(end_el, parents, "measure") if end_el is not None else None
    if start_m is None or end_m is None:
        return []
    identities: list[tuple[str, str, str, str, str]] = []
    start_notes = _endpoint_notes(start_el)
    end_notes = _endpoint_notes(end_el)
    for sn in start_notes:
        staff = _cpt_effective_staff(sn, parents)
        pname, octv = str(sn.get("pname") or ""), str(sn.get("oct") or "")
        if any(
            _cpt_effective_staff(en, parents) == staff
            and str(en.get("pname") or "") == pname
            and str(en.get("oct") or "") == octv
            for en in end_notes
        ) or not end_notes:
            identities.append((start_m.get(XML_ID, ""), end_m.get(XML_ID, ""), staff, pname, octv))
    return identities


def _collect_breaksec_values(measure: ET.Element, staff_n: str | None, layer_n: str | None) -> list[str]:
    values: list[str] = []
    for staff in measure.findall(f"{MEI}staff"):
        if staff_n and staff.get("n") != str(staff_n):
            continue
        for layer in staff.findall(f"{MEI}layer"):
            if layer_n and layer.get("n") != str(layer_n):
                continue
            for el in layer.iter():
                if _local(el.tag) in ("note", "chord") and el.get("breaksec"):
                    values.append(str(el.get("breaksec")))
    return values


def _collect_tuplet_vis(measure: ET.Element, staff_n: str | None, layer_n: str | None) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for staff in measure.findall(f"{MEI}staff"):
        if staff_n and staff.get("n") != str(staff_n):
            continue
        for layer in staff.findall(f"{MEI}layer"):
            if layer_n and layer.get("n") != str(layer_n):
                continue
            for tup in layer.iter(f"{MEI}tuplet"):
                for attr in _TUPLET_VIS_ATTRS:
                    if tup.get(attr):
                        found.append((attr, str(tup.get(attr))))
    return found


def _allow_drop_of(op: dict[str, Any]) -> bool | set[str]:
    flag = op.get("allow_drop_controls")
    if flag is True:
        return True
    if isinstance(flag, list):
        return set(flag)
    return set()


def _category_allowed(category: str, allowed: bool | set[str], mode: bool | str) -> bool:
    if allowed is True:
        return True
    if isinstance(allowed, set) and category in allowed:
        return True
    if mode == "stage2" and category != "dropped_staves":
        return True
    return False


def _tstamp_control_key(el: ET.Element) -> tuple[str, str, str, str]:
    return (
        _local(el.tag),
        str(el.get("tstamp") or ""),
        str(el.get("staff") or ""),
        "".join(el.itertext()).strip(),
    )


def _match_tstamp_controls(
    orig_ctrls: list[ET.Element],
    work_m: ET.Element,
) -> set[int]:
    """Return indexes of orig tstamp-only controls that survive 1-to-1 in ``work_m``."""
    work_ctrls = [
        ch for ch in work_m
        if _local(ch.tag) in _TSTAMP_PRESERVE_TAGS and ch.get("tstamp") and not _idref_tokens(ch)
    ]
    used: set[int] = set()
    matched: set[int] = set()
    for idx, ctrl in enumerate(orig_ctrls):
        cid = ctrl.get(XML_ID)
        if not cid:
            continue
        for widx, ch in enumerate(work_ctrls):
            if widx in used:
                continue
            if ch.get(XML_ID) == cid and _local(ch.tag) == _local(ctrl.tag):
                used.add(widx)
                matched.add(idx)
                break
    remaining_work = Counter(
        _tstamp_control_key(ch) for widx, ch in enumerate(work_ctrls) if widx not in used
    )
    for idx, ctrl in enumerate(orig_ctrls):
        if idx in matched:
            continue
        key = _tstamp_control_key(ctrl)
        if remaining_work[key] > 0:
            remaining_work[key] -= 1
            matched.add(idx)
    return matched


def _tie_endpoint_pair(tie: ET.Element) -> tuple[str, str]:
    return (
        (tie.get("startid") or "").removeprefix("#"),
        (tie.get("endid") or "").removeprefix("#"),
    )


def _replacement_scope_ids(original: ET.Element, op: dict[str, Any]) -> set[str]:
    mid = str(op.get("measure_id") or "")
    measure = next((m for m in original.iter(f"{MEI}measure") if m.get(XML_ID) == mid), None)
    if measure is None:
        return set()
    if op.get("op") == "replace_layer_dsl":
        return _layer_scope_ids(measure, str(op.get("staff_n") or "1"), str(op.get("layer_n") or "1"))
    return _layer_scope_ids(measure, None, None)


def _reserved_untouched_ties(
    original: ET.Element,
    tree: ET.Element,
    replaced_ids: set[str],
) -> set[int]:
    orig_ties = {
        tie.get(XML_ID): _tie_endpoint_pair(tie)
        for tie in original.iter(f"{MEI}tie")
        if tie.get(XML_ID)
    }
    reserved: set[int] = set()
    for tie in tree.iter(f"{MEI}tie"):
        xid = tie.get(XML_ID)
        endpoints = _tie_endpoint_pair(tie)
        if not xid or orig_ties.get(xid) != endpoints:
            continue
        if endpoints[0] in replaced_ids or endpoints[1] in replaced_ids:
            continue
        reserved.add(id(tie))
    return reserved


def _tie_pool(
    tree: ET.Element,
    reserved: set[int],
) -> tuple[list[ET.Element], dict[str, ET.Element], dict[ET.Element, ET.Element]]:
    by_id, parents, _ = _build_indexes(tree)
    pool = [tie for tie in tree.iter(f"{MEI}tie") if id(tie) not in reserved]
    return pool, by_id, parents


def _consume_tie_match(
    pool: list[ET.Element],
    used: set[int],
    identities: list[tuple[str, str, str, str, str]],
    by_id: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
    *,
    curvedir: str | None = None,
) -> ET.Element | None:
    for tie in pool:
        if id(tie) in used:
            continue
        if curvedir is not None and str(tie.get("curvedir") or "") != curvedir:
            continue
        cand = _tie_identity(tie, by_id, parents)
        if any(ident in cand for ident in identities):
            used.add(id(tie))
            return tie
    return None


def _enforce_conservation(
    snapshots: list[tuple[ET.Element, dict[str, Any], ET.Element]],
    working: ET.Element,
    *,
    mode: bool | str,
) -> None:
    if not snapshots:
        return
    pre_batch = snapshots[0][0]
    replaced_ids: set[str] = set()
    for original, op, _after in snapshots:
        replaced_ids.update(_replacement_scope_ids(original, op))

    final_reserved = _reserved_untouched_ties(pre_batch, working, replaced_ids)
    final_pool, final_by_id, final_parents = _tie_pool(working, final_reserved)
    final_used: set[int] = set()
    final_curve_used: set[int] = set()

    losses: list[str] = []
    for original, op, after in snapshots:
        orig_by_id, orig_parents, _ = _build_indexes(original)
        after_by_id, after_parents, _ = _build_indexes(after)
        orig_measures = {m.get(XML_ID): m for m in original.iter(f"{MEI}measure") if m.get(XML_ID)}
        after_measures = {m.get(XML_ID): m for m in after.iter(f"{MEI}measure") if m.get(XML_ID)}
        mid = str(op.get("measure_id") or "")
        if not mid:
            continue
        orig_m = orig_measures.get(mid)
        after_m = after_measures.get(mid)
        if orig_m is None or after_m is None:
            continue
        if orig_m.get("type") == "omr-placeholder":
            continue
        allowed = _allow_drop_of(op)
        lost: dict[str, list[str]] = defaultdict(list)
        if op.get("op") == "replace_layer_dsl":
            staff_n, layer_n, kind = str(op.get("staff_n") or "1"), str(op.get("layer_n") or "1"), "layer"
            full_measure = False
        else:
            staff_n = layer_n = None
            kind = "measure"
            full_measure = True
        if full_measure:
            dropped = sorted(_measure_staff_ns(orig_m) - _measure_staff_ns(after_m), key=lambda s: int(s) if s.isdigit() else 999)
            if dropped:
                lost["dropped_staves"].extend(dropped)
        scoped_ids = _layer_scope_ids(
            orig_m,
            staff_n if kind == "layer" else None,
            layer_n if kind == "layer" else None,
        )

        tstamp_orig: list[ET.Element] = []
        for tag in _CONSERVATION_CONTROL_TAGS:
            for ctrl in original.iter(f"{MEI}{tag}"):
                refs = _idref_tokens(ctrl)
                host_m = _enclosing(ctrl, orig_parents, "measure")
                in_scope = bool(refs & scoped_ids) or (host_m is orig_m and (full_measure or bool(refs & scoped_ids)))
                if tag in _TSTAMP_PRESERVE_TAGS and ctrl.get("tstamp") and not refs and host_m is orig_m:
                    staff_attr = ctrl.get("staff") or ""
                    staffs = [tok for tok in staff_attr.split() if tok]
                    if full_measure and (not staffs or any(s in _measure_staff_ns(orig_m) for s in staffs)):
                        tstamp_orig.append(ctrl)
                        continue
                    if kind == "layer" and staffs and staff_n not in staffs:
                        in_scope = False
                if not in_scope:
                    continue
                cid = ctrl.get(XML_ID, "")
                still_present = False
                if cid and cid in after_by_id and _local(after_by_id[cid].tag) == tag:
                    still_present = True
                else:
                    startid = (ctrl.get("startid") or "").removeprefix("#")
                    endid = (ctrl.get("endid") or "").removeprefix("#")
                    if startid or endid:
                        still_present = any(
                            _local(el.tag) == tag
                            and (el.get("startid") or "").removeprefix("#") == startid
                            and (el.get("endid") or "").removeprefix("#") == endid
                            for el in after.iter(f"{MEI}{tag}")
                        )
                if not still_present:
                    lost[tag].append(cid or tag)

        matched_tstamp = _match_tstamp_controls(tstamp_orig, after_m)
        for idx, ctrl in enumerate(tstamp_orig):
            if idx not in matched_tstamp:
                lost[_local(ctrl.tag)].append(ctrl.get(XML_ID, "") or _local(ctrl.tag))

        sn = staff_n if kind == "layer" else None
        ln = layer_n if kind == "layer" else None
        before_bs = _collect_breaksec_values(orig_m, sn, ln)
        after_bs = _collect_breaksec_values(after_m, sn, ln)
        if Counter(before_bs) - Counter(after_bs):
            lost["breaksec"].extend(before_bs)
        before_vis = _collect_tuplet_vis(orig_m, sn, ln)
        after_vis = _collect_tuplet_vis(after_m, sn, ln)
        if Counter(before_vis) - Counter(after_vis):
            lost["tuplet_visibility"].extend(f"{a}={v}" for a, v in before_vis)

        after_reserved = _reserved_untouched_ties(pre_batch, after, replaced_ids)
        after_pool, _, _ = _tie_pool(after, after_reserved)
        after_used: set[int] = set()
        after_curve_used: set[int] = set()
        for tie in original.iter(f"{MEI}tie"):
            sid, eid = _tie_endpoint_pair(tie)
            if sid not in scoped_ids and eid not in scoped_ids:
                continue
            identities = _tie_identity(tie, orig_by_id, orig_parents)
            start_el, end_el = orig_by_id.get(sid), orig_by_id.get(eid)
            start_m = _enclosing(start_el, orig_parents, "measure") if start_el is not None else None
            end_m = _enclosing(end_el, orig_parents, "measure") if end_el is not None else None
            cross = start_m is not None and end_m is not None and start_m is not end_m
            if cross:
                kept = _consume_tie_match(after_pool, after_used, identities, after_by_id, after_parents)
                if kept is None:
                    kept = _consume_tie_match(final_pool, final_used, identities, final_by_id, final_parents)
                if kept is None:
                    lost["cross_bar_tie"].append(tie.get(XML_ID, "") or f"{sid}->{eid}")
            if tie.get("curvedir"):
                curve = str(tie.get("curvedir"))
                preserved = _consume_tie_match(
                    after_pool, after_curve_used, identities, after_by_id, after_parents, curvedir=curve,
                )
                if preserved is None:
                    preserved = _consume_tie_match(
                        final_pool, final_curve_used, identities, final_by_id, final_parents, curvedir=curve,
                    )
                if preserved is None:
                    cid = tie.get(XML_ID)
                    if cid and cid in after_by_id and after_by_id[cid].get("curvedir") == curve:
                        preserved = after_by_id[cid]
                    elif cid and cid in final_by_id and id(final_by_id[cid]) not in final_reserved and final_by_id[cid].get("curvedir") == curve:
                        preserved = final_by_id[cid]
                if preserved is None:
                    lost["tie_curvedir"].append(tie.get(XML_ID, "") or f"{sid}->{eid}")

        blocked = {
            cat: details for cat, details in lost.items()
            if details and not _category_allowed(cat, allowed, mode)
        }
        if blocked:
            detail_bits = []
            for cat, details in sorted(blocked.items()):
                uniq = list(dict.fromkeys(details))
                detail_bits.append(f"{cat}={uniq}")
            losses.append(
                f"measure {mid}: semantic loss {', '.join(detail_bits)}; "
                "use surgical ops or allow_drop_controls"
            )
    if losses:
        raise PatchError("replace_measure_dsl/replace_layer_dsl conservation failed: " + " | ".join(losses))


_TIME_CONSUMING_TAGS = frozenset({"note", "chord", "rest", "mRest", "space", "mSpace"})
_TIME_CONTAINER_TAGS = frozenset({"beam", "tuplet", "bTrem", "fTrem", "ligature"})
_NON_TIME_TAGS = frozenset({"clef", "custos", "sb", "pb", "barLine"})


def _flatten_layer_events(layer: ET.Element) -> list[ET.Element]:
    """Flatten time-consuming events, recursing into beams/tuplets/tremolos/ligatures."""
    events: list[ET.Element] = []

    def _walk(container: ET.Element) -> None:
        for child in container:
            tag = _local(child.tag)
            if tag in _NON_TIME_TAGS:
                continue
            if tag in _TIME_CONTAINER_TAGS:
                _walk(child)
                continue
            if tag in _TIME_CONSUMING_TAGS:
                events.append(child)

    _walk(layer)
    return events


def _edge_element_matches(el: ET.Element, *, pname: str, oct_val: int) -> str | None:
    """Return a matching note id if ``el`` is a note or chord containing ``(pname, oct)``."""
    tag = _local(el.tag)
    if tag == "note":
        if (el.get("pname") or "").lower() == pname and el.get("oct") == str(oct_val) and el.get(XML_ID):
            return el.get(XML_ID)
        return None
    if tag == "chord":
        for note in el.findall(f"{MEI}note"):
            if (note.get("pname") or "").lower() == pname and note.get("oct") == str(oct_val) and note.get(XML_ID):
                return note.get(XML_ID)
        return None
    return None


def _find_edge_matching_note(
    measure: ET.Element,
    *,
    staff_n: str,
    layer_n: str,
    pname: str,
    oct_val: int,
    edge: str,  # "first" | "last"
) -> str | None:
    """Locate a matching pitch only at the true temporal edge of a layer.

    Prefers ``layer_n``, then sibling layers on ``staff_n``. Never scans past
    intervening rests, spaces, or different-pitch notes/chords.
    """
    staff = next((st for st in measure.findall(f"{MEI}staff") if st.get("n") == str(staff_n)), None)
    if staff is None:
        return None
    layers = staff.findall(f"{MEI}layer")
    ordered_layers = [ly for ly in layers if ly.get("n") == str(layer_n)] + [
        ly for ly in layers if ly.get("n") != str(layer_n)
    ]
    for ly in ordered_layers:
        events = _flatten_layer_events(ly)
        if not events:
            continue
        edge_el = events[0] if edge == "first" else events[-1]
        matched = _edge_element_matches(edge_el, pname=pname, oct_val=oct_val)
        if matched:
            return matched
    return None


def _element_contains_id(el: ET.Element, note_id: str) -> bool:
    if el.get(XML_ID) == note_id:
        return True
    return any(child.get(XML_ID) == note_id for child in el.iter())


def _note_on_own_layer_edge(measure: ET.Element, note_id: str, edge: str) -> bool:
    """True when ``note_id`` belongs to the temporal first/last event of its own layer."""
    if not note_id:
        return False
    for staff in measure.findall(f"{MEI}staff"):
        for layer in staff.findall(f"{MEI}layer"):
            events = _flatten_layer_events(layer)
            if not events:
                continue
            if not any(_element_contains_id(ev, note_id) for ev in events):
                continue
            edge_el = events[0] if edge == "first" else events[-1]
            return _element_contains_id(edge_el, note_id)
    return False


def _reconcile_cross_bar_ties(
    root: ET.Element,
    log: list[dict[str, Any]],
) -> None:
    """Auto-link open cross-bar ties from replace_measure_dsl / replace_layer_dsl ops."""
    by_id, parents, used_ids = _build_indexes(root)
    existing_pairs = {
        ((t.get("startid") or "").removeprefix("#"), (t.get("endid") or "").removeprefix("#"))
        for t in root.iter(f"{MEI}tie")
    }
    alloc = _IdAllocator("xtie", used_ids)

    # Map measure_id -> (prev_measure, next_measure) within each enclosing parent (section).
    neighbors: dict[str, tuple[ET.Element | None, ET.Element | None]] = {}
    for sec in root.iter(f"{MEI}section"):
        sec_measures = [ch for ch in sec if _local(ch.tag) == "measure"]
        for i, m in enumerate(sec_measures):
            mid = m.get(XML_ID, "")
            if mid:
                prev_m = sec_measures[i - 1] if i > 0 else None
                next_m = sec_measures[i + 1] if i + 1 < len(sec_measures) else None
                neighbors[mid] = (prev_m, next_m)

    def _add_tie_once(host_measure: ET.Element, sid: str, eid: str) -> dict[str, str] | None:
        if (sid, eid) in existing_pairs:
            return None
        tid = alloc.next_id("t")
        ET.SubElement(host_measure, f"{MEI}tie", {XML_ID: tid, "startid": f"#{sid}", "endid": f"#{eid}"})
        existing_pairs.add((sid, eid))
        return {"tie_id": tid, "startid": sid, "endid": eid, "measure_id": host_measure.get(XML_ID, "")}

    for entry in log:
        if entry.get("op") not in ("replace_measure_dsl", "replace_layer_dsl"):
            continue
        mid = entry.get("measure_id", "")
        cur_m = by_id.get(mid)
        if cur_m is None or mid not in neighbors:
            continue
        prev_m, next_m = neighbors[mid]
        linked: list[dict[str, str]] = []

        if next_m is not None:
            for item in entry.get("open_ties_out", []):
                sid = item.get("note_id", "")
                if sid not in by_id:
                    continue
                if not _note_on_own_layer_edge(cur_m, sid, "last"):
                    continue
                target_id = _find_edge_matching_note(
                    next_m,
                    staff_n=str(item["staff"]),
                    layer_n=str(item["layer"]),
                    pname=str(item["pname"]).lower(),
                    oct_val=int(item["oct"]),
                    edge="first",
                )
                if target_id:
                    rec = _add_tie_once(cur_m, sid, target_id)
                    if rec:
                        linked.append(rec)

        if prev_m is not None:
            for item in entry.get("open_ties_in", []):
                eid = item.get("note_id", "")
                if eid not in by_id:
                    continue
                if not _note_on_own_layer_edge(cur_m, eid, "first"):
                    continue
                source_id = _find_edge_matching_note(
                    prev_m,
                    staff_n=str(item["staff"]),
                    layer_n=str(item["layer"]),
                    pname=str(item["pname"]).lower(),
                    oct_val=int(item["oct"]),
                    edge="last",
                )
                if source_id:
                    rec = _add_tie_once(prev_m, source_id, eid)
                    if rec:
                        linked.append(rec)

        if linked:
            entry["linked_cross_bar_ties"] = linked


def apply_patch_ops(
    root: ET.Element,
    ops: list[dict[str, Any]],
    *,
    enforce_conservation: bool | str = True,
) -> tuple[ET.Element, list[dict[str, Any]]]:
    """Transactionally apply a list of typed patch ops to an MEI root element.

    Returns ``(new_root, applied_log)``. Automatically reconciles open cross-bar
    ties emitted by ``replace_measure_dsl`` / ``replace_layer_dsl`` across
    adjacent measures (including across ``<sb/>`` and ``<pb/>``). On any error,
    raises ``PatchError`` without mutating the input ``root``.
    """
    try:
        validate_ops(ops)
    except OpValidationError as exc:
        raise PatchError(str(exc)) from exc
    working = copy.deepcopy(root)
    log: list[dict[str, Any]] = []
    snapshots: list[tuple[ET.Element, dict[str, Any], ET.Element]] = []
    for idx, op_spec in enumerate(ops, start=1):
        before = copy.deepcopy(working) if op_spec.get("op") in ("replace_measure_dsl", "replace_layer_dsl") else None
        entry = _apply_one_op(working, op_spec, idx)
        if before is not None:
            snapshots.append((before, op_spec, copy.deepcopy(working)))
        log.append(entry)
    _reconcile_cross_bar_ties(working, log)
    if enforce_conservation is not False:
        _enforce_conservation(snapshots, working, mode=enforce_conservation)
    return working, log


def serialize_mei_with_pis(root: ET.Element, *, original_text: str | None = None) -> str:
    """Serialize an MEI element tree preserving XML declaration and <?xml-model?> PIs."""
    ET.register_namespace("", MEI_NS)
    ET.indent(root, space="   ")
    pis: list[str] = []
    if original_text:
        pis = re.findall(r"<\?xml-model\s+.*?\?>", original_text, flags=re.S)
    if not pis:
        pis = [
            '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" type="application/xml" schematypens="http://relaxng.org/ns/structure/1.0"?>',
            '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" type="application/xml" schematypens="http://purl.oclc.org/dsdl/schematron"?>',
        ]
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + "\n".join(pis) + "\n" + body + "\n"


def _op_target_measure_ids(
    op_spec: dict[str, Any],
    by_id: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
) -> set[str]:
    """Collect every enclosing measure ID touched by a typed patch op."""
    found: set[str] = set()

    def _add_ref(raw: Any) -> None:
        if raw in (None, ""):
            return
        if isinstance(raw, (list, tuple)):
            for item in raw:
                _add_ref(item)
            return
        for tok in str(raw).split():
            xid = tok.removeprefix("#")
            if not xid:
                continue
            el = by_id.get(xid)
            if el is None:
                if xid in by_id:
                    el = by_id[xid]
                elif tok in by_id:
                    el = by_id[tok]
            if el is None:
                continue
            if _local(el.tag) == "measure" and el.get(XML_ID):
                found.add(str(el.get(XML_ID)))
                continue
            m_el = _enclosing(el, parents, "measure")
            if m_el is not None and m_el.get(XML_ID):
                found.add(str(m_el.get(XML_ID)))

    mid = op_spec.get("measure_id")
    if mid:
        found.add(str(mid))
        _add_ref(mid)
    for key in (
        "note_id", "target_id", "event_id", "id", "startid", "endid", "element_id",
        "annot_id", "tuplet_id", "control_id", "tie_id", "slur_id", "beam_span_id",
        "event_ids", "plist", "before_id", "after_id",
    ):
        if key in op_spec:
            _add_ref(op_spec.get(key))
    return found


def _op_target_measure_id(
    op_spec: dict[str, Any],
    by_id: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
) -> str | None:
    """Resolve one enclosing ``<measure @xml:id>`` affected by a typed patch op."""
    ids = _op_target_measure_ids(op_spec, by_id, parents)
    if not ids:
        return None
    mid = op_spec.get("measure_id")
    if mid and str(mid) in ids:
        return str(mid)
    return sorted(ids)[0]


def measure_surface_indices(root: ET.Element) -> dict[str, int]:
    """Map measure IDs to 1-based facsimile surfaces using zones and page breaks."""
    surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
    surface_ids = {s.get(XML_ID): i for i, s in enumerate(surfaces, 1) if s.get(XML_ID)}
    zone_ids = {z.get(XML_ID): i for i, s in enumerate(surfaces, 1)
                for z in s.iter(f"{MEI}zone") if z.get(XML_ID)}
    active = 1 if len(surfaces) == 1 else None
    owners = {}
    for element in root.iter():
        if element.tag == f"{MEI}pb":
            active = surface_ids.get(element.get("facs", "").removeprefix("#"), active)
        elif element.tag == f"{MEI}measure" and (mid := element.get(XML_ID)):
            links = element.get("facs", "").split()
            owner = zone_ids.get(links[0].removeprefix("#"), active) if links else active
            if owner is not None:
                owners[mid] = owner
    return owners


def _measure_surface_by_element(root: ET.Element) -> dict[int, int]:
    """Map ``id(<measure>)`` to 1-based facsimile surfaces, including ID-less measures."""
    surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
    surface_ids = {s.get(XML_ID): i for i, s in enumerate(surfaces, 1) if s.get(XML_ID)}
    zone_ids = {z.get(XML_ID): i for i, s in enumerate(surfaces, 1)
                for z in s.iter(f"{MEI}zone") if z.get(XML_ID)}
    active = 1 if len(surfaces) == 1 else None
    owners: dict[int, int] = {}
    for element in root.iter():
        if element.tag == f"{MEI}pb":
            active = surface_ids.get(element.get("facs", "").removeprefix("#"), active)
        elif element.tag == f"{MEI}measure":
            links = element.get("facs", "").split()
            owner = zone_ids.get(links[0].removeprefix("#"), active) if links else active
            if owner is not None:
                owners[id(element)] = owner
    return owners


def _measure_pitch_inputs(root: ET.Element) -> dict[str, tuple]:
    """Find changes that can affect the geometry scorer's per-measure note inputs."""
    clef_attrs = ("shape", "line", "dis", "dis.place", "sameas")
    attrs = {
        "staff": ("n",), "layer": ("n",), "note": ("pname", "oct", "dur", "dots", "staff", "grace"),
        "chord": ("dur", "dots", "staff"), "rest": ("dur", "dots"), "space": ("dur", "dots"),
        "tuplet": ("num", "numbase"), "beam": (), "bTrem": (), "fTrem": (), "clef": clef_attrs,
    }

    def inputs(element):
        return tuple((tag, tuple(child.get(attr) for attr in attrs[tag]), inputs(child))
                     for child in element if isinstance(child.tag, str) and (tag := _local(child.tag)) in attrs)

    def clef_values(element, prefix=""):
        values = tuple(element.get(prefix + attr) for attr in clef_attrs[:4])
        return values if values[0] and values[1] else None

    clef_ids = {c.get(XML_ID): value for c in root.iter(f"{MEI}clef")
                if c.get(XML_ID) and (value := clef_values(c))}

    def clef_events(container, events, onset=Fraction(0), ratio=Fraction(1)):
        for element in container:
            if element.tag == f"{MEI}clef":
                clef = clef_values(element) or clef_ids.get(element.get("sameas", "").removeprefix("#"))
                if clef:
                    events.append((onset, clef))
            elif element.tag in (f"{MEI}beam", f"{MEI}bTrem", f"{MEI}fTrem", f"{MEI}tuplet"):
                scale = (Fraction(int(element.get("numbase", "2")), int(element.get("num", "3")))
                         if element.tag == f"{MEI}tuplet" else 1)
                onset = clef_events(element, events, onset, ratio * scale)
            elif element.tag in (f"{MEI}note", f"{MEI}chord", f"{MEI}rest", f"{MEI}space") and "grace" not in element.attrib:
                timed = element
                if element.tag == f"{MEI}chord" and not element.get("dur"):
                    member = element.find(f"{MEI}note")
                    if member is not None:
                        timed = member
                duration = VALID_DURS.get(timed.get("dur"), Fraction(0))
                onset += duration * (2 - Fraction(1, 2 ** int(timed.get("dots", "0")))) * ratio
        return onset

    active, measures = {}, {}
    for element in root.iter():
        if element.tag == f"{MEI}score":
            active.clear()
        elif element.tag == f"{MEI}scoreDef":
            for staff_def in element.iter(f"{MEI}staffDef"):
                child = staff_def.find(f"{MEI}clef")
                value = clef_values(child) if child is not None else clef_values(staff_def, "clef.")
                if staff_def.get("n") and value:
                    active[staff_def.get("n")] = value
        elif element.tag == f"{MEI}measure":
            entering = tuple(sorted(active.items()))
            changes = {}
            for staff in element.findall(f"{MEI}staff"):
                staff_n = staff.get("n")
                if not staff_n or staff.find(f".//{MEI}clef") is None:
                    continue
                events = []
                for layer in staff.findall(f"{MEI}layer"):
                    clef_events(layer, events)
                if events:
                    changes[staff_n] = tuple(dict.fromkeys(sorted(events, key=lambda event: event[0])))
                    active[staff_n] = changes[staff_n][-1][1]
            if mid := element.get(XML_ID):
                measures[mid] = (inputs(element), (entering, tuple(sorted(changes.items()))))
    return measures


def _clef_changed_measures(before, after, measure_ids):
    return [mid for mid in measure_ids if mid in before and mid in after and before[mid][1] != after[mid][1]]


def _judge_clef_changes(ng, before, after, page, mids, *, threshold, breve_threshold):
    """Compare printed positions for pitches whose staff positions shift under a clef edit."""
    if not mids:
        return []

    def score(root):
        return ng.score_notes(root, page, measure_ids=mids, threshold=threshold, breve_threshold=breve_threshold).by_measure_id

    def groups(bar):
        result = defaultdict(list)
        for note in bar.notes:
            key = (note.staff_n, note.layer_n, note.onset_q, note.pname, note.oct, note.dur)
            result[key].append(note)
        for notes in result.values():
            notes.sort(key=lambda note: note.encoded_pos)
        return result

    old, new = score(before), score(after)
    details = []
    for mid in mids:
        old_bar, new_bar = old.get(mid), new.get(mid)
        if old_bar is None or new_bar is None:
            details.append({"measure_id": mid, "status": "unscored", "reason": "clef_change_not_in_page_geometry"})
            continue
        old_notes, new_notes = groups(old_bar), groups(new_bar)
        shifts = [(a, b) for key in old_notes.keys() & new_notes.keys()
                  for a, b in zip(old_notes[key], new_notes[key]) if a.encoded_pos != b.encoded_pos]
        if not shifts:
            continue
        before_mean = fmean(a.score for a, _ in shifts)
        after_mean = fmean(b.score for _, b in shifts)
        bar_fit = fmean(n.score for n in new_bar.notes) >= fmean(n.score for n in old_bar.notes) - 0.005
        accepted = after_mean >= before_mean + 0.03 and bar_fit and not new_bar.flagged
        details.append({"measure_id": mid, "measure_n": new_bar.measure_n, "system": new_bar.system_index,
                        "status": "accept" if accepted else "hold",
                        "reason": ("clef_change_improved_and_supported" if accepted else
                                   f"m.{new_bar.measure_n} ({mid}): clef change unsupported ({before_mean:.3f} -> {after_mean:.3f})"),
                        "shifted_note_count": len(shifts)})
    return details


def apply_patch_file(
    mei_in: Path,
    ops: list[dict[str, Any]],
    *,
    mei_out: Path | None = None,
    strip_ppq: bool = True,
    regen_accid_ges: bool = True,
    position_gate: bool = False,
    position_page: Any = None,
    position_scan: Path | None = None,
    position_zones: Any = None,
    position_holds_path: Path | None = None,
    position_source: str = "stage3",
    position_threshold: float | None = None,
    position_breve_threshold: float | None = None,
    position_override_measure_ids: set[str] | None = None,
    enforce_conservation: bool | str = True,
) -> dict[str, Any]:
    """Load an MEI file, apply typed ops transactionally, optionally gate pitch edits optically, and write out.

    When ``position_gate`` is True (or ``position_page`` / ``position_scan`` is supplied),
    every pitch-modifying measure is checked via ``notehead_geometry.judge_edit(before, after, page)``.
    Any measure whose pitch edit is not supported by printed noteheads is held out of the
    applied patch and recorded in ``position_holds_path`` (default: ``<target_dir>/position_holds.json``).
    """
    original_text = mei_in.read_text(encoding="utf-8")
    root = ET.fromstring(original_text.encode("utf-8"))
    new_root, applied = apply_patch_ops(root, ops, enforce_conservation=enforce_conservation)

    target = mei_out or mei_in
    gate_summary: dict[str, Any] | None = None

    if position_gate or position_page is not None or position_scan is not None:
        from . import notehead_geometry as ng

        thr = ng.DEFAULT_THRESHOLD if position_threshold is None else float(position_threshold)
        b_thr = ng.DEFAULT_BREVE_THRESHOLD if position_breve_threshold is None else float(position_breve_threshold)
        overrides = position_override_measure_ids or set()
        multi = (position_page is None and position_scan is None
                 and len(root.findall(f".//{MEI}facsimile/{MEI}surface")) > 1)
        if multi and position_zones is not None:
            raise PatchError("position_zones require one explicit page or scan for a multi-surface MEI")
        if multi or overrides:
            before_staff = _measure_pitch_inputs(root)
            after_staff = _measure_pitch_inputs(new_root)
            candidates = [mid for mid in dict.fromkeys([*before_staff, *after_staff])
                          if mid not in overrides and before_staff.get(mid) != after_staff.get(mid)]
        pages = []
        details = []
        changed = []
        reasons = []
        if multi:
            owners = measure_surface_indices(root)
            grouped: dict[int | None, list[str]] = {}
            for mid in candidates:
                grouped.setdefault(owners.get(mid), []).append(mid)
            for index, mids in sorted(grouped.items(), key=lambda pair: pair[0] or 0):
                page = ng.load_page_for_mei(root, surface_index=index) if index is not None else None
                if page is None:
                    changed.extend(mids)
                    details.extend({"measure_id": mid, "surface_index": index, "status": "unscored",
                                    "reason": "scan_or_surface_unavailable"} for mid in mids)
                    reasons.append(f"surface {index}: scan or zones unavailable")
                else:
                    pages.append((index, page, mids))
        else:
            page = position_page
            if page is None:
                page = ng.load_page_for_mei(root, scan_path=position_scan, zones=position_zones)
            if page is None:
                raise PatchError(
                    f"position_gate enabled for {mei_in}, but no scan/zones could be resolved for optical verification."
                )
            pages.append((None, page, candidates if overrides else None))
        for index, page, mids in pages:
            judgment = ng.judge_edit(root, new_root, page, measure_ids=mids, threshold=thr, breve_threshold=b_thr)
            page_details = {detail["measure_id"]: detail for detail in judgment.details}
            pitch_changed = set(judgment.changed_measure_ids)
            page_changed = pitch_changed.copy()
            if multi:
                clef_mids = _clef_changed_measures(before_staff, after_staff, mids)
                for detail in _judge_clef_changes(ng, root, new_root, page, clef_mids,
                                                  threshold=thr, breve_threshold=b_thr):
                    mid = detail["measure_id"]
                    page_changed.add(mid)
                    if pitch := page_details.get(mid):
                        page_details[mid] = {**pitch, "clef_judgment": detail}
                        if detail["status"] != "accept":
                            page_details[mid].update(status=detail["status"], reason=detail["reason"])
                    else:
                        page_details[mid] = detail
            changed.extend(mid for mid in (mids if mids is not None else judgment.changed_measure_ids)
                           if mid in page_changed)
            if pitch_changed or not page_details:
                reasons.append(judgment.reason)
            if multi:
                reasons.extend(d.get("clef_judgment", d)["reason"] for d in page_details.values()
                               if "clef_judgment" in d or d["measure_id"] not in pitch_changed)
            details.extend({**d, "surface_index": index} if index is not None else d for d in page_details.values())
        reason = "; ".join(dict.fromkeys(reasons)) or "no_pitch_change"
        held_details = [d for d in details if d.get("status") != "accept"]
        held_mids = {str(d["measure_id"]) for d in held_details if d.get("measure_id")}

        if held_mids:
            by_id, parents, _ = _build_indexes(root)
            accepted_ops: list[dict[str, Any]] = []
            held_ops_by_mid: dict[str, list[dict[str, Any]]] = {}
            for op_spec in ops:
                t_mids = _op_target_measure_ids(op_spec, by_id, parents)
                held_hit = sorted(t_mids & held_mids)
                if held_hit:
                    held_ops_by_mid.setdefault(held_hit[0], []).append(op_spec)
                else:
                    accepted_ops.append(op_spec)

            # Re-apply only accepted ops cleanly onto original root
            new_root, applied = apply_patch_ops(root, accepted_ops, enforce_conservation=enforce_conservation)

            # Safety fallback: if a cross-measure op still mutated a held measure, hold the entire batch
            batch_fallback = False
            checked = set()
            accepted_staff = _measure_pitch_inputs(new_root) if multi else {}
            for _, page, mids in pages:
                recheck_mids = held_mids if mids is None else held_mids.intersection(mids)
                if recheck_mids:
                    checked.update(recheck_mids)
                    recheck = ng.judge_edit(root, new_root, page, measure_ids=recheck_mids,
                                            threshold=thr, breve_threshold=b_thr)
                    batch_fallback |= recheck.decision == "hold"
                    if multi:
                        clef_mids = _clef_changed_measures(before_staff, accepted_staff, recheck_mids)
                        batch_fallback |= any(
                            d["status"] != "accept" for d in _judge_clef_changes(
                                ng, root, new_root, page, clef_mids, threshold=thr, breve_threshold=b_thr)
                        )
            if unchecked := held_mids - checked:
                batch_fallback |= any(before_staff.get(mid) != accepted_staff.get(mid) for mid in unchecked)
            if batch_fallback:
                new_root = copy.deepcopy(root)
                applied = []

            holds_file = Path(position_holds_path) if position_holds_path is not None else (target.parent / "position_holds.json")
            hold_records = []
            for idx_d, d in enumerate(held_details):
                mid = str(d.get("measure_id") or "")
                rec_ops = (list(ops) if idx_d == 0 else []) if batch_fallback else held_ops_by_mid.get(mid, [])
                hold_records.append({
                    "source": position_source,
                    "mei_in": str(mei_in),
                    "mei_out": str(target),
                    "measure_id": mid,
                    "measure_n": str(d.get("measure_n") or ""),
                    "system": d.get("system"),
                    "reason": str(d.get("reason") or reason),
                    "ops": rec_ops,
                    "optical_details": d,
                })
            ng.append_position_holds(holds_file, hold_records)
            held_ops_count = len(ops) if batch_fallback else sum(len(v) for v in held_ops_by_mid.values())
            gate_summary = {
                "enabled": True,
                "decision": "partial_hold" if applied else "hold",
                "reason": reason,
                "changed_measure_ids": changed,
                "held_measure_ids": sorted(held_mids),
                "held_ops_count": held_ops_count,
                "holds_file": str(holds_file),
                "details": details,
            }
        else:
            gate_summary = {
                "enabled": True,
                "decision": "accept",
                "reason": reason,
                "changed_measure_ids": changed,
                "held_measure_ids": [],
                "held_ops_count": 0,
                "holds_file": None,
                "details": details,
            }

    xml_out = serialize_mei_with_pis(new_root, original_text=original_text)
    if strip_ppq:
        from camat.check_mei_consistency import strip_ppq_text
        xml_out, _ = strip_ppq_text(xml_out)

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(xml_out, encoding="utf-8")

    accid_summary = None
    if regen_accid_ges:
        import sys
        scripts_dir = Path(__file__).resolve().parents[1]
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import regenerate_accid_ges
        accid_summary = regenerate_accid_ges.write_work({"key": target.stem, "file": str(target.resolve())})

    result = {
        "input": str(mei_in),
        "output": str(target),
        "ops_applied": len(applied),
        "log": applied,
        "accid_ges": {
            "kept": accid_summary["kept"],
            "added": accid_summary["added"],
            "removed": accid_summary["removed"],
            "unresolved": len(accid_summary["unresolved"]),
        } if accid_summary else None,
    }
    if gate_summary is not None:
        result["position_gate"] = gate_summary
    return result
