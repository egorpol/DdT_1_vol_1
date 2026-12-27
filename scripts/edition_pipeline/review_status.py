"""Hash-bound human-review targets, acceptance tiers, and calibration scoring.

Pure Python standard library. Safe to import under ``python3 -S``.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import statistics
import tempfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .edition_config import EditionConfig, edition_root_for, load_edition_config
from .fingerprints import sha256_bytes, sha256_file, sha256_json, sha256_text
from .receipts import atomic_write_bytes, atomic_write_json, json_bytes

MEI_NS = "http://www.music-encoding.org/ns/mei"
MEI = f"{{{MEI_NS}}}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
XML_NS = "http://www.w3.org/XML/1998/namespace"

REVIEW_TIERS = ("ai-audited", "position-checked", "human-sampled", "human-proofread")
ACCEPTANCE_STATES = (
    "unreviewed",
    "partially_reviewed",
    "system_reviewed",
    "bar_reviewed",
    "reviewed_with_unresolved_notes",
    "changed_since_review",
    "editorially_approved",
    "release_approved",
)
PRODUCTION_STORAGE_PREFIX = "ddt-01-review-v2:"
CALIBRATION_STORAGE_PREFIX_BASE = "ddt-01-calibration-v1:"

EDIT_KEYS = ("measure_mei_edits", "system_mei_edits", "zone_edits", "facs_links")
_MUSIC_OPEN_RE = re.compile(r"<music\b")
_REVIEW_CHANGE_RE = re.compile(
    r"<change\b[^>]*\btype\s*=\s*['\"]review-status['\"][^>]*>.*?</change>",
    re.S,
)
_CHANGE_ID_RE = re.compile(
    r"<change\b[^>]*\bxml:id\s*=\s*['\"]change_review_status['\"][^>]*>.*?</change>",
    re.S,
)
_MUSIC_SHA_IN_TEXT_RE = re.compile(r"music_sha256=([0-9a-f]{12})")
_HOST_PATH_RE = re.compile(r"(?:^|[\s\"'])(?:/|[A-Za-z]:[\\/])")
_RUNS_PATH_RE = re.compile(r"validation/runs/")
_WILSON_Z_95 = 1.959963984540054
_DEFAULT_WORK_REVIEW_CHECKS = ("musical_comparison", "source_metadata", "staff_roles", "annotations")
_WORK_KEY_RE = re.compile(r"^[a-z0-9_]+$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ET.register_namespace("", MEI_NS)
ET.register_namespace("xml", XML_NS)


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def grade_and_note(record: Any) -> tuple[str, str]:
    if isinstance(record, str):
        return record, ""
    if isinstance(record, dict):
        grade = record.get("grade")
        note = record.get("note")
        return grade if isinstance(grade, str) else "", note if isinstance(note, str) else ""
    return "", ""


def note_is_unresolved(record: Any) -> bool:
    """Any non-empty note is unresolved unless grade==pass AND note_resolved is True."""
    grade, note = grade_and_note(record)
    if not note.strip():
        return False
    rec = record if isinstance(record, dict) else {}
    return not (grade == "pass" and rec.get("note_resolved") is True)


def _finite_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _pending_edit_count(entry: dict[str, Any] | None) -> int:
    entry = _as_dict(entry)
    return sum(len(_as_dict(entry.get(key))) for key in EDIT_KEYS)


def _canon_element(element: ET.Element, *, drop_attrs: Iterable[str] = ()) -> str:
    clone = copy.deepcopy(element)
    drop = set(drop_attrs)
    for node in clone.iter():
        if not isinstance(node.tag, str):
            continue
        for attr in list(node.attrib):
            if attr in drop or attr.rsplit("}", 1)[-1] in drop:
                del node.attrib[attr]
    raw = ET.tostring(clone, encoding="unicode")
    return ET.canonicalize(raw, with_comments=True, strip_text=False)


def _canon_measure(measure: ET.Element) -> str:
    """Canonicalize a <measure>, stripping @facs only on the measure root."""
    clone = copy.deepcopy(measure)
    for attr in list(clone.attrib):
        if attr == "facs" or attr.rsplit("}", 1)[-1] == "facs":
            del clone.attrib[attr]
    raw = ET.tostring(clone, encoding="unicode")
    return ET.canonicalize(raw, with_comments=True, strip_text=False)


def _xml_escape(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _meter_token(count: str | None, unit: str | None, sym: str | None = None) -> str:
    token = f"{count or ''}/{unit or ''}"
    if sym:
        token += f"/{sym}"
    return token


def _music_element(root: ET.Element) -> ET.Element | None:
    if _local(root.tag) == "music":
        return root
    return root.find(f"{MEI}music")


def music_sha256_from_root(root: ET.Element) -> str:
    music = _music_element(root)
    if music is None:
        raise ValueError("MEI document has no <music> body")
    return sha256_text(_canon_element(music))


def _parse_mei(path: Path) -> tuple[ET.Element, bytes]:
    raw = Path(path).read_bytes()
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    root = ET.fromstring(raw, parser=parser)
    return root, raw


def _surface_stem(surface: ET.Element, edition_config: EditionConfig | None = None) -> tuple[str, int | None]:
    graphic = surface.find(f"{MEI}graphic")
    target = graphic.get("target", "") if graphic is not None else ""
    cfg = edition_config or load_edition_config()
    for locator in (target, surface.get(XML_ID, ""), surface.get("corresp", "")):
        number = cfg.parse_page_number(locator)
        if number is not None:
            return cfg.page_stem(number), number
    return surface.get(XML_ID) or "", None


def _clef_token(shape: str | None, line: str | None, dis: str | None = None, dis_place: str | None = None) -> str:
    token = f"{shape or ''}{line or ''}"
    if dis:
        token += f"/{dis}{dis_place or ''}"
    return token


def _staff_state() -> dict[str, str]:
    return {"clef": "", "key_sig": "", "meter": ""}


def _copy_context(context: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    return {staff: dict(values) for staff, values in context.items()}


def _apply_staff_def(
    context: dict[str, dict[str, str]],
    staff_def: ET.Element,
    *,
    global_key_sig: str = "",
    global_meter: str = "",
) -> None:
    staff_n = staff_def.get("n") or ""
    if not staff_n:
        return
    newly_seen = staff_n not in context
    state = context.setdefault(staff_n, _staff_state())
    if newly_seen:
        if global_key_sig and not state.get("key_sig"):
            state["key_sig"] = global_key_sig
        if global_meter and not state.get("meter"):
            state["meter"] = global_meter
    if staff_def.get("clef.shape") or staff_def.get("clef.line"):
        token = _clef_token(
            staff_def.get("clef.shape"),
            staff_def.get("clef.line"),
            staff_def.get("clef.dis"),
            staff_def.get("clef.dis.place"),
        )
        if token:
            state["clef"] = token
    key_sig = staff_def.find(f"{MEI}keySig")
    if staff_def.get("key.sig"):
        state["key_sig"] = staff_def.get("key.sig") or ""
    elif key_sig is not None and key_sig.get("sig"):
        state["key_sig"] = key_sig.get("sig") or ""
    meter = staff_def.find(f"{MEI}meterSig")
    if staff_def.get("meter.count") or staff_def.get("meter.unit") or staff_def.get("meter.sym"):
        state["meter"] = _meter_token(
            staff_def.get("meter.count"), staff_def.get("meter.unit"), staff_def.get("meter.sym")
        )
    elif meter is not None:
        state["meter"] = _meter_token(meter.get("count"), meter.get("unit"), meter.get("sym"))
    nested_clef = staff_def.find(f"{MEI}clef")
    if nested_clef is not None:
        token = _clef_token(
            nested_clef.get("shape"),
            nested_clef.get("line"),
            nested_clef.get("dis"),
            nested_clef.get("dis.place"),
        )
        if token:
            state["clef"] = token


def _apply_score_def(
    context: dict[str, dict[str, str]],
    score_def: ET.Element,
    globals_state: dict[str, str] | None = None,
) -> None:
    globals_state = globals_state if globals_state is not None else {"key_sig": "", "meter": ""}
    declares_key = bool(score_def.get("key.sig"))
    declares_meter = bool(
        score_def.get("meter.count") or score_def.get("meter.unit") or score_def.get("meter.sym")
    )
    if score_def.get("key.sig"):
        globals_state["key_sig"] = score_def.get("key.sig") or ""
    if score_def.get("meter.count") or score_def.get("meter.unit") or score_def.get("meter.sym"):
        globals_state["meter"] = _meter_token(
            score_def.get("meter.count"), score_def.get("meter.unit"), score_def.get("meter.sym")
        )
    for child in list(score_def):
        if not isinstance(child.tag, str):
            continue
        tag = _local(child.tag)
        if tag == "keySig":
            declares_key = True
            if child.get("sig"):
                globals_state["key_sig"] = child.get("sig") or ""
        elif tag == "meterSig":
            declares_meter = True
            globals_state["meter"] = _meter_token(child.get("count"), child.get("unit"), child.get("sym"))
    if declares_key and globals_state.get("key_sig"):
        for state in context.values():
            state["key_sig"] = globals_state["key_sig"]
    if declares_meter and globals_state.get("meter"):
        for state in context.values():
            state["meter"] = globals_state["meter"]

    def _walk_score_children(node: ET.Element) -> None:
        for child in list(node):
            if not isinstance(child.tag, str):
                continue
            tag = _local(child.tag)
            if tag == "keySig" and child.get("sig"):
                globals_state["key_sig"] = child.get("sig") or ""
                for state in context.values():
                    state["key_sig"] = globals_state["key_sig"]
            elif tag == "meterSig":
                globals_state["meter"] = _meter_token(child.get("count"), child.get("unit"), child.get("sym"))
                for state in context.values():
                    state["meter"] = globals_state["meter"]
            elif tag == "staffDef":
                _apply_staff_def(
                    context,
                    child,
                    global_key_sig=globals_state.get("key_sig") or "",
                    global_meter=globals_state.get("meter") or "",
                )
            else:
                _walk_score_children(child)

    _walk_score_children(score_def)


def _index_clefs(music: ET.Element) -> dict[str, ET.Element]:
    indexed: dict[str, ET.Element] = {}
    for node in music.iter():
        if isinstance(node.tag, str) and _local(node.tag) == "clef":
            xid = node.get(XML_ID)
            if xid:
                indexed[xid] = node
    return indexed


def _resolve_clef_token(node: ET.Element, clef_by_id: dict[str, ET.Element]) -> str:
    sameas = (node.get("sameas") or "").strip()
    source = node
    if sameas:
        ref = sameas[1:] if sameas.startswith("#") else sameas
        source = clef_by_id.get(ref, node)
    token = _clef_token(source.get("shape"), source.get("line"), source.get("dis"), source.get("dis.place"))
    if token:
        return token
    if source is not node:
        return _clef_token(node.get("shape"), node.get("line"), node.get("dis"), node.get("dis.place"))
    return ""


def _apply_measure_context_events(
    context: dict[str, dict[str, str]],
    measure: ET.Element,
    *,
    clef_by_id: dict[str, ET.Element] | None = None,
) -> None:
    clef_by_id = clef_by_id or {}
    for staff in measure.findall(f"{MEI}staff"):
        staff_n = staff.get("n") or ""
        if not staff_n:
            continue
        state = context.setdefault(staff_n, _staff_state())
        for node in staff.iter():
            if node is staff or not isinstance(node.tag, str):
                continue
            tag = _local(node.tag)
            if tag == "clef":
                token = _resolve_clef_token(node, clef_by_id)
                if token:
                    state["clef"] = token
            elif tag == "keySig" and node.get("sig"):
                state["key_sig"] = node.get("sig") or ""
            elif tag == "meterSig":
                state["meter"] = _meter_token(node.get("count"), node.get("unit"), node.get("sym"))


def _ids_in_element(element: ET.Element) -> set[str]:
    ids: set[str] = set()
    for node in element.iter():
        xid = node.get(XML_ID) if isinstance(node.tag, str) else None
        if xid:
            ids.add(xid)
    return ids


def _referenced_ids(element: ET.Element) -> set[str]:
    refs: set[str] = set()
    for node in element.iter():
        if not isinstance(node.tag, str):
            continue
        for value in node.attrib.values():
            for token in value.replace(",", " ").split():
                if token.startswith("#") and len(token) > 1:
                    refs.add(token[1:])
    return refs


def _index_incident_controls(music: ET.Element) -> dict[str, list[tuple[str, str]]]:
    """Pre-index tie/slur/annot payloads by referenced xml:id (O(E) once per MEI)."""
    index: dict[str, list[tuple[str, str]]] = {}
    for node in music.iter():
        if not isinstance(node.tag, str):
            continue
        tag = _local(node.tag)
        if tag not in {"tie", "slur", "annot"}:
            continue
        payload = _canon_element(node)
        sort_key = node.get(XML_ID) or payload
        for ref in _referenced_ids(node):
            index.setdefault(ref, []).append((sort_key, payload))
    return index


def _incident_controls(index: dict[str, list[tuple[str, str]]], measure_ids: set[str]) -> list[str]:
    found: dict[str, str] = {}
    for ref in measure_ids:
        for sort_key, payload in index.get(ref, ()):
            found[sort_key] = payload
    return [found[key] for key in sorted(found)]


def _context_snapshot(context: dict[str, dict[str, str]]) -> list[dict[str, str]]:
    rows = []
    for staff in sorted(context, key=lambda key: (0, int(key)) if str(key).isdigit() else (1, str(key))):
        state = context[staff]
        rows.append({
            "staff": staff,
            "clef": state.get("clef") or "",
            "key_sig": state.get("key_sig") or "",
            "meter": state.get("meter") or "",
        })
    return rows


def _hash_measure_target(
    measure: ET.Element,
    *,
    entering_context: dict[str, dict[str, str]],
    incident: list[str],
) -> str:
    payload = {
        "measure": _canon_measure(measure),
        "entering_context": _context_snapshot(entering_context),
        "incident": incident,
    }
    return sha256_json(payload)


def _hash_system_target(measure_ids: list[str], measure_hashes: dict[str, str]) -> str:
    payload = {
        "measure_ids": measure_ids,
        "measure_target_hashes": [measure_hashes[mid] for mid in measure_ids],
    }
    return sha256_json(payload)


def compute_mei_review_targets(mei_path: Path | str, *, edition_config: EditionConfig | None = None) -> dict[str, Any]:
    """Derive work/page/system/bar topology and hash-bound review targets from MEI XML."""
    path = Path(mei_path)
    cfg = edition_config or load_edition_config(edition_root_for(path))
    root, raw = _parse_mei(path)
    music = _music_element(root)
    if music is None:
        raise ValueError(f"No <music> body in {path}")
    mei_sha256 = sha256_bytes(raw)
    music_sha256 = music_sha256_from_root(root)

    facsimile = music.find(f"{MEI}facsimile")
    surfaces = list(facsimile.findall(f"{MEI}surface")) if facsimile is not None else []
    surface_by_id = {surf.get(XML_ID, ""): (index, surf) for index, surf in enumerate(surfaces, start=1)}

    pages: list[dict[str, Any]] = []
    for index, surf in enumerate(surfaces, start=1):
        stem, page_no = _surface_stem(surf, cfg)
        printed = cfg.printed_page(page_no) if page_no is not None else index
        pages.append({
            "surface_index": index,
            "surface_id": surf.get(XML_ID, ""),
            "bsb_stem": stem,
            "printed_page": printed,
            "total_systems": 0,
            "total_bars": 0,
            "systems": [],
            "measure_target_hashes": {},
            "system_target_hashes": {},
        })
    page_by_id = {page["surface_id"]: page for page in pages}

    section = music.find(f".//{MEI}section")
    if section is None:
        section = root.find(f".//{MEI}section")
    score = music.find(f".//{MEI}score")
    context: dict[str, dict[str, str]] = {}
    globals_state = {"key_sig": "", "meter": ""}
    incident_index = _index_incident_controls(music)
    clef_by_id = _index_clefs(music)
    if score is not None:
        for child in score:
            if isinstance(child.tag, str) and _local(child.tag) == "scoreDef":
                _apply_score_def(context, child, globals_state)

    measure_hashes: dict[str, str] = {}
    measure_meta: dict[str, dict[str, Any]] = {}
    current_page: dict[str, Any] | None = pages[0] if pages else None
    current_system_measures: list[tuple[str, str]] = []

    def flush_system() -> None:
        nonlocal current_system_measures
        if current_page is None or not current_system_measures:
            current_system_measures = []
            return
        sys_no = len(current_page["systems"]) + 1
        mids = [mid for mid, _ in current_system_measures]
        ns = [n for _, n in current_system_measures]
        sys_hash = _hash_system_target(mids, measure_hashes)
        current_page["systems"].append({
            "system": sys_no,
            "measure_ids": mids,
            "measure_ns": ns,
            "target_sha256": sys_hash,
        })
        current_page["system_target_hashes"][str(sys_no)] = sys_hash
        current_page["total_systems"] = sys_no
        current_system_measures = []

    walk_root = section if section is not None else music
    for child in list(walk_root):
        if not isinstance(child.tag, str):
            continue
        tag = _local(child.tag)
        if tag == "scoreDef":
            _apply_score_def(context, child, globals_state)
        elif tag == "staffDef":
            _apply_staff_def(
                context,
                child,
                global_key_sig=globals_state.get("key_sig") or "",
                global_meter=globals_state.get("meter") or "",
            )
        elif tag == "pb":
            flush_system()
            sid = (child.get("facs") or "").removeprefix("#")
            current_page = page_by_id.get(sid)
            if current_page is None and pages:
                try:
                    idx = int(child.get("n") or "0")
                except ValueError:
                    idx = 0
                if 1 <= idx <= len(pages):
                    current_page = pages[idx - 1]
        elif tag == "sb":
            flush_system()
        elif tag == "measure":
            mid = child.get(XML_ID, "")
            if not mid:
                continue
            entering = _copy_context(context)
            incident = _incident_controls(incident_index, _ids_in_element(child))
            digest = _hash_measure_target(child, entering_context=entering, incident=incident)
            measure_hashes[mid] = digest
            if current_page is not None:
                current_page["measure_target_hashes"][mid] = digest
                current_page["total_bars"] += 1
            measure_meta[mid] = {
                "measure_n": child.get("n") or "",
                "surface_id": current_page["surface_id"] if current_page else "",
            }
            current_system_measures.append((mid, child.get("n") or ""))
            _apply_measure_context_events(context, child, clef_by_id=clef_by_id)
        elif tag in {"clef", "keySig", "meterSig"}:
            # Rare section-level context changes still propagate to later measures.
            if current_system_measures:
                pass
    flush_system()

    # If surfaces exist but pb grouping missed measures, keep flat hashes anyway.
    for page in pages:
        page["total_systems"] = len(page["systems"])
        page["total_bars"] = sum(len(sys["measure_ids"]) for sys in page["systems"])

    return {
        "mei_path": path.as_posix(),
        "mei_sha256": mei_sha256,
        "music_sha256": music_sha256,
        "pages": pages,
        "measure_target_hashes": measure_hashes,
        "measure_meta": measure_meta,
        "total_pages": len(pages),
        "total_systems": sum(page["total_systems"] for page in pages),
        "total_bars": sum(page["total_bars"] for page in pages) or len(measure_hashes),
    }


def _record_target_stale(
    record: Any,
    expected_hash: str | None,
    *,
    bundle_mei_sha256: str | None,
    current_mei_sha256: str | None,
) -> bool:
    rec = record if isinstance(record, dict) else {}
    recorded = rec.get("target_sha256")
    if isinstance(recorded, str) and recorded:
        return bool(expected_hash) and recorded != expected_hash
    if (
        bundle_mei_sha256
        and current_mei_sha256
        and bundle_mei_sha256 != current_mei_sha256
    ):
        return True
    return False


def _legacy_page_pass(tracked: dict[str, Any] | None) -> bool:
    tracked = _as_dict(tracked)
    return (
        str(tracked.get("status") or "") == "pass"
        and int(tracked.get("issues") or 0) == 0
        and int(tracked.get("mei_edits") or 0) == 0
    )


def load_work_review_checks(root: Path | str | None = None) -> tuple[str, ...]:
    """Load named work review checks from validation/profile.json."""
    base = Path(root) if root is not None else Path.cwd()
    path = base / load_edition_config(base).paths.profile
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _DEFAULT_WORK_REVIEW_CHECKS
    checks = data.get("work_review_checks") if isinstance(data, dict) else None
    if isinstance(checks, list) and checks and all(isinstance(item, str) and item for item in checks):
        return tuple(checks)
    return _DEFAULT_WORK_REVIEW_CHECKS


def _review_date_ok(value: Any) -> bool:
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        return False
    try:
        return date.fromisoformat(value) <= date.today()
    except ValueError:
        return False


def classify_page_review(
    *,
    total_bars: int = 0,
    total_systems: int = 0,
    grades: dict[str, Any] | None = None,
    system_grades: dict[str, Any] | None = None,
    measure_mei_edits: dict[str, Any] | None = None,
    system_mei_edits: dict[str, Any] | None = None,
    zone_edits: dict[str, Any] | None = None,
    facs_links: dict[str, Any] | None = None,
    measure_target_hashes: dict[str, str] | None = None,
    system_target_hashes: dict[str, str] | None = None,
    mei_sha256: str | None = None,
    bundle_mei_sha256: str | None = None,
    tracked_review: dict[str, Any] | None = None,
    work_hash_bound: bool = False,
    work_corrected: bool = False,
    position_checked: bool = False,
) -> dict[str, Any]:
    """Classify one page under the unified human-review acceptance contract."""
    grades = _as_dict(grades)
    system_grades = _as_dict(system_grades)
    measure_hashes = {str(k): v for k, v in _as_dict(measure_target_hashes).items()}
    system_hashes = {str(k): v for k, v in _as_dict(system_target_hashes).items()}
    pending_edits_count = (
        len(_as_dict(measure_mei_edits))
        + len(_as_dict(system_mei_edits))
        + len(_as_dict(zone_edits))
        + len(_as_dict(facs_links))
    )
    has_pending_edits = pending_edits_count > 0

    bars_graded = bars_passed = bars_passed_manual = bars_passed_bulk = bars_stale = 0
    systems_graded = systems_passed = stale_systems = 0
    unresolved_notes_count = issues_count = 0
    seconds_values: list[float] = []
    seconds_total = 0.0
    reviewers: set[str] = set()
    sampled_measure_ids: list[str] = []
    unresolved_notes: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    hash_bound_manual_passes: set[str] = set()
    unhashed_manual_passes: set[str] = set()

    def _collect_reviewer(record: Any) -> None:
        if isinstance(record, dict):
            name = record.get("reviewer")
            if isinstance(name, str) and name.strip():
                reviewers.add(name.strip())
            seconds = _finite_seconds(record.get("seconds"))
            if seconds is not None:
                nonlocal seconds_total
                seconds_total += seconds

    for measure_id, record in grades.items():
        mid = str(measure_id)
        grade, note = grade_and_note(record)
        rec = record if isinstance(record, dict) else {"grade": grade, "note": note}
        _collect_reviewer(rec)
        expected = measure_hashes.get(mid)
        unknown = bool(measure_hashes) and mid not in measure_hashes
        stale = unknown or _record_target_stale(
            rec, expected, bundle_mei_sha256=bundle_mei_sha256, current_mei_sha256=mei_sha256
        )
        unresolved = note_is_unresolved(rec)
        if unresolved:
            unresolved_notes_count += 1
            unresolved_notes.append({"kind": "bar", "id": mid, "grade": grade, "note": note})
        if grade in {"minor", "major"}:
            issues_count += 1
            issues.append({"kind": "bar", "id": mid, "grade": grade, "note": note})
        elif unresolved and grade not in {"minor", "major"}:
            issues.append({"kind": "bar", "id": mid, "grade": grade, "note": note})
        if stale:
            bars_stale += 1
            continue
        if grade in {"pass", "minor", "major"}:
            bars_graded += 1
        method = rec.get("grading_method") if isinstance(rec.get("grading_method"), str) else "manual"
        recorded = rec.get("target_sha256") if isinstance(rec.get("target_sha256"), str) else ""
        if grade in {"pass", "minor", "major"} and method != "bulk_pass":
            seconds = _finite_seconds(rec.get("seconds"))
            if seconds is not None:
                seconds_values.append(seconds)
        if grade == "pass" and not unresolved:
            bars_passed += 1
            if method == "bulk_pass":
                bars_passed_bulk += 1
            else:
                bars_passed_manual += 1
                sampled_measure_ids.append(mid)
                if measure_hashes:
                    if recorded and expected and recorded == expected:
                        hash_bound_manual_passes.add(mid)
                else:
                    unhashed_manual_passes.add(mid)

    for sys_no, record in system_grades.items():
        sid = str(sys_no)
        grade, note = grade_and_note(record)
        rec = record if isinstance(record, dict) else {"grade": grade, "note": note}
        _collect_reviewer(rec)
        expected = system_hashes.get(sid)
        unknown = bool(system_hashes) and sid not in system_hashes
        stale = unknown or _record_target_stale(
            rec, expected, bundle_mei_sha256=bundle_mei_sha256, current_mei_sha256=mei_sha256
        )
        unresolved = note_is_unresolved(rec)
        if unresolved:
            unresolved_notes_count += 1
            unresolved_notes.append({"kind": "system", "id": sid, "grade": grade, "note": note})
        if grade in {"minor", "major"}:
            issues_count += 1
            issues.append({"kind": "system", "id": sid, "grade": grade, "note": note})
        elif unresolved and grade not in {"minor", "major"}:
            issues.append({"kind": "system", "id": sid, "grade": grade, "note": note})
        if stale:
            stale_systems += 1
            continue
        if grade in {"pass", "minor", "major"}:
            systems_graded += 1
        if grade == "pass" and not unresolved:
            systems_passed += 1

    issues_count = len(issues)
    has_stale_targets = bars_stale > 0 or stale_systems > 0
    blocking_notes_or_issues = unresolved_notes_count > 0 or issues_count > 0
    local_blocking = blocking_notes_or_issues or has_pending_edits or has_stale_targets
    legacy_valid = bool(
        work_hash_bound
        and (_legacy_page_pass(tracked_review) or work_corrected)
        and not local_blocking
    )
    if legacy_valid and systems_passed == 0 and total_systems > 0:
        tracked = _as_dict(tracked_review)
        systems_passed = int(tracked.get("systems_passed") or total_systems)
        systems_graded = max(systems_graded, systems_passed)
        reviewer = tracked.get("reviewer")
        if isinstance(reviewer, str) and reviewer.strip():
            reviewers.add(reviewer.strip())

    bulk_only_unverified = (
        bars_passed_bulk > 0 and bars_passed_manual == 0 and systems_passed == 0 and not legacy_valid
    )
    if measure_hashes:
        bar_coverage_ok = (
            total_bars > 0
            and set(measure_hashes) == hash_bound_manual_passes
            and bars_stale == 0
        )
    else:
        bar_coverage_ok = (
            total_bars > 0
            and len(unhashed_manual_passes) >= total_bars
            and bars_passed_manual >= total_bars
            and bars_stale == 0
        )

    if has_stale_targets:
        acceptance_state = "changed_since_review"
    elif has_pending_edits:
        acceptance_state = (
            "reviewed_with_unresolved_notes" if blocking_notes_or_issues else "partially_reviewed"
        )
    elif blocking_notes_or_issues:
        acceptance_state = "reviewed_with_unresolved_notes"
    elif bar_coverage_ok:
        acceptance_state = "bar_reviewed"
    elif legacy_valid and not blocking_notes_or_issues and not has_pending_edits:
        acceptance_state = "editorially_approved"
    elif total_systems > 0 and systems_passed >= total_systems:
        acceptance_state = "system_reviewed"
    elif bars_graded or systems_graded or bars_passed_bulk or bars_passed_manual or grades or system_grades:
        acceptance_state = "partially_reviewed"
    else:
        acceptance_state = "unreviewed"

    if acceptance_state == "bar_reviewed":
        review_tier = "human-proofread"
    elif bulk_only_unverified:
        review_tier = "position-checked" if position_checked else "ai-audited"
        if acceptance_state not in {"changed_since_review", "reviewed_with_unresolved_notes"}:
            acceptance_state = "partially_reviewed"
    elif (
        bars_passed_manual > 0
        or systems_passed > 0
        or legacy_valid
        or acceptance_state in {"system_reviewed", "editorially_approved"}
    ):
        review_tier = "human-sampled"
    elif position_checked:
        review_tier = "position-checked"
    else:
        review_tier = "ai-audited"

    median_seconds = (
        round(float(statistics.median(seconds_values)), 1) if seconds_values else None
    )
    return {
        "total_bars": int(total_bars),
        "total_systems": int(total_systems),
        "bars_graded": bars_graded,
        "bars_passed": bars_passed,
        "bars_passed_manual": bars_passed_manual,
        "bars_passed_bulk": bars_passed_bulk,
        "bars_stale": bars_stale,
        "stale_bars": bars_stale,
        "systems_graded": systems_graded,
        "systems_passed": systems_passed,
        "stale_systems": stale_systems,
        "unresolved_notes_count": unresolved_notes_count,
        "unresolved_notes": unresolved_notes,
        "issues_count": issues_count,
        "issues": issues,
        "pending_edits_count": pending_edits_count,
        "has_pending_edits": has_pending_edits,
        "has_stale_targets": has_stale_targets,
        "bulk_only_unverified": bulk_only_unverified,
        "legacy_work_hash_bound": legacy_valid,
        "granularity": "bar" if bars_graded else ("system" if (systems_graded or legacy_valid) else "none"),
        "acceptance_state": acceptance_state,
        "review_tier": review_tier,
        "seconds_total": round(seconds_total, 1),
        "median_seconds_per_bar": median_seconds,
        "manual_bar_seconds": list(seconds_values),
        "reviewers": sorted(reviewers),
        "sampled_measure_ids": sorted(sampled_measure_ids),
        "changed_since_review": has_stale_targets,
    }


def _work_review_hash_bound(work: dict[str, Any], mei_sha256: str) -> bool:
    review = work.get("review")
    if not isinstance(review, dict):
        return False
    recorded = review.get("input_sha256")
    return isinstance(recorded, str) and recorded == mei_sha256


def _work_checks_ok(work: dict[str, Any], checks: Iterable[str] | None = None) -> bool:
    review = work.get("review")
    if not isinstance(review, dict):
        return False
    recorded = review.get("checks")
    if not isinstance(recorded, dict) or not recorded:
        return False
    named = tuple(checks) if checks is not None else _DEFAULT_WORK_REVIEW_CHECKS
    return all(recorded.get(name) is True for name in named)


def _work_signoff_ok(work: dict[str, Any], mei_sha256: str, checks: Iterable[str] | None = None) -> bool:
    review = work.get("review")
    if not isinstance(review, dict):
        return False
    reviewer = review.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        return False
    if not _review_date_ok(review.get("date")):
        return False
    if review.get("input_sha256") != mei_sha256:
        return False
    return _work_checks_ok(work, checks)


def _position_receipt_ok(receipt: dict[str, Any] | None, *, mei_sha256: str, music_sha256: str) -> bool:
    if not isinstance(receipt, dict):
        return False
    unresolved = receipt.get("unresolved_flag_count")
    if unresolved not in (0, "0"):
        return False
    input_sha = receipt.get("input_sha256")
    music_sha = receipt.get("music_sha256")
    return input_sha == mei_sha256 or music_sha == music_sha256


def classify_work_review(
    work: dict[str, Any],
    *,
    pages: list[dict[str, Any]],
    mei_sha256: str,
    music_sha256: str | None = None,
    position_receipt: dict[str, Any] | None = None,
    work_review_checks: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Aggregate page classifications into a work-level review contract."""
    work = _as_dict(work)
    review = work.get("review") if isinstance(work.get("review"), dict) else {}
    recorded = review.get("input_sha256") if isinstance(review, dict) else None
    hash_mismatch = isinstance(recorded, str) and recorded and recorded != mei_sha256
    hash_bound = _work_review_hash_bound(work, mei_sha256)
    editorial_status = str(work.get("editorial_status") or "")
    position_ok = _position_receipt_ok(
        position_receipt, mei_sha256=mei_sha256, music_sha256=music_sha256 or ""
    )
    work_key = str(work.get("work_key") or work.get("key") or "")

    page_states = [page.get("acceptance_state") for page in pages]
    stale = hash_mismatch or any(page.get("has_stale_targets") for page in pages)
    pending = sum(int(page.get("pending_edits_count") or 0) for page in pages)
    unresolved = sum(int(page.get("unresolved_notes_count") or 0) for page in pages)
    issues = sum(int(page.get("issues_count") or 0) for page in pages)
    bars_passed_manual = sum(int(page.get("bars_passed_manual") or 0) for page in pages)
    bars_passed_bulk = sum(int(page.get("bars_passed_bulk") or 0) for page in pages)
    total_bars = sum(int(page.get("total_bars") or 0) for page in pages)
    total_systems = sum(int(page.get("total_systems") or 0) for page in pages)
    systems_passed = sum(int(page.get("systems_passed") or 0) for page in pages)
    seconds_total = round(sum(float(page.get("seconds_total") or 0) for page in pages), 1)
    reviewers = {name for page in pages for name in _as_list(page.get("reviewers")) if name}
    work_reviewer = review.get("reviewer") if isinstance(review, dict) else None
    if isinstance(work_reviewer, str) and work_reviewer.strip():
        reviewers.add(work_reviewer.strip())
    reviewers_sorted = sorted(reviewers)
    sampled = sorted({mid for page in pages for mid in _as_list(page.get("sampled_measure_ids")) if mid})
    manual_seconds = [
        float(value)
        for page in pages
        for value in _as_list(page.get("manual_bar_seconds"))
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    ]
    bulk_only = bars_passed_bulk > 0 and bars_passed_manual == 0 and systems_passed == 0 and not (
        hash_bound and editorial_status == "corrected"
    )
    all_bar_reviewed = bool(pages) and total_bars > 0 and all(
        page.get("acceptance_state") == "bar_reviewed" for page in pages
    )
    local_clear = not stale and pending == 0 and unresolved == 0 and issues == 0

    if stale:
        acceptance_state = "changed_since_review"
    elif pending and (unresolved or issues):
        acceptance_state = "reviewed_with_unresolved_notes"
    elif pending:
        acceptance_state = "partially_reviewed"
    elif unresolved or issues:
        acceptance_state = "reviewed_with_unresolved_notes"
    elif (
        editorial_status == "finalized"
        and local_clear
        and _work_signoff_ok(work, mei_sha256, work_review_checks)
    ):
        acceptance_state = "release_approved"
    elif all_bar_reviewed:
        acceptance_state = "bar_reviewed"
    elif hash_bound and editorial_status == "corrected" and not stale and local_clear:
        acceptance_state = "editorially_approved"
    elif pages and all(
        page.get("acceptance_state") in {"system_reviewed", "editorially_approved", "bar_reviewed", "release_approved"}
        for page in pages
    ):
        acceptance_state = "system_reviewed"
    elif any(state not in {None, "unreviewed"} for state in page_states):
        acceptance_state = "partially_reviewed"
    else:
        acceptance_state = "unreviewed"

    if all_bar_reviewed:
        review_tier = "human-proofread"
    elif bulk_only:
        review_tier = "position-checked" if position_ok else "ai-audited"
        if acceptance_state not in {"changed_since_review", "reviewed_with_unresolved_notes", "release_approved"}:
            acceptance_state = "partially_reviewed"
    elif (
        hash_bound
        and editorial_status == "corrected"
        and acceptance_state in {"editorially_approved", "release_approved"}
    ):
        review_tier = "human-sampled"
    elif bars_passed_manual > 0 or systems_passed > 0 or any(
        page.get("review_tier") == "human-sampled" for page in pages
    ):
        review_tier = "human-sampled"
    elif position_ok:
        review_tier = "position-checked"
    else:
        review_tier = "ai-audited"

    if review_tier == "human-sampled":
        sampled_ids = sampled
    else:
        sampled_ids = []

    return {
        "work_key": work_key,
        "key": work_key,
        "file": work.get("file"),
        "editorial_status": editorial_status,
        "mei_sha256": mei_sha256,
        "music_sha256": music_sha256,
        "review_input_sha256": recorded,
        "legacy_work_hash_bound": bool(hash_bound and editorial_status == "corrected" and not hash_mismatch),
        "acceptance_state": acceptance_state,
        "review_tier": review_tier,
        "granularity": "system" if (hash_bound and editorial_status == "corrected" and bars_passed_manual == 0) else (
            "bar" if bars_passed_manual or bars_passed_bulk else ("system" if systems_passed else "none")
        ),
        "total_pages": len(pages),
        "total_systems": total_systems,
        "total_bars": total_bars,
        "bars_passed": bars_passed_manual + bars_passed_bulk,
        "bars_passed_manual": bars_passed_manual,
        "bars_passed_bulk": bars_passed_bulk,
        "systems_passed": systems_passed,
        "stale_bars": sum(int(page.get("stale_bars") or page.get("bars_stale") or 0) for page in pages),
        "stale_systems": sum(int(page.get("stale_systems") or 0) for page in pages),
        "unresolved_notes_count": unresolved,
        "issues_count": issues,
        "pending_edits_count": pending,
        "has_stale_targets": stale,
        "has_pending_edits": pending > 0,
        "bulk_only_unverified": bulk_only,
        "changed_since_review": stale,
        "seconds_total": seconds_total,
        "median_seconds_per_bar": round(float(statistics.median(manual_seconds)), 1) if manual_seconds else None,
        "reviewers": reviewers_sorted,
        "sampled_measure_ids": sampled_ids,
        "pages": pages,
    }


