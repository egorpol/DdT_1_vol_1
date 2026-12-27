#!/usr/bin/env python3
"""Generate and score blinded planted-error calibration copies for the Review Workbench."""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.edition_config import load_edition_config
from edition_pipeline.fingerprints import sha256_file, sha256_json
from edition_pipeline.receipts import atomic_write_json
from edition_pipeline.review_status import (
    CALIBRATION_STORAGE_PREFIX_BASE,
    compute_mei_review_targets,
    score_calibration_bundle,
)
from review_server import PACKET_SLUG

MEI_NS = "http://www.music-encoding.org/ns/mei"
MEI = f"{{{MEI_NS}}}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
ERROR_TYPES = ("pitch_step", "accidental", "duration", "tie", "missing_note")
PITCHES = ("c", "d", "e", "f", "g", "a", "b")
_DEFAULT_PATHS = load_edition_config(ROOT).paths
FORBIDDEN_OUT_PARTS = (
    _DEFAULT_PATHS.final_dir,
    "validation/provenance",
    "validation/remediation",
)
TRACKED_MANIFESTS = {
    _DEFAULT_PATHS.editorial_works,
    _DEFAULT_PATHS.works_manifest,
    _DEFAULT_PATHS.profile,
    "validation/review_status.json",
}
SPOILER_STRINGS = ("calibration_key", "planted", "error_type")
DUR_ORDER = ("maxima", "long", "breve", "1", "2", "4", "8", "16", "32", "64", "128")

ET.register_namespace("", MEI_NS)


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


_WORK_KEY_RE = re.compile(r"^[a-z0-9_]+$")
_XML_ID_RE = re.compile(r"^[a-z][a-z0-9]{6}$")


def _is_lexically_within(candidate: Path, base: Path) -> bool:
    try:
        candidate.relative_to(base)
        return True
    except ValueError:
        return False


def _refuse_out_dir(out_dir: Path, root: Path) -> None:
    out_dir = Path(out_dir)
    root_raw = Path(root)
    root_abs = root_raw if root_raw.is_absolute() else (Path.cwd() / root_raw)
    root_resolved = root_raw.resolve()
    raw_abs = out_dir if out_dir.is_absolute() else (Path.cwd() / out_dir)
    if out_dir.is_symlink() or raw_abs.is_symlink():
        raise SystemExit(f"Calibration --out-dir must not be a symlink: {out_dir}")
    cursor = raw_abs
    seen: set[Path] = set()
    while True:
        if cursor in seen:
            break
        seen.add(cursor)
        if cursor.is_symlink():
            inside_repo_lexically = (
                _is_lexically_within(cursor, root_abs) or _is_lexically_within(cursor, root_resolved)
            )
            resolves_into_repo = _is_lexically_within(cursor.resolve(), root_resolved)
            if inside_repo_lexically or resolves_into_repo:
                raise SystemExit(f"Calibration --out-dir traverses a symlink component: {cursor}")
        if cursor.parent == cursor:
            break
        cursor = cursor.parent
    if out_dir.exists():
        if out_dir.is_symlink() or not out_dir.is_dir():
            raise SystemExit(f"Calibration --out-dir must be a real directory: {out_dir}")
        if any(out_dir.iterdir()):
            raise SystemExit(f"Calibration --out-dir must not already exist or must be empty: {out_dir}")
    resolved = out_dir.resolve()
    paths = load_edition_config(root_resolved).paths
    for part in (*FORBIDDEN_OUT_PARTS, paths.final_dir):
        forbidden = (root_resolved / part).resolve()
        if resolved == forbidden or forbidden in resolved.parents or resolved == root_resolved:
            raise SystemExit(f"Refusing calibration --out-dir inside protected path: {resolved}")
    for manifest in TRACKED_MANIFESTS | {paths.editorial_works, paths.works_manifest, paths.profile}:
        if resolved == (root_resolved / manifest).resolve():
            raise SystemExit(f"Refusing to overwrite tracked manifest {manifest}")


def _assert_work_key(work_key: str) -> str:
    if not isinstance(work_key, str) or not _WORK_KEY_RE.fullmatch(work_key):
        raise SystemExit(f"Invalid work key {work_key!r}")
    return work_key


def _assert_dest_inside(dest: Path, out_dir: Path, source: Path) -> Path:
    resolved_out = out_dir.resolve()
    resolved_dest = dest.resolve()
    try:
        resolved_dest.relative_to(resolved_out)
    except ValueError as exc:
        raise SystemExit(f"Calibration destination escapes --out-dir: {dest}") from exc
    if source.exists() and resolved_dest == source.resolve():
        raise SystemExit(f"Calibration destination aliases source MEI: {source}")
    return dest


def _clef_token_from_node(node: ET.Element, clef_by_id: dict[str, ET.Element] | None = None) -> str:
    sameas = (node.get("sameas") or "").lstrip("#")
    if sameas and clef_by_id and sameas in clef_by_id:
        node = clef_by_id[sameas]
    shape = (node.get("shape") or "").upper()
    line = node.get("line") or ""
    return f"{shape}{line}" if (shape or line) else ""


def _index_clef_ids(root: ET.Element) -> dict[str, ET.Element]:
    indexed: dict[str, ET.Element] = {}
    for node in root.iter():
        if isinstance(node.tag, str) and _local(node.tag) == "clef":
            xid = node.get(XML_ID)
            if xid:
                indexed[xid] = node
    return indexed


