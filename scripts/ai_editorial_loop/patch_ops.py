"""Transactional typed JSON patch operations for MEI 5.1 editorial repair.

Preserves existing @xml:id and @facs pointers whenever possible, and integrates
seamlessly with the compact per-voice DSL compiler for scrambled/dropped bars.
"""
from __future__ import annotations

import copy
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from statistics import fmean
from typing import Any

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


def _cleanup_dangling_controls(root: ET.Element, removed_ids: set[str]) -> int:
    """Remove <tie>, <slur>, <fermata> elements whose startid/endid pointed to removed IDs."""
    if not removed_ids:
        return 0
    removed = 0
    for parent in root.iter():
        to_drop: list[ET.Element] = []
        for ch in parent:
            tag = _local(ch.tag)
            if tag in ("tie", "slur", "fermata"):
                sid = (ch.get("startid") or "").removeprefix("#")
                eid = (ch.get("endid") or "").removeprefix("#")
                if (sid and sid in removed_ids) or (eid and eid in removed_ids):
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
        for existing in root.iter(f"{MEI}tie"):
            if (existing.get("startid") or "").removeprefix("#") == sid and (existing.get("endid") or "").removeprefix("#") == eid:
                return {"op": op, "tie_id": existing.get(XML_ID, ""), "duplicate": True}
        mid = op_spec.get("measure_id")
        measure = by_id.get(str(mid)) if mid else _enclosing(start_el, parents, "measure")
        if measure is None or _local(measure.tag) != "measure":
            raise PatchError(f"add_tie: enclosing measure not found for {sid!r}")
        tid = alloc.next_id("tie")
        ET.SubElement(measure, f"{MEI}tie", {XML_ID: tid, "startid": f"#{sid}", "endid": f"#{eid}"})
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
        if not count.isdigit() or not unit.isdigit():
            raise PatchError(f"set_meter: count={count!r}, unit={unit!r} must be digits")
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
            if stem_dir is not None and _local(el.tag) in ("note", "chord"):
                if stem_dir == "":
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
        sec.insert(idx, res.measure)
        return {
            "op": op,
            "measure_id": mid,
            "layer_durations": {f"{s}.{l}": (str(d) if d is not None else None) for (s, l), d in res.layer_durations.items()},
            "open_ties_out": res.open_ties_out,
            "open_ties_in": res.open_ties_in,
        }

    raise PatchError(f"Unknown patch operation: {op!r}")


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


def apply_patch_ops(root: ET.Element, ops: list[dict[str, Any]]) -> tuple[ET.Element, list[dict[str, Any]]]:
    """Transactionally apply a list of typed patch ops to an MEI root element.

    Returns ``(new_root, applied_log)``. Automatically reconciles open cross-bar
    ties emitted by ``replace_measure_dsl`` / ``replace_layer_dsl`` across
    adjacent measures (including across ``<sb/>`` and ``<pb/>``). On any error,
    raises ``PatchError`` without mutating the input ``root``.
    """
    working = copy.deepcopy(root)
    log: list[dict[str, Any]] = []
    for idx, op_spec in enumerate(ops, start=1):
        entry = _apply_one_op(working, op_spec, idx)
        log.append(entry)
    _reconcile_cross_bar_ties(working, log)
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


def _op_target_measure_id(
    op_spec: dict[str, Any],
    by_id: dict[str, ET.Element],
    parents: dict[ET.Element, ET.Element],
) -> str | None:
    """Resolve the enclosing ``<measure @xml:id>`` affected by a typed patch op."""
    mid = op_spec.get("measure_id")
    if mid:
        return str(mid)
    for key in ("note_id", "target_id", "event_id", "id", "startid", "endid", "element_id", "annot_id"):
        val = op_spec.get(key)
        if not val:
            continue
        xid = str(val).removeprefix("#")
        el = by_id.get(xid)
        if el is not None:
            m_el = _enclosing(el, parents, "measure")
            if m_el is not None and m_el.get(XML_ID):
                return str(m_el.get(XML_ID))
    return None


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
) -> dict[str, Any]:
    """Load an MEI file, apply typed ops transactionally, optionally gate pitch edits optically, and write out.

    When ``position_gate`` is True (or ``position_page`` / ``position_scan`` is supplied),
    every pitch-modifying measure is checked via ``notehead_geometry.judge_edit(before, after, page)``.
    Any measure whose pitch edit is not supported by printed noteheads is held out of the
    applied patch and recorded in ``position_holds_path`` (default: ``<target_dir>/position_holds.json``).
    """
    original_text = mei_in.read_text(encoding="utf-8")
    root = ET.fromstring(original_text.encode("utf-8"))
    new_root, applied = apply_patch_ops(root, ops)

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
                t_mid = _op_target_measure_id(op_spec, by_id, parents)
                if t_mid and t_mid in held_mids:
                    held_ops_by_mid.setdefault(t_mid, []).append(op_spec)
                else:
                    accepted_ops.append(op_spec)

            # Re-apply only accepted ops cleanly onto original root
            new_root, applied = apply_patch_ops(root, accepted_ops)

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