def wilson_ci(successes: int, total: int, z: float = _WILSON_Z_95) -> tuple[float, float]:
    """Wilson score interval, returning (0.0, 0.0) when total == 0."""
    if total <= 0:
        return (0.0, 0.0)
    successes = max(0, min(int(successes), int(total)))
    n = float(total)
    phat = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    centre = phat + z2 / (2.0 * n)
    margin = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * n)) / n)
    low = max(0.0, min(1.0, (centre - margin) / denom))
    high = max(0.0, min(1.0, (centre + margin) / denom))
    return (low, high)


def _bundle_entries(bundle_data: Any) -> dict[str, Any]:
    if isinstance(bundle_data, dict) and isinstance(bundle_data.get("entries"), dict):
        return bundle_data["entries"]
    return _as_dict(bundle_data)


def _entry_measure_ids(entry: dict[str, Any]) -> set[str]:
    return {str(key) for key in _as_dict(entry.get("grades"))}


def _planted_work_ok(item: dict[str, Any], entry: dict[str, Any]) -> bool:
    meta = _as_dict(entry.get("meta"))
    work_key = str(item.get("work_key") or "")
    if not work_key:
        return True
    unit = str(meta.get("unit_id") or "")
    edited = str(meta.get("edited_mei_rel") or "")
    review_id = str(meta.get("review_id") or "")
    if Path(edited).name in {f"{work_key}_corr.mei", f"{work_key}.mei"}:
        return True
    if unit in {work_key, f"{work_key}_corr"}:
        return True
    return bool(review_id and re.fullmatch(rf"review_{re.escape(work_key)}_p\d+(?:_\d+)?", review_id))