def _initial_score_clefs(root: ET.Element, clef_by_id: dict[str, ET.Element]) -> dict[str, str]:
    clefs: dict[str, str] = {}
    score = root.find(f".//{MEI}score")
    if score is None:
        return clefs
    score_def = None
    for child in list(score):
        if isinstance(child.tag, str) and _local(child.tag) == "scoreDef":
            score_def = child
            break
    if score_def is None:
        return clefs
    for staff_def in score_def.iter(f"{MEI}staffDef"):
        n = staff_def.get("n") or ""
        token = ""
        nested = staff_def.find(f"{MEI}clef")
        if nested is not None:
            token = _clef_token_from_node(nested, clef_by_id)
        if not token:
            shape = (staff_def.get("clef.shape") or "").upper()
            line = staff_def.get("clef.line") or ""
            token = f"{shape}{line}" if (shape or line) else ""
        if n and token:
            clefs[n] = token
    return clefs


def _staff_clef_map(root: ET.Element) -> dict[str, str]:
    return _initial_score_clefs(root, _index_clef_ids(root))


def _clef_group(clef: str) -> str:
    return "c_clef" if clef.startswith("C") else "g_f_clef"


def _update_clef_from_measure(clefs: dict[str, str], measure: ET.Element) -> None:
    for staff in measure.findall(f"{MEI}staff"):
        n = staff.get("n") or ""
        for node in staff.iter():
            if _local(node.tag) == "clef":
                shape = (node.get("shape") or "").upper()
                line = node.get("line") or ""
                if n:
                    clefs[n] = f"{shape}{line}"


def _shift_pitch(pname: str, octv: int, steps: int) -> tuple[str, int]:
    idx = PITCHES.index(pname.lower())
    absolute = octv * 7 + idx + steps
    new_oct, new_idx = divmod(absolute, 7)
    return PITCHES[new_idx], new_oct


def _note_summary(note: ET.Element) -> str:
    tag = _local(note.tag)
    return (
        f"{tag} pname={note.get('pname')} oct={note.get('oct')} dur={note.get('dur')} "
        f"dots={note.get('dots')} accid={note.get('accid')}"
    )


def _layer_events(layer: ET.Element) -> list[ET.Element]:
    return [item["el"] for item in _timed_events(layer)]


def _timed_events(container: ET.Element) -> list[dict[str, Any]]:
    """Time-ordered events, recursing into beam/tuplet and keeping container identity."""
    events: list[dict[str, Any]] = []
    for child in list(container):
        if not isinstance(child.tag, str):
            continue
        tag = _local(child.tag)
        if tag in {"beam", "tuplet"}:
            nested = _timed_events(child)
            for item in nested:
                item["nested"] = True
            events.extend(nested)
        elif tag == "chord":
            events.append({
                "kind": "chord",
                "el": child,
                "notes": [n for n in list(child) if isinstance(n.tag, str) and _local(n.tag) == "note"],
                "container": container,
                "nested": _local(container.tag) in {"beam", "tuplet"},
            })
        elif tag in {"note", "rest", "space", "mRest", "beatRpt", "halfmRpt"}:
            events.append({
                "kind": tag,
                "el": child,
                "notes": [child] if tag == "note" else [],
                "container": container,
                "nested": _local(container.tag) in {"beam", "tuplet"},
            })
    return events


def _dur_value(el: ET.Element) -> float:
    raw = (el.get("dur") or "").strip()
    mapping = {
        "maxima": 32.0, "long": 16.0, "breve": 8.0, "1": 4.0, "2": 2.0, "4": 1.0,
        "8": 0.5, "16": 0.25, "32": 0.125, "64": 0.0625, "128": 0.03125,
    }
    base = mapping.get(raw, 0.0)
    dots = el.get("dots") or "0"
    try:
        n_dots = int(dots)
    except ValueError:
        n_dots = 0
    extra = 0.0
    add = base / 2.0
    for _ in range(max(0, n_dots)):
        extra += add
        add /= 2.0
    return base + extra


def _container_duration(container: ET.Element) -> float:
    return round(sum(_dur_value(item["el"]) for item in _timed_events(container)), 6)


def _existing_ids(root: ET.Element) -> set[str]:
    ids: set[str] = set()
    for node in root.iter():
        if isinstance(node.tag, str):
            xid = node.get(XML_ID)
            if xid:
                ids.add(xid)
    return ids


def _alloc_xml_id(rng: random.Random, used: set[str]) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    for _ in range(10000):
        chars = [rng.choice("abcdefghijklmnopqrstuvwxyz")]
        chars.extend(rng.choice(alphabet) for _ in range(6))
        xid = "".join(chars)
        if xid not in used and _XML_ID_RE.fullmatch(xid):
            used.add(xid)
            return xid
    raise RuntimeError("Unable to allocate a unique calibration xml:id")


def _written_accid(note: ET.Element) -> str | None:
    child = note.find(f"{MEI}accid")
    if child is not None and child.get("accid"):
        return child.get("accid")
    return note.get("accid")


def _set_child_accid(note: ET.Element, value: str | None, rng: random.Random, used: set[str]) -> None:
    if "accid" in note.attrib:
        del note.attrib["accid"]
    child = note.find(f"{MEI}accid")
    if value is None:
        if child is not None:
            note.remove(child)
        return
    if child is None:
        child = ET.Element(f"{MEI}accid")
        child.set(XML_ID, _alloc_xml_id(rng, used))
        note.insert(0, child)
    elif not child.get(XML_ID):
        child.set(XML_ID, _alloc_xml_id(rng, used))
    child.set("accid", value)


def _referenced_control_ids(root: ET.Element) -> set[str]:
    """Return every xml:id referenced via startid/endid/plist/sameas/synch/corresp on any element."""
    refs: set[str] = set()
    ref_attrs = ("startid", "endid", "plist", "sameas", "synch", "corresp")
    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        self_id = node.get(XML_ID) or ""
        for attr in ref_attrs:
            raw = node.get(attr)
            if not raw:
                continue
            for token in raw.split():
                if token.startswith("#"):
                    target = token[1:]
                    if target and target != self_id:
                        refs.add(target)
    return refs