def _meta_surface_index(meta: dict[str, Any]) -> int | None:
    try:
        if meta.get("surface_index") is None or isinstance(meta.get("surface_index"), bool):
            return None
        return int(meta.get("surface_index"))
    except (TypeError, ValueError):
        return None


def _meta_printed_page(meta: dict[str, Any]) -> int | None:
    try:
        if meta.get("printed_page") is None or isinstance(meta.get("printed_page"), bool):
            return None
        return int(meta.get("printed_page"))
    except (TypeError, ValueError):
        return None


def _page_identity_matches(item: dict[str, Any], meta: dict[str, Any], *, required: bool) -> bool:
    item_surface = None
    item_printed = None
    try:
        if item.get("surface_index") is not None and not isinstance(item.get("surface_index"), bool):
            item_surface = int(item.get("surface_index"))
    except (TypeError, ValueError):
        item_surface = None
    try:
        if item.get("printed_page") is not None and not isinstance(item.get("printed_page"), bool):
            item_printed = int(item.get("printed_page"))
    except (TypeError, ValueError):
        item_printed = None
    meta_surface = _meta_surface_index(meta)
    meta_printed = _meta_printed_page(meta)
    has_meta_page = meta_surface is not None or meta_printed is not None
    if required and not has_meta_page:
        return False
    matched = False
    if item_surface is not None and meta_surface is not None:
        if meta_surface != item_surface:
            return False
        matched = True
    if item_printed is not None and meta_printed is not None:
        if meta_printed != item_printed:
            return False
        matched = True
    if required:
        return matched or (
            (item_surface is None and item_printed is None and has_meta_page)
        )
    if (item_surface is not None or item_printed is not None) and has_meta_page and not matched:
        # One side provided page identity that did not match the other side's field.
        if item_surface is not None and meta_surface is not None:
            return False
        if item_printed is not None and meta_printed is not None:
            return False
    return True


def _entry_matches_planted(item: dict[str, Any], entry: dict[str, Any]) -> bool:
    if not _planted_work_ok(item, entry):
        return False
    meta = _as_dict(entry.get("meta"))
    measure_id = str(item.get("measure_id") or "")
    grades = _as_dict(entry.get("grades"))
    edits = _as_dict(entry.get("measure_mei_edits"))
    if measure_id and (measure_id in grades or measure_id in edits):
        return _page_identity_matches(item, meta, required=False)
    system = str(item.get("system") or "")
    if system and (
        system in {str(k) for k in _as_dict(entry.get("system_grades"))}
        or system in {str(k) for k in _as_dict(entry.get("system_mei_edits"))}
    ):
        return _page_identity_matches(item, meta, required=True)
    return False


def _planted_detected(item: dict[str, Any], entries: Iterable[tuple[str, dict[str, Any]]]) -> tuple[bool, str]:
    measure_id = str(item.get("measure_id") or "")
    system = str(item.get("system") or "")
    bar_hit = False
    sys_hit = False
    for _key, entry in entries:
        if not _planted_work_ok(item, entry):
            continue
        meta = _as_dict(entry.get("meta"))
        grades = _as_dict(entry.get("grades"))
        system_grades = _as_dict(entry.get("system_grades"))
        measure_edits = _as_dict(entry.get("measure_mei_edits"))
        system_edits = _as_dict(entry.get("system_mei_edits"))
        if _page_identity_matches(item, meta, required=False):
            if measure_id in measure_edits:
                bar_hit = True
            if measure_id in grades:
                grade, _note = grade_and_note(grades[measure_id])
                if grade in {"minor", "major"} or note_is_unresolved(grades[measure_id]):
                    bar_hit = True
        rec = None
        if system and _page_identity_matches(item, meta, required=True):
            rec = system_grades.get(system)
            if rec is None and system.isdigit():
                rec = system_grades.get(int(system))
            if rec is None:
                rec = system_grades.get(str(system))
            if rec is not None:
                grade, _note = grade_and_note(rec)
                if grade in {"minor", "major"} or note_is_unresolved(rec):
                    sys_hit = True
            if system in {str(k) for k in system_edits} or (system.isdigit() and int(system) in system_edits):
                sys_hit = True
    if bar_hit:
        return True, "bar"
    if sys_hit:
        return True, "system"
    return False, ""