def _is_tied(root: ET.Element, note_id: str) -> bool:
    for tie in root.iter(f"{MEI}tie"):
        refs = " ".join(tie.attrib.values())
        if note_id and f"#{note_id}" in refs:
            return True
    return False


def _collect_candidates(mei_path: Path, work_key: str) -> list[dict[str, Any]]:
    tree = ET.parse(mei_path)
    root = tree.getroot()
    targets = compute_mei_review_targets(mei_path)
    measure_index: dict[str, dict[str, Any]] = {}
    for page in targets["pages"]:
        for system in page["systems"]:
            for mid, mn in zip(system["measure_ids"], system["measure_ns"]):
                measure_index[mid] = {
                    "surface_index": page["surface_index"],
                    "printed_page": page["printed_page"],
                    "system": system["system"],
                    "measure_n": mn,
                }
    clef_by_id = _index_clef_ids(root)
    clefs = _initial_score_clefs(root, clef_by_id)
    referenced_ids = _referenced_control_ids(root)
    note_clef: dict[str, str] = {}
    candidates: list[dict[str, Any]] = []
    section = root.find(f".//{MEI}section")
    if section is None:
        return candidates

    def _apply_staff_clef(staff_def: ET.Element) -> None:
        n = staff_def.get("n") or ""
        token = ""
        nested = staff_def.find(f"{MEI}clef")
        if nested is not None:
            token = _clef_token_from_node(nested, clef_by_id)
        if not token:
            shape = (staff_def.get("clef.shape") or "").upper()
            line = staff_def.get("clef.line") or ""
            token = f"{shape}{line}" if (shape or line) else ""
        if n and token:
            clefs[n] = token

    def _record_layer_clefs(node: ET.Element, staff_n: str) -> None:
        for child in list(node):
            if not isinstance(child.tag, str):
                continue
            tag = _local(child.tag)
            if tag == "clef":
                token = _clef_token_from_node(child, clef_by_id)
                if staff_n and token:
                    clefs[staff_n] = token
            elif tag in {"beam", "tuplet", "layer", "chord"}:
                if tag == "chord":
                    for note in child.findall(f"{MEI}note"):
                        nid = note.get(XML_ID) or ""
                        if nid:
                            note_clef[nid] = clefs.get(staff_n, "")
                _record_layer_clefs(child, staff_n)
            elif tag == "note":
                nid = child.get(XML_ID) or ""
                if nid:
                    note_clef[nid] = clefs.get(staff_n, "")

    def _walk_context(node: ET.Element) -> None:
        for child in list(node):
            if not isinstance(child.tag, str):
                continue
            tag = _local(child.tag)
            if tag == "scoreDef":
                _walk_context(child)
            elif tag == "staffDef":
                _apply_staff_clef(child)
            elif tag in {"staffGrp", "grpSym", "section"}:
                _walk_context(child)

    def _cand_base(measure: ET.Element, meta: dict[str, Any], group: str, staff_n: str) -> dict[str, Any]:
        return {
            "work_key": work_key,
            "measure_id": measure.get(XML_ID) or "",
            "measure_n": meta.get("measure_n") or measure.get("n") or "",
            "surface_index": meta.get("surface_index"),
            "printed_page": meta.get("printed_page"),
            "system": meta.get("system"),
            "clef_group": group,
            "staff_n": staff_n,
        }

    for child in list(section):
        if not isinstance(child.tag, str):
            continue
        tag = _local(child.tag)
        if tag == "scoreDef":
            _walk_context(child)
            continue
        if tag == "staffDef":
            _apply_staff_clef(child)
            continue
        if tag != "measure":
            continue
        measure = child
        mid = measure.get(XML_ID) or ""
        meta = measure_index.get(mid, {})
        for staff in measure.findall(f"{MEI}staff"):
            staff_n = staff.get("n") or ""
            for layer in staff.findall(f"{MEI}layer"):
                _record_layer_clefs(layer, staff_n)
            for layer in staff.findall(f"{MEI}layer"):
                events = _timed_events(layer)
                notes = [el for el in layer.iter(f"{MEI}note")]
                chord_notes = set()
                for item in events:
                    if item["kind"] == "chord":
                        chord_notes.update(item["notes"])
                for note in notes:
                    nid = note.get(XML_ID) or ""
                    group = _clef_group(note_clef.get(nid) or clefs.get(staff_n, ""))
                    base = _cand_base(measure, meta, group, staff_n)
                    if note.get("pname") and note.get("oct"):
                        candidates.append({**base, "error_type": "pitch_step", "note_id": nid})
                    candidates.append({**base, "error_type": "accidental", "note_id": nid})
                    if note in chord_notes:
                        parent = next(item["el"] for item in events if item["kind"] == "chord" and note in item["notes"])
                        if nid and nid not in referenced_ids and len(parent.findall(f"{MEI}note")) >= 2:
                            candidates.append({
                                **base, "error_type": "missing_note",
                                "note_id": nid, "mode": "chord",
                            })
                    elif nid and nid not in referenced_ids:
                        candidates.append({
                            **base, "error_type": "missing_note",
                            "note_id": nid, "mode": "rest",
                        })
                group = _clef_group(clefs.get(staff_n, ""))
                for left, right in zip(events, events[1:]):
                    if left.get("container") is not right.get("container"):
                        continue
                    if left["kind"] not in {"note", "rest", "chord"} or right["kind"] not in {"note", "rest", "chord"}:
                        continue
                    left_id = left["el"].get(XML_ID) or ""
                    if left_id and left_id in note_clef:
                        group = _clef_group(note_clef[left_id])
                    if left["el"].get("dur") and right["el"].get("dur") and left["el"].get("dur") != right["el"].get("dur"):
                        if left["el"].get(XML_ID) and right["el"].get(XML_ID):
                            candidates.append({
                                **_cand_base(measure, meta, group, staff_n),
                                "error_type": "duration",
                                "left_id": left["el"].get(XML_ID) or "",
                                "right_id": right["el"].get(XML_ID) or "",
                                "mode": "swap",
                            })
                    pair = (
                        (left["el"].get("dur"), left["el"].get("dots") or "0"),
                        (right["el"].get("dur"), right["el"].get("dots") or "0"),
                    )
                    if pair in {(("4", "1"), ("8", "0")), (("4", "0"), ("4", "0")), (("8", "0"), ("4", "1"))}:
                        if left["el"].get(XML_ID) and right["el"].get(XML_ID):
                            candidates.append({
                                **_cand_base(measure, meta, group, staff_n),
                                "error_type": "duration",
                                "left_id": left["el"].get(XML_ID) or "",
                                "right_id": right["el"].get(XML_ID) or "",
                                "mode": "dotted",
                            })
                for left, right in zip(events, events[1:]):
                    if left.get("container") is not right.get("container"):
                        continue
                    left_notes = left["notes"]
                    right_notes = right["notes"]
                    if left["kind"] == "chord" and right["kind"] == "chord":
                        for ln in left_notes:
                            for rn in right_notes:
                                if ln.get("pname") == rn.get("pname") and ln.get("oct") == rn.get("oct"):
                                    if ln.get(XML_ID) and rn.get(XML_ID) and not _is_tied(root, ln.get(XML_ID)) and not _is_tied(root, rn.get(XML_ID)):
                                        group = _clef_group(note_clef.get(ln.get(XML_ID) or "") or clefs.get(staff_n, ""))
                                        candidates.append({
                                            **_cand_base(measure, meta, group, staff_n),
                                            "error_type": "tie",
                                            "left_id": ln.get(XML_ID) or "",
                                            "right_id": rn.get(XML_ID) or "",
                                            "mode": "insert",
                                        })
                    elif left["kind"] == "note" and right["kind"] == "note":
                        ln, rn = left["el"], right["el"]
                        if ln.get("pname") == rn.get("pname") and ln.get("oct") == rn.get("oct"):
                            if ln.get(XML_ID) and rn.get(XML_ID) and not _is_tied(root, ln.get(XML_ID)) and not _is_tied(root, rn.get(XML_ID)):
                                group = _clef_group(note_clef.get(ln.get(XML_ID) or "") or clefs.get(staff_n, ""))
                                candidates.append({
                                    **_cand_base(measure, meta, group, staff_n),
                                    "error_type": "tie",
                                    "left_id": ln.get(XML_ID) or "",
                                    "right_id": rn.get(XML_ID) or "",
                                    "mode": "insert",
                                })
        for tie in measure.iter(f"{MEI}tie"):
            start = (tie.get("startid") or "").lstrip("#")
            note = None
            staff_n = ""
            for node in root.iter(f"{MEI}note"):
                if node.get(XML_ID) == start:
                    note = node
                    break
            if note is not None:
                for staff in root.iter(f"{MEI}staff"):
                    if note in list(staff.iter()):
                        staff_n = staff.get("n") or ""
                        break
            group = _clef_group(note_clef.get(start) or clefs.get(staff_n, ""))
            candidates.append({
                **_cand_base(measure, meta, group, staff_n),
                "error_type": "tie",
                "tie_id": tie.get(XML_ID) or "",
                "mode": "delete",
            })
    return candidates