def _assert_calibration_bundle_keys(bundle_data: dict[str, Any], run_id: str) -> dict[str, dict[str, Any]]:
    prefix = f"{CALIBRATION_STORAGE_PREFIX_BASE}{run_id}:"
    entries = _bundle_entries(bundle_data)
    keyed: dict[str, dict[str, Any]] = {}
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        if not isinstance(key, str) or not key.startswith(prefix):
            raise ValueError(f"Calibration bundle contains a non-matching storage key: {key!r}")
        keyed[key] = entry
    return keyed


def _rate_block(detected: int, planted: int) -> dict[str, Any]:
    low, high = wilson_ci(detected, planted)
    return {
        "planted": planted,
        "detected": detected,
        "catch_rate": (detected / planted) if planted else 0.0,
        "wilson_ci_95": [low, high],
    }


def _parse_utc_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _entry_work_key_exact(entry: dict[str, Any], known_works: set[str] | None = None) -> str:
    meta = _as_dict(entry.get("meta"))
    unit = str(meta.get("unit_id") or "").strip()
    if unit:
        cand = unit[:-5] if unit.endswith("_corr") else unit
        if known_works is None or cand in known_works:
            return cand
    edited_name = Path(str(meta.get("edited_mei_rel") or "")).name
    if edited_name.endswith("_corr.mei"):
        cand = edited_name[:-9]
        if known_works is None or cand in known_works:
            return cand
    elif edited_name.endswith(".mei"):
        cand = edited_name[:-4]
        if known_works is None or cand in known_works:
            return cand
    review_id = str(meta.get("review_id") or "").strip()
    if review_id:
        match = re.fullmatch(r"review_(.+)_p\d+(?:_\d+)?", review_id)
        if match:
            cand = match.group(1)
            if known_works is None or cand in known_works:
                return cand
    return ""


def _dedupe_calibration_entries(
    entries: list[tuple[str, dict[str, Any]]],
    known_works: set[str] | None = None,
) -> list[tuple[str, str, dict[str, Any]]]:
    """Reconcile calibration bundle entries once by (work_key, surface_index, printed_page), newest wins."""
    latest: dict[tuple[str, int | None, int | None, str], tuple[tuple[int, float, int], str, str, dict[str, Any]]] = {}
    for order, (key, entry) in enumerate(entries):
        meta = _as_dict(entry.get("meta"))
        work_key = _entry_work_key_exact(entry, known_works=known_works)
        surface = _meta_surface_index(meta)
        printed_raw = meta.get("printed_page")
        try:
            printed = int(printed_raw) if printed_raw is not None and not isinstance(printed_raw, bool) else None
        except (TypeError, ValueError):
            printed = None
        fallback_slot = "" if (work_key and (surface is not None or printed is not None)) else key
        slot = (work_key, surface, printed, fallback_slot)
        parsed = _parse_utc_timestamp(entry.get("saved_utc"))
        rank = (1, parsed.timestamp(), order) if parsed is not None else (0, 0.0, order)
        prev = latest.get(slot)
        if prev is None or rank >= prev[0]:
            latest[slot] = (rank, key, work_key, entry)
    return [(key, wk, entry) for _rank, key, wk, entry in latest.values()]


def score_calibration_bundle(key_data: dict[str, Any], bundle_data: dict[str, Any], *, reveal: bool = False) -> dict[str, Any]:
    """Score a blinded calibration bundle against a sealed key. Pure stdlib."""
    key_data = _as_dict(key_data)
    expected_key = sha256_json({k: v for k, v in key_data.items() if k != "key_sha256"})
    recorded_key = key_data.get("key_sha256")
    if recorded_key != expected_key:
        raise ValueError("calibration_key.json key_sha256 does not match the sealed payload")
    run_id = key_data.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("calibration key is missing run_id")
    planted = [item for item in _as_list(key_data.get("planted")) if isinstance(item, dict)]
    keyed_entries = _assert_calibration_bundle_keys(_as_dict(bundle_data), run_id)
    unplanted_by_work = {
        str(work.get("work_key") or work.get("key") or ""): {str(x) for x in _as_list(work.get("unplanted_measure_ids"))}
        for work in _as_list(key_data.get("works"))
        if isinstance(work, dict) and (work.get("work_key") or work.get("key"))
    }
    known_works = set(unplanted_by_work) | {str(item.get("work_key") or "") for item in planted if item.get("work_key")}
    deduped = _dedupe_calibration_entries(list(keyed_entries.items()), known_works=known_works or None)
    deduped_pairs = [(key, entry) for key, _wk, entry in deduped]

    detected_bar = detected_system = 0
    by_type: dict[str, list[int]] = {}
    by_clef: dict[str, list[int]] = {"c_clef": [0, 0], "g_f_clef": [0, 0]}
    revealed: list[dict[str, Any]] = []
    planted_by_work: dict[str, set[str]] = {}
    for item in planted:
        wk = str(item.get("work_key") or "")
        mid = str(item.get("measure_id") or "")
        if mid:
            planted_by_work.setdefault(wk, set()).add(mid)

    for item in planted:
        hit, level = _planted_detected(item, deduped_pairs)
        error_type = str(item.get("error_type") or "unknown")
        bucket = by_type.setdefault(error_type, [0, 0])
        bucket[0] += 1
        clef_group = str(item.get("clef_group") or "")
        if clef_group not in by_clef:
            by_clef[clef_group] = [0, 0]
        by_clef[clef_group][0] += 1
        if hit:
            bucket[1] += 1
            by_clef[clef_group][1] += 1
            if level == "bar":
                detected_bar += 1
            else:
                detected_system += 1
        if reveal:
            revealed.append({
                "work_key": item.get("work_key"),
                "measure_id": item.get("measure_id"),
                "error_type": error_type,
                "clef_group": clef_group,
                "detected": hit,
                "level": level or None,
            })

    reviewed_unplanted = 0
    false_alarms = 0
    seconds: list[float] = []
    fallback_unplanted = {str(x) for x in _as_list(key_data.get("unplanted_measure_ids"))}
    has_work_scoped_unplanted = bool(unplanted_by_work)

    seen_unplanted: set[tuple[str, str]] = set()
    for _key, work_key, entry in deduped:
        grades = _as_dict(entry.get("grades"))
        edits = _as_dict(entry.get("measure_mei_edits"))
        measure_ids = {str(mid) for mid in grades} | {str(mid) for mid in edits}
        work_planted = planted_by_work.get(work_key, set())
        if has_work_scoped_unplanted:
            allowed_unplanted = unplanted_by_work.get(work_key)
        else:
            allowed_unplanted = fallback_unplanted if fallback_unplanted else None
        for mid in measure_ids:
            record = grades.get(mid)
            rec = record if isinstance(record, dict) else {}
            grade, _note = grade_and_note(record) if record is not None else ("", "")
            sec = _finite_seconds(rec.get("seconds"))
            method = rec.get("grading_method")
            if sec is not None and method != "bulk_pass":
                seconds.append(sec)
            if mid in work_planted:
                continue
            if has_work_scoped_unplanted:
                if allowed_unplanted is None or mid not in allowed_unplanted:
                    continue
            elif allowed_unplanted is not None and mid not in allowed_unplanted:
                continue
            token = (work_key, mid)
            if token in seen_unplanted:
                continue
            bulk_only = method == "bulk_pass" and grade == "pass" and not note_is_unresolved(record or {})
            edited = mid in edits
            flagged = grade in {"minor", "major"} or note_is_unresolved(record or {}) or edited
            reviewed = edited or (bool(grade or (isinstance(rec.get("note"), str) and rec.get("note").strip())) and not bulk_only)
            if reviewed:
                seen_unplanted.add(token)
                reviewed_unplanted += 1
                if flagged:
                    false_alarms += 1

    detected = detected_bar + detected_system
    planted_count = len(planted)
    low, high = wilson_ci(detected, planted_count)
    bar_low, bar_high = wilson_ci(detected_bar, planted_count)
    summary = {
        "schema_version": 1,
        "kind": "calibration-summary",
        "run_id": key_data.get("run_id"),
        "planted_count": planted_count,
        "detected_count": detected,
        "detected_bar_level": detected_bar,
        "detected_system_only": detected_system,
        "catch_rate": (detected / planted_count) if planted_count else 0.0,
        "wilson_ci_95": [low, high],
        "wilson_ci_95_nominal": True,
        "bar_level_catch_rate": (detected_bar / planted_count) if planted_count else 0.0,
        "bar_level_wilson_ci_95": [bar_low, bar_high],
        "reviewed_unplanted_bars": reviewed_unplanted,
        "false_alarm_count": false_alarms,
        "false_alarm_rate": (false_alarms / reviewed_unplanted) if reviewed_unplanted else 0.0,
        "by_error_type": {
            name: _rate_block(vals[1], vals[0]) for name, vals in sorted(by_type.items())
        },
        "by_clef_group": {
            name: _rate_block(vals[1], vals[0]) for name, vals in sorted(by_clef.items()) if vals[0] or name in {"c_clef", "g_f_clef"}
        },
        "median_seconds_per_bar": round(float(statistics.median(seconds)), 1) if seconds else None,
        "key_sha256": recorded_key,
        "bundle_sha256": sha256_json(bundle_data),
        "scored_utc": _now_utc(),
        "reveal": bool(reveal),
    }
    if reveal:
        summary["items"] = revealed
    return summary


def format_review_change_text(work_status: dict[str, Any], *, calibration_summary: dict[str, Any] | None = None) -> str:
    """Deterministic honest review-header prose from measured counts only."""
    work_status = _as_dict(work_status)
    tier = work_status.get("review_tier") or "ai-audited"
    state = work_status.get("acceptance_state") or "unreviewed"
    manual = int(work_status.get("bars_passed_manual") or 0)
    bulk = int(work_status.get("bars_passed_bulk") or 0)
    total_bars = int(work_status.get("total_bars") or 0)
    systems_passed = int(work_status.get("systems_passed") or 0)
    total_systems = int(work_status.get("total_systems") or 0)
    seconds_total = float(work_status.get("seconds_total") or 0)
    median = work_status.get("median_seconds_per_bar")
    reviewers = [str(name) for name in _as_list(work_status.get("reviewers")) if str(name).strip()]
    music = str(work_status.get("music_sha256") or "")
    granularity = work_status.get("granularity") or ""
    parts = [
        f"Human review status: {tier}",
        f"acceptance {state}",
    ]
    if granularity:
        parts.append(f"granularity {granularity}")
    bar_txt = f"manual bars {manual}/{total_bars}"
    if bulk:
        bar_txt += f" (+ {bulk} bulk-passed)"
    parts.append(bar_txt)
    parts.append(f"systems {systems_passed}/{total_systems}")
    if seconds_total > 0:
        timing = f"{seconds_total:g}s"
        if isinstance(median, (int, float)):
            timing += f" (median {float(median):.1f}s/bar)"
        parts.append(timing)
    if reviewers:
        parts.append("reviewer " + ", ".join(reviewers) if len(reviewers) == 1 else "reviewers " + ", ".join(reviewers))
    if music:
        parts.append(f"music_sha256={music[:12]}")
    if calibration_summary:
        catch = calibration_summary.get("catch_rate")
        ci = calibration_summary.get("wilson_ci_95") or [0.0, 0.0]
        if isinstance(catch, (int, float)) and isinstance(ci, (list, tuple)) and len(ci) == 2:
            parts.append(
                f"calibration catch rate {float(catch):.3f} (95% CI {float(ci[0]):.3f}–{float(ci[1]):.3f})"
            )
    text = "; ".join(parts) + "."
    for banned in ("0 issues", "human-verified"):
        if banned in text:
            text = text.replace(banned, "measured review counts")
    return text


def _assert_single_review_status_change(root: ET.Element, expected: str) -> None:
    heads = [node for node in list(root) if isinstance(node.tag, str) and _local(node.tag) == "meiHead"]
    if not heads:
        heads = [node for node in root.iter() if isinstance(node.tag, str) and _local(node.tag) == "meiHead"]
    if len(heads) != 1:
        raise RuntimeError("Synced MEI must contain exactly one <meiHead>")
    revisions = [
        node for node in list(heads[0]) if isinstance(node.tag, str) and _local(node.tag) == "revisionDesc"
    ]
    if len(revisions) != 1:
        raise RuntimeError("Synced MEI must contain exactly one meiHead/revisionDesc")
    changes = [
        node
        for node in list(revisions[0])
        if isinstance(node.tag, str) and _local(node.tag) == "change" and node.get("type") == "review-status"
    ]
    if len(changes) != 1:
        raise RuntimeError("Synced MEI must contain exactly one review-status <change> under revisionDesc")
    paragraph = None
    for node in changes[0].iter():
        if isinstance(node.tag, str) and _local(node.tag) == "p":
            paragraph = "".join(node.itertext())
            break
    if paragraph != expected:
        raise RuntimeError("Synced review-status <changeDesc><p> text does not match the expected header")


def _review_change_xml(*, text: str, resp: str, date_iso: str) -> str:
    return (
        f'<change xml:id="change_review_status" isodate="{_xml_escape(date_iso)}" '
        f'resp="{_xml_escape(resp)}" type="review-status">'
        f"<changeDesc><p>{_xml_escape(text)}</p></changeDesc></change>"
    )


def _mask_xml_comments(text: str) -> str:
    """Mask comments, processing instructions, and CDATA so header scans ignore them."""
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        starts = []
        comment = text.find("<!--", index)
        pi = text.find("<?", index)
        cdata = text.find("<![CDATA[", index)
        if comment >= 0:
            starts.append((comment, "comment"))
        if pi >= 0:
            starts.append((pi, "pi"))
        if cdata >= 0:
            starts.append((cdata, "cdata"))
        if not starts:
            out.append(text[index:])
            break
        start, kind = min(starts, key=lambda item: item[0])
        out.append(text[index:start])
        if kind == "comment":
            end = text.find("-->", start + 4)
            close = 3
        elif kind == "pi":
            end = text.find("?>", start + 2)
            close = 2
        else:
            end = text.find("]]>", start + 9)
            close = 3
        if end < 0:
            out.append(" " * (length - start))
            break
        out.append(" " * (end + close - start))
        index = end + close
    return "".join(out)


def _detect_newline(raw: bytes) -> str:
    return "\r\n" if b"\r\n" in raw else "\n"


def _find_uncommented(masked: str, pattern: str, start: int = 0) -> int:
    return masked.find(pattern, start)


def _music_span(text: str) -> tuple[int, int]:
    masked = _mask_xml_comments(text)
    start = masked.find("<music")
    if start < 0:
        raise ValueError("No <music> element")
    close = masked.find("</music>", start)
    if close < 0:
        raise ValueError("Unclosed <music> element")
    return start, close + len("</music>")


def _open_tag_end(text: str, start: int) -> int:
    gt = text.find(">", start)
    if gt < 0:
        raise ValueError("Unclosed XML tag")
    return gt


def _revision_desc_span(head: str) -> tuple[int, int, bool] | None:
    masked = _mask_xml_comments(head)
    start = masked.find("<revisionDesc")
    if start < 0:
        return None
    end_open = _open_tag_end(head, start)
    self_closing = head[end_open - 1] == "/"
    if self_closing:
        return start, end_open + 1, True
    close = masked.find("</revisionDesc>", end_open)
    if close < 0:
        raise ValueError("Unclosed <revisionDesc>")
    return start, close + len("</revisionDesc>"), False


def _mei_head_close(head: str) -> int:
    masked = _mask_xml_comments(head)
    close = masked.find("</meiHead>")
    if close < 0:
        raise ValueError("No </meiHead> to host review-status change")
    return close


def _find_review_change_span(head: str) -> tuple[int, int] | None:
    masked = _mask_xml_comments(head)
    index = 0
    while True:
        start = masked.find("<change", index)
        if start < 0:
            return None
        end_open = _open_tag_end(head, start)
        opening = head[start : end_open + 1]
        if 'xml:id="change_review_status"' in opening or "xml:id='change_review_status'" in opening:
            close = masked.find("</change>", end_open)
            if close < 0:
                raise ValueError("Unclosed generated review-status <change>")
            return start, close + len("</change>")
        index = end_open + 1


def _work_status_key(work_status: dict[str, Any]) -> str:
    return str(work_status.get("work_key") or work_status.get("key") or "")


def _validate_manifest_signoffs(
    work_status: dict[str, Any],
    pre_mei_sha256: str,
    manifest_paths: list[Path | str] | None,
) -> None:
    if not manifest_paths:
        return
    work_key = _work_status_key(work_status)
    for manifest in manifest_paths:
        data = json.loads(Path(manifest).read_text(encoding="utf-8"))
        for entry in data.get("works", []):
            if not isinstance(entry, dict):
                continue
            if entry.get("key") not in {work_key, work_status.get("key"), work_status.get("work_key")}:
                continue
            review = entry.get("review")
            if not isinstance(review, dict):
                continue
            recorded = review.get("input_sha256")
            if isinstance(recorded, str) and recorded and recorded != pre_mei_sha256:
                raise ValueError(
                    f"Refusing to renew stale review.input_sha256 in {manifest} for {work_key}"
                )