def _find_by_id(root: ET.Element, xml_id: str) -> ET.Element | None:
    if not xml_id:
        return None
    for node in root.iter():
        if isinstance(node.tag, str) and node.get(XML_ID) == xml_id:
            return node
    return None


def _parent_map(root: ET.Element) -> dict[ET.Element, ET.Element]:
    mapping: dict[ET.Element, ET.Element] = {}
    for parent in root.iter():
        for child in list(parent):
            mapping[child] = parent
    return mapping


def _apply_candidate(mei_path: Path, cand: dict[str, Any], rng: random.Random) -> dict[str, Any] | None:
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    tree = ET.parse(mei_path, parser=parser)
    root = tree.getroot()
    used_ids = _existing_ids(root)
    measure = _find_by_id(root, cand["measure_id"])
    if measure is None:
        return None
    before = ET.tostring(measure, encoding="unicode")
    description = ""
    error_type = cand["error_type"]
    if error_type == "pitch_step":
        note = _find_by_id(root, cand.get("note_id") or "")
        if note is None or not note.get("pname") or not note.get("oct"):
            return None
        steps = rng.choice((-2, -1, 1, 2))
        new_pname, new_oct = _shift_pitch(note.get("pname"), int(note.get("oct")), steps)
        old = _note_summary(note)
        note.set("pname", new_pname)
        note.set("oct", str(new_oct))
        description = f"pitch_step {steps:+d} {old} -> {_note_summary(note)}"
    elif error_type == "accidental":
        note = _find_by_id(root, cand.get("note_id") or "")
        if note is None:
            return None
        current = _written_accid(note)
        old = _note_summary(note)
        if current:
            action = rng.choice(("remove", "flip"))
            if action == "remove":
                _set_child_accid(note, None, rng, used_ids)
            else:
                flipped = {"s": "f", "f": "s", "ss": "ff", "ff": "ss", "n": "s"}.get(current, "s")
                _set_child_accid(note, flipped, rng, used_ids)
        else:
            added = rng.choice(("s", "f"))
            _set_child_accid(note, added, rng, used_ids)
        if note.get("accid"):
            return None
        description = f"accidental {old} -> {_note_summary(note)}"
    elif error_type == "duration":
        left = _find_by_id(root, cand.get("left_id") or "")
        right = _find_by_id(root, cand.get("right_id") or "")
        if left is None or right is None:
            return None
        parents = _parent_map(root)
        if parents.get(left) is None or parents.get(left) is not parents.get(right):
            return None
        container = parents[left]
        before_dur = _container_duration(container)
        old = f"{_note_summary(left)} | {_note_summary(right)}"
        if cand.get("mode") == "dotted":
            pair = ((left.get("dur"), left.get("dots") or "0"), (right.get("dur"), right.get("dots") or "0"))
            if pair == (("4", "1"), ("8", "0")):
                left.set("dur", "4"); left.attrib.pop("dots", None)
                right.set("dur", "4"); right.attrib.pop("dots", None)
            elif pair == (("8", "0"), ("4", "1")):
                left.set("dur", "4"); left.attrib.pop("dots", None)
                right.set("dur", "4"); right.attrib.pop("dots", None)
            else:
                left.set("dur", "4"); left.set("dots", "1")
                right.set("dur", "8"); right.attrib.pop("dots", None)
        else:
            ld, rd = left.get("dur"), right.get("dur")
            ldots, rdots = left.get("dots"), right.get("dots")
            if ld:
                right.set("dur", ld)
            if rd:
                left.set("dur", rd)
            if ldots:
                right.set("dots", ldots)
            else:
                right.attrib.pop("dots", None)
            if rdots:
                left.set("dots", rdots)
            else:
                left.attrib.pop("dots", None)
        if abs(_container_duration(container) - before_dur) > 1e-6:
            return None
        description = f"duration {old} -> {_note_summary(left)} | {_note_summary(right)}"
    elif error_type == "tie":
        if cand.get("mode") == "delete":
            tie = None
            for node in measure.iter(f"{MEI}tie"):
                if not cand.get("tie_id") or node.get(XML_ID) == cand.get("tie_id"):
                    tie = node
                    break
            if tie is None:
                return None
            parents = _parent_map(root)
            parent = parents.get(tie)
            if parent is None:
                return None
            parent.remove(tie)
            description = "tie deleted"
        else:
            left_id, right_id = cand.get("left_id"), cand.get("right_id")
            if not left_id or not right_id:
                return None
            left = _find_by_id(root, left_id)
            right = _find_by_id(root, right_id)
            if left is None or right is None:
                return None
            if left.get("pname") != right.get("pname") or left.get("oct") != right.get("oct"):
                return None
            tie = ET.Element(
                f"{MEI}tie",
                {
                    XML_ID: _alloc_xml_id(rng, used_ids),
                    "startid": f"#{left_id}",
                    "endid": f"#{right_id}",
                },
            )
            measure.append(tie)
            description = f"tie inserted #{left_id} -> #{right_id}"
    elif error_type == "missing_note":
        note_id = cand.get("note_id") or ""
        note = _find_by_id(root, note_id)
        if note is None:
            return None
        referenced_ids = _referenced_control_ids(root)
        if note_id and note_id in referenced_ids:
            return None
        parents = _parent_map(root)
        parent = parents.get(note)
        if parent is None:
            return None
        old = _note_summary(note)
        if cand.get("mode") == "chord" and _local(parent.tag) == "chord":
            parent_id = parent.get(XML_ID) or ""
            if len(parent.findall(f"{MEI}note")) == 2 and parent_id and parent_id in referenced_ids:
                return None
            before_dur = _container_duration(parents.get(parent) or parent)
            host = parents.get(parent) or parent
            parent.remove(note)
            remaining = parent.findall(f"{MEI}note")
            if len(remaining) == 1:
                only = remaining[0]
                grand = parents.get(parent)
                if grand is not None:
                    idx = list(grand).index(parent)
                    grand.remove(parent)
                    if parent.get("dur") and not only.get("dur"):
                        only.set("dur", parent.get("dur"))
                    if parent.get("dots") and not only.get("dots"):
                        only.set("dots", parent.get("dots"))
                    grand.insert(idx, only)
            if abs(_container_duration(host) - before_dur) > 1e-6:
                return None
            description = f"missing_note removed from chord {old}"
        else:
            if _local(parent.tag) == "chord":
                return None
            rest = ET.Element(f"{MEI}rest")
            rest.set(XML_ID, _alloc_xml_id(rng, used_ids))
            if note.get("dur"):
                rest.set("dur", note.get("dur"))
            if note.get("dots"):
                rest.set("dots", note.get("dots"))
            idx = list(parent).index(note)
            parent.remove(note)
            parent.insert(idx, rest)
            description = f"missing_note replaced {old} with rest"
    else:
        return None
    after = ET.tostring(measure, encoding="unicode")
    if before == after:
        return None
    tree.write(mei_path, encoding="utf-8", xml_declaration=True)
    return {
        **{k: cand.get(k) for k in (
            "work_key", "measure_id", "measure_n", "surface_index", "printed_page", "system",
            "error_type", "clef_group",
        )},
        "description": description,
        "before_summary": before[:240],
        "after_summary": after[:240],
    }


def _regen_accid(mei_path: Path) -> dict[str, Any]:
    import regenerate_accid_ges
    result = regenerate_accid_ges.write_work({"key": mei_path.stem, "file": str(mei_path)})
    if not isinstance(result, dict):
        raise RuntimeError(f"accid.ges regeneration returned no result for {mei_path}")
    return result


def _xml_ok(mei_path: Path) -> bool:
    try:
        ET.parse(mei_path)
        return True
    except ET.ParseError:
        return False


def _verovio_ok(mei_path: Path) -> bool:
    try:
        from ai_editorial_loop.render import render_mei_page_and_crops
    except Exception:
        return False
    tmp = Path(tempfile.mkdtemp(prefix="cal-render-"))
    try:
        result = render_mei_page_and_crops(mei_path, tmp, prefix=mei_path.stem, render_measures=False)
        page_svgs = result.get("page_svgs") or []
        if not page_svgs:
            return False
        for svg in page_svgs:
            path = Path(svg)
            if not path.is_file() or path.stat().st_size <= 0:
                return False
            if "Leipzig" in path.read_text(encoding="utf-8", errors="replace"):
                return False
        return True
    except Exception:
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _pick_stratified(candidates: list[dict[str, Any]], count: int, rng: random.Random) -> list[dict[str, Any]]:
    by_type: dict[str, list[dict[str, Any]]] = {name: [] for name in ERROR_TYPES}
    for cand in candidates:
        by_type.setdefault(cand["error_type"], []).append(cand)
    for bucket in by_type.values():
        rng.shuffle(bucket)
        c_clef = [c for c in bucket if c.get("clef_group") == "c_clef"]
        gf = [c for c in bucket if c.get("clef_group") != "c_clef"]
        bucket[:] = []
        while c_clef or gf:
            if c_clef:
                bucket.append(c_clef.pop())
            if gf:
                bucket.append(gf.pop())
    chosen: list[dict[str, Any]] = []
    used_measures: set[tuple[str, str]] = set()
    idx = {name: 0 for name in ERROR_TYPES}
    while len(chosen) < count:
        progressed = False
        for name in ERROR_TYPES:
            bucket = by_type.get(name) or []
            while idx[name] < len(bucket):
                cand = bucket[idx[name]]
                idx[name] += 1
                key = (cand["work_key"], cand["measure_id"])
                if key in used_measures:
                    continue
                chosen.append(cand)
                used_measures.add(key)
                progressed = True
                break
            if len(chosen) >= count:
                break
        if not progressed:
            break
    return chosen