def sync_mei_review_change(
    mei_path: Path | str,
    work_status: dict[str, Any],
    *,
    resp: str = "#resp.editor",
    date_iso: str | None = None,
    calibration_summary: dict[str, Any] | None = None,
    manifest_paths: list[Path | str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Insert or replace the generated review-status <change> without rewriting <music>."""
    path = Path(mei_path)
    raw = path.read_bytes()
    newline = _detect_newline(raw)
    original = raw.decode("utf-8")
    pre_targets = compute_mei_review_targets(path)
    if work_status.get("mei_sha256") != pre_targets["mei_sha256"]:
        raise ValueError("work_status.mei_sha256 does not match the live MEI")
    if work_status.get("music_sha256") != pre_targets["music_sha256"]:
        raise ValueError("work_status.music_sha256 does not match the live MEI")
    if work_status.get("changed_since_review"):
        raise ValueError("Refusing header sync while changed_since_review is true")
    _validate_manifest_signoffs(work_status, pre_targets["mei_sha256"], manifest_paths)

    music_start, music_end = _music_span(original)
    head = original[:music_start]
    music_slice = original[music_start:music_end]
    tail = original[music_end:]
    date_iso = date_iso or datetime.now(timezone.utc).date().isoformat()
    text = format_review_change_text(work_status, calibration_summary=calibration_summary)
    change_xml = _review_change_xml(text=text, resp=resp, date_iso=date_iso)
    change_span = _find_review_change_span(head)
    if change_span is not None:
        new_head = head[: change_span[0]] + change_xml + head[change_span[1] :]
    else:
        rev = _revision_desc_span(head)
        if rev is not None:
            start, end, self_closing = rev
            if self_closing:
                replacement = (
                    f"<revisionDesc>{newline}         {change_xml}{newline}      </revisionDesc>"
                )
                new_head = head[:start] + replacement + head[end:]
            else:
                close = head.rfind("</revisionDesc>", start, end)
                new_head = (
                    head[:close]
                    + f"         {change_xml}{newline}      "
                    + head[close:]
                )
        else:
            close = _mei_head_close(head)
            block = (
                f"      <revisionDesc>{newline}         {change_xml}{newline}      </revisionDesc>{newline}   "
            )
            new_head = head[:close] + block + head[close:]
    updated = new_head + music_slice + tail
    updated_start, updated_end = _music_span(updated)
    if updated[updated_start:updated_end] != music_slice:
        raise RuntimeError("Review header sync mutated <music> bytes")
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    parsed = ET.fromstring(updated.encode("utf-8"), parser=parser)
    _assert_single_review_status_change(parsed, text)
    result = {
        "mei_path": path.as_posix(),
        "dry_run": dry_run,
        "changed": updated != original,
        "text": text,
        "music_sha256": work_status.get("music_sha256"),
    }
    if dry_run:
        result["mei_sha256"] = sha256_text(updated)
        return result
    atomic_write_bytes(path, updated.encode("utf-8"))
    new_sha = sha256_file(path)
    result["mei_sha256"] = new_sha
    if manifest_paths:
        work_key = _work_status_key(work_status)
        for manifest in manifest_paths:
            manifest_path = Path(manifest)
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            for entry in data.get("works", []):
                if not isinstance(entry, dict):
                    continue
                if entry.get("key") not in {work_key, work_status.get("key"), work_status.get("work_key")}:
                    continue
                review = entry.get("review")
                if isinstance(review, dict) and review.get("input_sha256") == pre_targets["mei_sha256"]:
                    review["input_sha256"] = new_sha
            atomic_write_json(manifest_path, data)
        result["manifests_updated"] = [Path(p).as_posix() for p in manifest_paths]
    return result


def verify_generated_review_headers(
    root: Path | str,
    works: list[dict[str, Any]],
    *,
    calibration_summary: dict[str, Any] | None = None,
) -> list[str]:
    """Check generated type=review-status headers; ignore legacy Band 1 <change> elements."""
    root = Path(root)
    errors: list[str] = []
    status_by_key = {
        str(work.get("work_key") or work.get("key") or ""): work for work in works
    }
    for work in works:
        rel = work.get("file")
        if not rel:
            continue
        path = root / rel if not Path(rel).is_absolute() else Path(rel)
        if not path.is_file():
            continue
        raw = path.read_bytes()
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        try:
            tree = ET.fromstring(raw, parser=parser)
        except ET.ParseError as exc:
            errors.append(f"{rel}: MEI XML parse failed: {exc}")
            continue
        generated = [
            node
            for node in tree.iter()
            if isinstance(node.tag, str)
            and _local(node.tag) == "change"
            and node.get("type") == "review-status"
        ]
        if not generated:
            continue
        try:
            expected_probe = format_review_change_text(
                status_by_key.get(str(work.get("work_key") or work.get("key") or ""), work),
                calibration_summary=calibration_summary,
            )
            _assert_single_review_status_change(tree, expected_probe)
        except RuntimeError as exc:
            errors.append(f"{rel}: {exc}")
        music_sha = music_sha256_from_root(tree)
        change = generated[0]
        body = "".join(change.itertext())
        prefix = _MUSIC_SHA_IN_TEXT_RE.search(body)
        if not prefix or prefix.group(1) != music_sha[:12]:
            errors.append(f"{rel}: generated review header music_sha256 prefix drifted")
        status = status_by_key.get(str(work.get("work_key") or work.get("key") or ""), work)
        expected = format_review_change_text(status, calibration_summary=calibration_summary)
        inner = None
        for node in change.iter():
            if isinstance(node.tag, str) and _local(node.tag) == "p":
                inner = "".join(node.itertext())
                break
        actual = inner if inner is not None else body.strip()
        if actual != expected:
            errors.append(f"{rel}: generated review header text drifted")
    return errors


def _tracked_page_review(work: dict[str, Any], page: dict[str, Any]) -> dict[str, Any] | None:
    reviews = work.get("page_reviews")
    if not isinstance(reviews, dict):
        return None
    for key in (page.get("bsb_stem"), str(page.get("printed_page") or ""), page.get("surface_id")):
        if key and isinstance(reviews.get(key), dict):
            return reviews[key]
    return None


def load_position_receipts(directory: Path | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if directory is None or not Path(directory).is_dir():
        return out
    for path in sorted(Path(directory).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            key = str(data.get("work_key") or data.get("key") or path.stem)
            out[key] = data
    return out


_load_position_receipts = load_position_receipts


def position_receipt_valid(receipt: dict[str, Any] | None, *, mei_sha256: str, music_sha256: str) -> bool:
    return _position_receipt_ok(receipt, mei_sha256=mei_sha256, music_sha256=music_sha256)


def _assert_production_bundle(bundle: dict[str, Any] | None) -> None:
    if not isinstance(bundle, dict):
        return
    for key in _bundle_entries(bundle):
        if not isinstance(key, str) or not key.startswith(PRODUCTION_STORAGE_PREFIX):
            raise ValueError(f"Production review bundle contains a non-production storage key: {key!r}")


def _work_matches_entry(work_key: str, mei_rel: str | None, meta: dict[str, Any]) -> bool:
    edited = str(meta.get("edited_mei_rel") or "")
    unit = str(meta.get("unit_id") or "")
    review_id = str(meta.get("review_id") or "")
    if mei_rel and edited and edited == mei_rel:
        return True
    if unit in {work_key, f"{work_key}_corr"}:
        return True
    if review_id and re.fullmatch(rf"review_{re.escape(work_key)}_p\d+(?:_\d+)?", review_id):
        return True
    return False


def resolve_surface_index_strict(meta: dict[str, Any], pages: list[dict[str, Any]] | None) -> int | None:
    """Resolve surface_index from all supplied page identifiers; raise ValueError on conflicts."""
    if not pages:
        index = meta.get("surface_index")
        return index if isinstance(index, int) and not isinstance(index, bool) else None
    resolved: list[tuple[str, int]] = []
    valid_indices = {int(page.get("surface_index") or 0) for page in pages}
    index = meta.get("surface_index")
    if isinstance(index, int) and not isinstance(index, bool):
        if index not in valid_indices:
            raise ValueError(f"surface_index {index} does not match any live MEI surface")
        resolved.append(("surface_index", index))
    elif isinstance(index, str) and index.isdecimal():
        idx_i = int(index)
        if idx_i not in valid_indices:
            raise ValueError(f"surface_index {idx_i} does not match any live MEI surface")
        resolved.append(("surface_index", idx_i))
    surface_id = meta.get("surface_id")
    if surface_id:
        hits = [int(page["surface_index"]) for page in pages if str(page.get("surface_id") or "") == str(surface_id)]
        if not hits:
            raise ValueError(f"surface_id {surface_id!r} does not match any live MEI surface")
        if len(set(hits)) == 1:
            resolved.append(("surface_id", hits[0]))
    stem = meta.get("physical_bsb_stem") or meta.get("bsb_stem")
    if stem:
        hits = [int(page["surface_index"]) for page in pages if str(page.get("bsb_stem") or "") == str(stem)]
        if len(set(hits)) == 1:
            resolved.append(("bsb_stem", hits[0]))
    printed = meta.get("printed_page")
    try:
        printed_n = int(printed) if printed is not None and not isinstance(printed, bool) else None
    except (TypeError, ValueError):
        printed_n = None
    if printed_n is not None:
        hits = []
        for page in pages:
            try:
                if int(page.get("printed_page")) == printed_n:
                    hits.append(int(page["surface_index"]))
            except (TypeError, ValueError):
                continue
        if len(set(hits)) == 1:
            resolved.append(("printed_page", hits[0]))
    review_id = meta.get("review_id")
    if isinstance(review_id, str) and review_id:
        match = re.search(r"_p(\d+)(?:_(\d+))?$", review_id)
        if match:
            idx_r = int(match.group(1))
            if idx_r in valid_indices:
                resolved.append(("review_id", idx_r))
            if match.group(2):
                hits = [int(page["surface_index"]) for page in pages
                        if str(page.get("bsb_stem") or "").endswith(f"_{match.group(2)}")]
                if len(set(hits)) == 1:
                    resolved.append(("review_id_stem", hits[0]))
    if not resolved:
        return None
    first_label, first_idx = resolved[0]
    for label, cand_idx in resolved[1:]:
        if cand_idx != first_idx:
            raise ValueError(f"{first_label} ({first_idx}) conflicts with {label} ({cand_idx})")
    return first_idx


def _resolve_bundle_surface_index(meta: dict[str, Any], pages: list[dict[str, Any]] | None) -> int | None:
    return resolve_surface_index_strict(meta, pages)


def _bundle_pages_for_work(
    bundle: dict[str, Any] | None,
    work_key: str,
    mei_rel: str | None = None,
    pages: list[dict[str, Any]] | None = None,
) -> dict[int, dict[str, Any]]:
    matched: dict[int, tuple[tuple[int, float, int], dict[str, Any]]] = {}
    if not isinstance(bundle, dict):
        return {}
    for order, (storage_key, entry) in enumerate(_bundle_entries(bundle).items()):
        if not isinstance(entry, dict):
            continue
        if not isinstance(storage_key, str) or not storage_key.startswith(PRODUCTION_STORAGE_PREFIX):
            continue
        meta = _as_dict(entry.get("meta"))
        if not _work_matches_entry(work_key, mei_rel, meta):
            continue
        index = resolve_surface_index_strict(meta, pages)
        if index is None:
            continue
        parsed = _parse_utc_timestamp(entry.get("saved_utc"))
        rank = (1, parsed.timestamp(), order) if parsed is not None else (0, 0.0, order)
        prev = matched.get(index)
        if prev is None or rank >= prev[0]:
            matched[index] = (rank, entry)
    return {idx: item[1] for idx, item in matched.items()}


def _assert_tracked_output_safe(payload: Any, path: str = "$") -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            _assert_tracked_output_safe(value, f"{path}.{key}")
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            _assert_tracked_output_safe(value, f"{path}[{index}]")
    elif isinstance(payload, str):
        normalized = payload.replace("\\", "/")
        if (
            normalized.startswith("/")
            or re.match(r"^[A-Za-z]:/", normalized)
            or _RUNS_PATH_RE.search(normalized)
        ):
            raise ValueError(f"Tracked review status contains a forbidden path at {path}: {payload}")


def _compact_review_status(payload: dict[str, Any]) -> dict[str, Any]:
    compact = copy.deepcopy(payload)
    for work in compact.get("works", []):
        if not isinstance(work, dict):
            continue
        hashes = work.pop("measure_target_hashes", None)
        if isinstance(hashes, dict):
            work["measure_targets_sha256"] = sha256_json(hashes)
        for page in work.get("pages") or []:
            if not isinstance(page, dict):
                continue
            page.pop("manual_bar_seconds", None)
            page_hashes = page.pop("measure_target_hashes", None)
            if isinstance(page_hashes, dict):
                page["measure_targets_sha256"] = sha256_json(page_hashes)
        work.pop("manual_bar_seconds", None)
    return compact


def _manifest_consistency_errors(
    editorial: dict[str, Any],
    works_manifest: dict[str, Any],
) -> list[str]:
    errors: list[str] = []
    editorial_works = [w for w in editorial.get("works", []) if isinstance(w, dict)]
    works = [w for w in works_manifest.get("works", []) if isinstance(w, dict)]
    editorial_keys = [str(w.get("key") or "") for w in editorial_works]
    works_keys = [str(w.get("key") or "") for w in works]
    if len(editorial_keys) != len(set(editorial_keys)):
        errors.append("duplicate work keys in validation/editorial-works.json")
    if len(works_keys) != len(set(works_keys)):
        errors.append("duplicate work keys in validation/works.json")
    if editorial_keys != works_keys and set(editorial_keys) != set(works_keys):
        errors.append("validation/works.json and validation/editorial-works.json work keys differ")
    works_by_key = {str(w.get("key")): w for w in works if w.get("key")}
    for work in editorial_works:
        key = str(work.get("key") or "")
        other = works_by_key.get(key)
        if other is None:
            errors.append(f"works.json missing {key}")
            continue
        for field in ("file", "editorial_status", "review"):
            if work.get(field) != other.get(field):
                errors.append(f"{key}.{field} differs between works.json and editorial-works.json")
    extra = set(works_keys) - set(editorial_keys)
    for key in sorted(extra):
        errors.append(f"editorial-works.json missing {key}")
    return errors


def _payload_field_diffs(tracked: Any, rebuilt: Any, path: str = "$") -> list[str]:
    if type(tracked) is not type(rebuilt) and not (
        isinstance(tracked, (int, float)) and isinstance(rebuilt, (int, float))
    ):
        return [f"{path} type drifted"]
    if isinstance(tracked, dict) and isinstance(rebuilt, dict):
        errors: list[str] = []
        for key in sorted(set(tracked) | set(rebuilt), key=str):
            if key not in tracked:
                errors.append(f"{path}.{key} missing from tracked")
            elif key not in rebuilt:
                errors.append(f"{path}.{key} extra in tracked")
            else:
                errors.extend(_payload_field_diffs(tracked[key], rebuilt[key], f"{path}.{key}"))
        return errors
    if isinstance(tracked, list) and isinstance(rebuilt, list):
        if len(tracked) != len(rebuilt):
            return [f"{path} length drifted: tracked={len(tracked)} rebuilt={len(rebuilt)}"]
        errors = []
        for index, (left, right) in enumerate(zip(tracked, rebuilt)):
            errors.extend(_payload_field_diffs(left, right, f"{path}[{index}]"))
        return errors
    if tracked != rebuilt:
        return [f"{path} drifted: tracked={tracked!r} rebuilt={rebuilt!r}"]
    return []


def build_corpus_review_status(
    root: Path | str,
    *,
    editorial_manifest: Path | str | None = None,
    works_manifest: Path | str | None = None,
    bundle: dict[str, Any] | None = None,
    calibration_summary: dict[str, Any] | None = None,
    position_receipts_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build deterministic tracked review status from manifests + MEI topology."""
    root = Path(root)
    editorial_path = Path(editorial_manifest) if editorial_manifest else root / load_edition_config(root).paths.editorial_works
    works_path = Path(works_manifest) if works_manifest else root / load_edition_config(root).paths.works_manifest
    editorial = json.loads(editorial_path.read_text(encoding="utf-8"))
    works_manifest_data = json.loads(works_path.read_text(encoding="utf-8")) if works_path.is_file() else {"works": []}
    works_by_key = {w["key"]: w for w in works_manifest_data.get("works", []) if isinstance(w, dict) and "key" in w}
    receipts = _load_position_receipts(Path(position_receipts_dir) if position_receipts_dir else None)
    checks = load_work_review_checks(root)
    _assert_production_bundle(bundle)

    works_out: list[dict[str, Any]] = []
    for work in editorial.get("works", []):
        key = work["key"]
        mei_path = root / work["file"]
        targets = compute_mei_review_targets(mei_path)
        merged_work = {**works_by_key.get(key, {}), **work}
        hash_bound = _work_review_hash_bound(merged_work, targets["mei_sha256"])
        recorded = (merged_work.get("review") or {}).get("input_sha256") if isinstance(merged_work.get("review"), dict) else None
        hash_mismatch = isinstance(recorded, str) and recorded and recorded != targets["mei_sha256"]
        position_ok = _position_receipt_ok(
            receipts.get(key), mei_sha256=targets["mei_sha256"], music_sha256=targets["music_sha256"]
        )
        bundle_pages = _bundle_pages_for_work(
            bundle, key, mei_rel=str(work.get("file") or ""), pages=list(targets.get("pages") or []),
        )
        page_rows: list[dict[str, Any]] = []
        for page in targets["pages"]:
            overlay = bundle_pages.get(page["surface_index"], {})
            tracked = None if hash_mismatch else _tracked_page_review(merged_work, page)
            classified = classify_page_review(
                total_bars=page["total_bars"],
                total_systems=page["total_systems"],
                grades=_as_dict(overlay.get("grades")),
                system_grades=_as_dict(overlay.get("system_grades")),
                measure_mei_edits=_as_dict(overlay.get("measure_mei_edits")),
                system_mei_edits=_as_dict(overlay.get("system_mei_edits")),
                zone_edits=_as_dict(overlay.get("zone_edits")),
                facs_links=_as_dict(overlay.get("facs_links")),
                measure_target_hashes=page["measure_target_hashes"],
                system_target_hashes=page["system_target_hashes"],
                mei_sha256=targets["mei_sha256"],
                bundle_mei_sha256=_as_dict(overlay.get("meta")).get("mei_sha256"),
                tracked_review=tracked,
                work_hash_bound=hash_bound and not hash_mismatch,
                work_corrected=(merged_work.get("editorial_status") == "corrected" and hash_bound and not hash_mismatch),
                position_checked=position_ok,
            )
            page_rows.append({
                "surface_index": page["surface_index"],
                "surface_id": page["surface_id"],
                "bsb_stem": page["bsb_stem"],
                "printed_page": page["printed_page"],
                "total_systems": page["total_systems"],
                "total_bars": page["total_bars"],
                "measure_target_hashes": page["measure_target_hashes"],
                "system_target_hashes": page["system_target_hashes"],
                **classified,
            })
        work_status = classify_work_review(
            merged_work,
            pages=page_rows,
            mei_sha256=targets["mei_sha256"],
            music_sha256=targets["music_sha256"],
            position_receipt=receipts.get(key),
            work_review_checks=checks,
        )
        work_status["file"] = work["file"]
        work_status["mei_sha256"] = targets["mei_sha256"]
        work_status["music_sha256"] = targets["music_sha256"]
        work_status["measure_target_hashes"] = targets["measure_target_hashes"]
        work_status["header_text"] = format_review_change_text(
            work_status, calibration_summary=calibration_summary
        )
        works_out.append(work_status)

    tiers = {tier: 0 for tier in REVIEW_TIERS}
    for work in works_out:
        tiers[work["review_tier"]] = tiers.get(work["review_tier"], 0) + 1
    payload = {
        "schema_version": 1,
        "kind": "corpus-review-status",
        "total_works": len(works_out),
        "total_pages": sum(work["total_pages"] for work in works_out),
        "total_systems": sum(work["total_systems"] for work in works_out),
        "total_bars": sum(work["total_bars"] for work in works_out),
        "tiers": tiers,
        "works": works_out,
    }
    if calibration_summary:
        payload["calibration"] = {
            key: calibration_summary[key]
            for key in (
                "run_id", "planted_count", "detected_count", "catch_rate", "wilson_ci_95",
                "false_alarm_count", "false_alarm_rate", "key_sha256",
            )
            if key in calibration_summary
        }
    compact = _compact_review_status(payload)
    _assert_tracked_output_safe(compact)
    return compact


def verify_corpus_review_status(
    root: Path | str,
    status_path: Path | str | None = None,
    *,
    editorial_manifest: Path | str | None = None,
    works_manifest: Path | str | None = None,
    bundle: dict[str, Any] | None = None,
    calibration_summary: dict[str, Any] | None = None,
    position_receipts_dir: Path | str | None = None,
) -> dict[str, Any]:
    root = Path(root)
    status_path = Path(status_path) if status_path else root / "validation" / "review_status.json"
    editorial_path = Path(editorial_manifest) if editorial_manifest else root / load_edition_config(root).paths.editorial_works
    works_path = Path(works_manifest) if works_manifest else root / load_edition_config(root).paths.works_manifest
    tracked = json.loads(status_path.read_text(encoding="utf-8"))
    _assert_tracked_output_safe(tracked)
    editorial = json.loads(editorial_path.read_text(encoding="utf-8"))
    works_manifest_data = json.loads(works_path.read_text(encoding="utf-8")) if works_path.is_file() else {"works": []}
    errors: list[str] = []
    errors.extend(_manifest_consistency_errors(editorial, works_manifest_data))
    rebuilt = build_corpus_review_status(
        root,
        editorial_manifest=editorial_manifest,
        works_manifest=works_manifest,
        bundle=bundle,
        calibration_summary=calibration_summary,
        position_receipts_dir=position_receipts_dir,
    )
    tracked_keys = [str(w.get("work_key") or w.get("key") or "") for w in tracked.get("works", []) if isinstance(w, dict)]
    rebuilt_keys = [str(w.get("work_key") or w.get("key") or "") for w in rebuilt.get("works", [])]
    if len(tracked_keys) != len(set(tracked_keys)):
        errors.append("duplicate work keys in tracked review_status.json")
    if len(rebuilt_keys) != len(set(rebuilt_keys)):
        errors.append("duplicate work keys in rebuilt review status")
    missing = [key for key in rebuilt_keys if key not in tracked_keys]
    extra = [key for key in tracked_keys if key not in rebuilt_keys]
    for key in missing:
        errors.append(f"missing work {key}")
    for key in extra:
        errors.append(f"extra work {key}")
    if json_bytes(tracked) != json_bytes(rebuilt):
        diffs = _payload_field_diffs(tracked, rebuilt)
        errors.extend(diffs)
        if not diffs:
            errors.append("tracked review_status.json JSON bytes differ from rebuilt payload")
    header_errors = verify_generated_review_headers(
        root,
        rebuilt["works"],
        calibration_summary=calibration_summary if isinstance(calibration_summary, dict) else (
            tracked.get("calibration") if isinstance(tracked.get("calibration"), dict) else None
        ),
    )
    errors.extend(header_errors)
    # Preserve order while dropping duplicates from overlapping equality/missing reports.
    deduped: list[str] = []
    seen: set[str] = set()
    for error in errors:
        if error not in seen:
            seen.add(error)
            deduped.append(error)
    return {"ok": not deduped, "errors": deduped, "rebuilt": rebuilt}