def _render_blind_workbenches(out_dir: Path, run_id: str, mutated: dict[str, Path], root: Path) -> None:
    from ai_editorial_loop.context_bundle import build_page_system_bundles
    from ai_editorial_loop.render import render_mei_page_and_crops
    from ai_editorial_loop.review_3pane import build_3pane_review_html, extract_edited_mei_details
    import build_review_index as bri
    import render_3pane_review as r3

    workbench = out_dir / "workbench"
    _assert_dest_inside(workbench, out_dir, Path("/nonexistent-calibration-source"))
    workbench.mkdir(parents=True, exist_ok=True)
    prefix = f"{CALIBRATION_STORAGE_PREFIX_BASE}{run_id}:"
    api_path = f"/api/calibration-state?run={run_id}"
    cfg = load_edition_config(root)
    pages_meta = []
    for work_key, mei_path in mutated.items():
        render_dir = out_dir / "renders" / work_key
        _assert_dest_inside(render_dir, out_dir, mei_path)
        edited = render_mei_page_and_crops(mei_path, render_dir, prefix=work_key, render_measures=True)
        mei_root = ET.parse(mei_path).getroot()
        surfaces = mei_root.findall(f".//{MEI}facsimile/{MEI}surface")
        for page_idx, surf in enumerate(surfaces, start=1):
            graphic = surf.find(f"{MEI}graphic")
            target = graphic.get("target", "") if graphic is not None else ""
            number = cfg.parse_page_number(target)
            bsb_stem = cfg.page_stem(number) if number is not None else f"{work_key}_p{page_idx}"
            printed = cfg.printed_page(number) if number is not None else page_idx
            zone_systems = bri._extract_surface_zone_systems(mei_root, surf, page_idx)
            page_sys = [dict(s) for s in edited.get("systems", []) if int(s.get("page", 1)) == page_idx]
            for local_idx, system in enumerate(page_sys, start=1):
                system["system"] = local_idx
            facs_crops = None
            local_scan = cfg.img_path(root, bsb_stem)
            if local_scan.is_file() and zone_systems:
                facs_crops = r3._crop_surface(surf, local_scan, zone_systems, render_dir, bsb_stem)
            bundles = build_page_system_bundles(
                mei_path, printed_page=printed, bsb_stem=bsb_stem, zone_systems=zone_systems,
                facs_crops=facs_crops, verovio_crops={**edited, "systems": page_sys}, gate_report={"passed": True},
            )
            m_mei, m_ev, s_mei, s_ev = extract_edited_mei_details(mei_path, bundles)
            out_html = workbench / f"review_{work_key}_p{page_idx:02d}.html"
            _assert_dest_inside(out_html, out_dir, mei_path)
            _assert_dest_inside(render_dir / "placeholder", out_dir, mei_path)
            build_3pane_review_html(
                title=f"Calibration · {work_key} p.{page_idx}",
                bsb_stem=bsb_stem,
                printed_page=printed,
                bundles=bundles,
                raw_crops=None,
                edited_crops={**edited, "systems": page_sys},
                facs_crops=facs_crops,
                raw_dsl_by_measure={},
                gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
                out_html=out_html,
                edited_mei_path=mei_path,
                edited_mei_by_measure=m_mei,
                events_by_measure=m_ev,
                edited_mei_by_system=s_mei,
                events_by_system=s_ev,
                surface_index=page_idx,
                unit_id=mei_path.stem,
                render_mode="work",
                storage_prefix=prefix,
                api_path=api_path,
                calibration_mode=True,
            )
            html_text = out_html.read_text(encoding="utf-8")
            for spoiler in SPOILER_STRINGS:
                if spoiler in html_text:
                    raise RuntimeError(f"Spoiler {spoiler!r} leaked into {out_html}")
            sidecar = out_html.with_suffix(".meta.json")
            if sidecar.is_file():
                sidecar_text = sidecar.read_text(encoding="utf-8")
                for spoiler in SPOILER_STRINGS:
                    if spoiler in sidecar_text:
                        raise RuntimeError(f"Spoiler {spoiler!r} leaked into {sidecar}")
            pages_meta.append(out_html)
    index_html = out_dir / "index.html"
    works_out = []
    total_systems = 0
    total_bars = 0
    pages_by_work: dict[str, list[dict[str, Any]]] = {key: [] for key in mutated}
    target_cache: dict[str, dict[str, Any]] = {}
    for html_path in pages_meta:
        meta = bri.extract_review_meta(html_path)
        unit_id = str(meta.get("unit_id") or "")
        matches = [
            key for key, path in mutated.items()
            if path.stem == unit_id or unit_id == key or unit_id == f"{key}_corr"
        ]
        work_key = matches[0] if len(matches) == 1 else next(
            (key for key, path in mutated.items() if path.stem == unit_id), next(iter(mutated))
        )
        targets = target_cache.setdefault(work_key, compute_mei_review_targets(mutated[work_key]))
        page_idx = int(meta.get("surface_index") or 1)
        target_page = None
        for cand in targets.get("pages") or []:
            if int(cand.get("surface_index") or 0) == page_idx:
                target_page = cand
                break
        page_bars = int(meta.get("total_bars") or (target_page or {}).get("total_bars") or 0)
        page_sys = int(meta.get("total_systems") or (target_page or {}).get("total_systems") or 0)
        total_bars += page_bars
        total_systems += page_sys
        pages_by_work.setdefault(work_key, []).append({
            "page_idx": page_idx,
            "printed_page": meta.get("printed_page"),
            "bsb_stem": meta.get("bsb_stem") or "",
            "physical_bsb_stem": meta.get("physical_bsb_stem") or meta.get("bsb_stem") or "",
            "unit_id": unit_id,
            "review_id": meta.get("review_id") or html_path.stem,
            "surface_id": meta.get("surface_id") or "",
            "edited_mei_rel": f"mei/{mutated[work_key].name}",
            "href": f"workbench/{html_path.name}",
            "total_systems": page_sys,
            "total_bars": page_bars,
            "tracked_review": None,
            "mei_sha256": targets.get("mei_sha256") or "",
            "music_sha256": targets.get("music_sha256") or "",
            "measure_target_hashes": (target_page or {}).get("measure_target_hashes") or {},
            "system_target_hashes": (target_page or {}).get("system_target_hashes") or {},
            "gate_passed": True,
            "gate_blocking_errors": 0,
            "gate_warnings": 0,
        })
    for work_key, mei_path in mutated.items():
        pages = sorted(pages_by_work.get(work_key) or [], key=lambda page: page["page_idx"])
        works_out.append({
            "key": work_key,
            "part_key": "calibration",
            "part_label": "Calibration",
            "part_subtitle": "",
            "label": work_key,
            "title": work_key,
            "catalogue": "",
            "mei_file": f"mei/{mei_path.name}",
            "page_range": "",
            "layout_label": "",
            "editorial_status": "ai-audited-pending-human-review",
            "review_note": "",
            "review_date": "",
            "review_input_sha256": "",
            "mei_sha256": pages[0]["mei_sha256"] if pages else "",
            "music_sha256": pages[0]["music_sha256"] if pages else "",
            "review_tier": "ai-audited",
            "acceptance_state": "unreviewed",
            "pages": pages,
            "total_bars": sum(page["total_bars"] for page in pages),
            "total_systems": sum(page["total_systems"] for page in pages),
            "all_gate_passed": True,
        })
    data = {
        "edition": f"Blind review copy {run_id}",
        "total_works": len(works_out),
        "total_pages": len(pages_meta),
        "total_systems": total_systems,
        "total_bars": total_bars,
        "works": works_out,
        "storage_prefix": prefix,
        "api_path": api_path,
    }
    _assert_dest_inside(index_html, out_dir, Path("/nonexistent-calibration-source"))
    bri.build_review_index_html(data, out_html=index_html, storage_prefix=prefix, api_path=api_path)


def generate_calibration(
    *,
    run_id: str,
    count: int = 40,
    seed: int = 20261225,
    works: list[str] | None = None,
    manifest: Path,
    out_dir: Path,
    root: Path = ROOT,
    render: bool = True,
) -> dict[str, Any]:
    if not PACKET_SLUG.fullmatch(run_id):
        raise SystemExit(f"Invalid --run-id {run_id!r}")
    if not isinstance(count, int) or count <= 0:
        raise SystemExit("Calibration --count must be a positive integer")
    _refuse_out_dir(out_dir, root)
    manifest_data = json.loads(Path(manifest).read_text(encoding="utf-8"))
    known_keys = {str(work.get("key") or "") for work in manifest_data.get("works", []) if isinstance(work, dict)}
    if works:
        missing = [key for key in works if key not in known_keys]
        if missing:
            raise SystemExit(f"Unknown --works key(s): {', '.join(sorted(missing))}")
    selected = [
        work for work in manifest_data.get("works", [])
        if not works or work["key"] in set(works)
    ]
    if not selected:
        raise SystemExit("No works selected for calibration")
    for work in selected:
        _assert_work_key(str(work.get("key") or ""))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mei_dir = out_dir / "mei"
    _assert_dest_inside(mei_dir, out_dir, Path("/nonexistent-calibration-source"))
    mei_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    mutated: dict[str, Path] = {}
    all_candidates: list[dict[str, Any]] = []
    originals: dict[str, Path] = {}
    for work in selected:
        src = root / work["file"]
        dest = mei_dir / Path(work["file"]).name
        _assert_dest_inside(dest, out_dir, src)
        shutil.copy2(src, dest)
        mutated[work["key"]] = dest
        originals[work["key"]] = src
        all_candidates.extend(_collect_candidates(dest, work["key"]))
    baseline_unresolved: dict[str, int] = {}
    for key, path in mutated.items():
        probe = path.with_name(path.stem + ".baseline.mei")
        try:
            _assert_dest_inside(probe, out_dir, path)
            shutil.copy2(path, probe)
            baseline = _regen_accid(probe)
            baseline_unresolved[key] = len(baseline.get("unresolved") or [])
        except Exception:
            baseline_unresolved[key] = 0
        finally:
            probe.unlink(missing_ok=True)
    picks = _pick_stratified(all_candidates, max(count * 4, count + 20), rng)
    planted: list[dict[str, Any]] = []
    used_measures: set[tuple[str, str]] = set()
    backups = {key: path.read_bytes() for key, path in mutated.items()}

    def _try_plant(cand: dict[str, Any]) -> bool:
        key = (cand["work_key"], cand["measure_id"])
        if key in used_measures:
            return False
        path = mutated[cand["work_key"]]
        snapshot = path.read_bytes()
        applied = _apply_candidate(path, cand, rng)
        if not applied:
            path.write_bytes(snapshot)
            return False
        try:
            regen = _regen_accid(path)
        except Exception:
            path.write_bytes(snapshot)
            return False
        unresolved_now = len((regen or {}).get("unresolved") or []) if isinstance(regen, dict) else 10**9
        if (
            not isinstance(regen, dict)
            or unresolved_now > baseline_unresolved.get(cand["work_key"], 0)
            or not _xml_ok(path)
            or (render and not _verovio_ok(path))
        ):
            path.write_bytes(snapshot)
            return False
        planted.append(applied)
        used_measures.add(key)
        backups[cand["work_key"]] = path.read_bytes()
        return True

    for cand in picks:
        _try_plant(cand)
        if len(planted) >= count:
            break
    if len(planted) < count:
        for cand in all_candidates:
            _try_plant(cand)
            if len(planted) >= count:
                break
    if len(planted) < count:
        raise SystemExit(f"Unable to plant {count} valid mutations; planted {len(planted)}")
    planted_by_work: dict[str, set[str]] = {}
    for item in planted:
        planted_by_work.setdefault(item["work_key"], set()).add(item["measure_id"])
    works_out = []
    for work in selected:
        targets = compute_mei_review_targets(mutated[work["key"]])
        all_ids = list(targets["measure_target_hashes"])
        planted_ids = planted_by_work.get(work["key"], set())
        works_out.append({
            "work_key": work["key"],
            "file": mutated[work["key"]].relative_to(out_dir).as_posix(),
            "unplanted_measure_ids": [mid for mid in all_ids if mid not in planted_ids],
            "measure_ids": all_ids,
        })
    key = {
        "schema_version": 1,
        "run_id": run_id,
        "seed": seed,
        "created_utc": _now(),
        "works": works_out,
        "planted": planted,
    }
    key["key_sha256"] = sha256_json({k: v for k, v in key.items() if k != "key_sha256"})
    key_path = out_dir / "calibration_key.json"
    _assert_dest_inside(key_path, out_dir, Path("/nonexistent-calibration-source"))
    atomic_write_json(key_path, key)
    if render:
        _render_blind_workbenches(out_dir, run_id, mutated, root)
        for html_path in list((out_dir / "workbench").glob("*.html")) + [out_dir / "index.html"]:
            if html_path.is_file():
                _assert_dest_inside(html_path, out_dir, Path("/nonexistent-calibration-source"))
                text = html_path.read_text(encoding="utf-8")
                for spoiler in SPOILER_STRINGS:
                    if spoiler in text:
                        raise RuntimeError(f"Spoiler {spoiler!r} leaked into {html_path}")
                sidecar = html_path.with_suffix(".meta.json")
                if sidecar.is_file():
                    sidecar_text = sidecar.read_text(encoding="utf-8")
                    for spoiler in SPOILER_STRINGS:
                        if spoiler in sidecar_text:
                            raise RuntimeError(f"Spoiler {spoiler!r} leaked into {sidecar}")
        renders = out_dir / "renders"
        if renders.is_dir():
            for rendered in renders.rglob("*"):
                if rendered.is_file():
                    _assert_dest_inside(rendered, out_dir, Path("/nonexistent-calibration-source"))
    else:
        stub = out_dir / "index.html"
        _assert_dest_inside(stub, out_dir, Path("/nonexistent-calibration-source"))
        stub.write_text(
            f"<!doctype html><title>Calibration {run_id}</title><p>Blind calibration copy</p>\n",
            encoding="utf-8",
        )
    return key


def score_calibration(*, key_path: Path, bundle_path: Path, out_path: Path | None, reveal: bool) -> dict[str, Any]:
    key = json.loads(key_path.read_text(encoding="utf-8"))
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    summary = score_calibration_bundle(key, bundle, reveal=reveal)
    summary["key_sha256"] = key.get("key_sha256") or sha256_file(key_path)
    summary["bundle_sha256"] = sha256_file(bundle_path)
    if out_path is not None:
        atomic_write_json(out_path, summary)
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate")
    gen.add_argument("--run-id", required=True)
    gen.add_argument("--count", type=int, default=40)
    gen.add_argument("--seed", type=int, default=20261225)
    gen.add_argument("--works", action="append", default=None)
    gen.add_argument("--manifest", type=Path, default=None)
    gen.add_argument("--out-dir", type=Path, default=None)
    gen.add_argument("--no-render", action="store_true")
    gen.add_argument("--root", type=Path, default=ROOT)
    score = sub.add_parser("score")
    score.add_argument("--key", type=Path, required=True)
    score.add_argument("--bundle", type=Path, required=True)
    score.add_argument("--out", type=Path, default=None)
    score.add_argument("--reveal", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.command == "generate":
        out_dir = args.out_dir or (args.root / "validation" / "runs" / "calibration" / args.run_id)
        key = generate_calibration(
            run_id=args.run_id,
            count=args.count,
            seed=args.seed,
            works=args.works,
            manifest=args.manifest or args.root / load_edition_config(args.root).paths.editorial_works,
            out_dir=out_dir,
            root=args.root.resolve(),
            render=not args.no_render,
        )
        print(json.dumps({"run_id": key["run_id"], "planted": len(key["planted"]), "out_dir": str(out_dir)}, indent=2))
        return 0
    summary = score_calibration(key_path=args.key, bundle_path=args.bundle, out_path=args.out, reveal=args.reveal)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
