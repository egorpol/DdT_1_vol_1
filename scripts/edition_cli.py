#!/usr/bin/env python3
"""Compact JSON CLI for edition status, inspection, crops, patches, and docs.

Read-only commands start under ``python3 -S`` with the standard library only.
Heavy dependencies are imported lazily for crop / patch / finalize.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config
from edition_pipeline.work_spec import WORK_ID_RE
from edition_pipeline.audit_trail import _run_dir  # noqa: E402
from edition_pipeline.documentation import (  # noqa: E402
    check_docs,
    render_changelog_stub,
    render_handoff_status,
    render_readme_summary,
    render_readme_tables,
    sync_docs,
)
from edition_pipeline.fingerprints import diff_mei_elements, sha256_bytes, sha256_file  # noqa: E402
from edition_pipeline.ledger import LEDGER_FILENAME, verify_ledger_chain  # noqa: E402
from edition_pipeline.receipts import sha256_file as _receipt_sha  # noqa: E402,F401
from edition_pipeline.review_status import (  # noqa: E402
    MEI,
    XML_ID,
    _apply_measure_context_events,
    _apply_score_def,
    _copy_context,
    _index_clefs,
    _local,
    _music_element,
    _parse_mei,
    _surface_stem,
)
from edition_pipeline.work_spec import load_json_strict  # noqa: E402
from edition_pipeline.benchmark import (  # noqa: E402
    load_benchmark_protocol,
    protocol_readiness_counts,
    validate_benchmark_protocol,
)
from edition_pipeline.telemetry import (  # noqa: E402
    aggregate_directory_telemetry,
    compact_telemetry_summary,
    enrich_telemetry_model_revisions,
)

_TIME_CONSUMING_TAGS = frozenset({"note", "chord", "rest", "mRest", "space", "mSpace"})
_TIME_CONTAINER_TAGS = frozenset({"beam", "tuplet", "bTrem", "fTrem", "ligature"})
_NON_TIME_TAGS = frozenset({"clef", "custos", "sb", "pb", "barLine"})
_EVENT_CONTAINER_TAGS = _TIME_CONTAINER_TAGS | {"chord"}


class _CLIParseError(Exception):
    pass


class _JSONArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CLIParseError(message)

CODE_MARKERS = (
    ".py", ".js", ".mjs", ".yml", ".yaml",
)
CODE_NAMES = {"requirements.txt", "package.json"}
MANIFEST_NAMES = {
    "edition.toml",
    "validation/alignment_overrides.json",
    "validation/works.json",
    "validation/editorial-works.json",
    "validation/site-works.json",
    "validation/review_status.json",
    "validation/zone_overrides.json",
    "validation/kritische_bemerkungen.json",
}


def _emit(payload: dict[str, Any], *, pretty: bool, ok: bool = True) -> int:
    text = json.dumps(payload, ensure_ascii=False, indent=2 if pretty else None, separators=None if pretty else (",", ":"))
    stream = sys.stdout if ok else sys.stderr
    print(text, file=stream)
    return 0 if ok else 1


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _resolve_root(value: str | None) -> Path:
    return Path(value).resolve() if value else edition_root_for(Path.cwd())


def _resolve_mei(mei_or_work: str, root: Path) -> Path:
    path = Path(mei_or_work)
    if path.is_file():
        return path.resolve()
    candidate = root / mei_or_work
    if candidate.is_file():
        return candidate.resolve()
    cfg = load_edition_config(root)
    editorial = _load_json(root / cfg.paths.editorial_works)
    for work in editorial.get("works") or []:
        if work.get("key") == mei_or_work and work.get("file"):
            return (root / work["file"]).resolve()
    if WORK_ID_RE.fullmatch(mei_or_work):
        candidate = root / cfg.final_mei_rel(mei_or_work)
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(f"Could not resolve MEI or work key {mei_or_work!r}")


def _receipt_matches(path: Path, *, work_key: str | None, unit_id: str | None) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    recorded_work = data.get("work_key")
    recorded_unit = data.get("unit_id")
    name = path.name
    if work_key is not None:
        if recorded_work is not None:
            if recorded_work != work_key:
                return False
        elif name != f"{work_key}_finalization_receipt.json":
            return False
    if unit_id is not None:
        if recorded_unit is not None:
            if recorded_unit != unit_id:
                return False
        else:
            canonical_unit = name.endswith("_receipt.json") and (
                name == f"{unit_id}_receipt.json" or name.startswith(f"{unit_id}_")
            )
            if not canonical_unit:
                return False
    if work_key is None and unit_id is None:
        return True
    return True


def _finalization_receipt_for_work(run_dir: Path, work_key: str, root: Path) -> str | None:
    if not run_dir.is_dir():
        return None
    matches = []
    for path in sorted(run_dir.rglob("*finalization_receipt.json")):
        if _receipt_matches(path, work_key=work_key, unit_id=None):
            matches.append(path)
    if not matches:
        canonical = run_dir / f"{work_key}_finalization_receipt.json"
        if canonical.is_file() and _receipt_matches(canonical, work_key=work_key, unit_id=None):
            matches.append(canonical)
    if not matches:
        return None
    try:
        return str(matches[0].relative_to(root))
    except ValueError:
        return str(matches[0])


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    editorial = _load_json(root / load_edition_config(root).paths.editorial_works)
    works_manifest = _load_json(root / load_edition_config(root).paths.works_manifest)
    site = _load_json(root / load_edition_config(root).paths.site_works)
    review = _load_json(root / "validation" / "review_status.json")
    review_by_key = {w.get("key"): w for w in review.get("works") or []}
    site_by_key = {w.get("key"): w for w in site.get("works") or []}
    works_by_key = {w.get("key"): w for w in works_manifest.get("works") or []}
    rows = []
    for work in editorial.get("works") or []:
        key = work.get("key")
        run_dir = _run_dir(str(key), root)
        receipt = _finalization_receipt_for_work(run_dir, str(key), root)
        try:
            run_rel = str(run_dir.relative_to(root))
        except ValueError:
            run_rel = str(run_dir)
        rows.append({
            "key": key,
            "catalogue": work.get("catalogue"),
            "editorial_status": work.get("editorial_status"),
            "in_works_json": key in works_by_key,
            "in_site_works": key in site_by_key,
            "review_tier": (review_by_key.get(key) or {}).get("review_tier"),
            "file": work.get("file"),
            "mei_exists": (root / str(work.get("file") or "")).is_file(),
            "run_dir": run_rel,
            "finalization_receipt": receipt,
        })
    payload = {
        "ok": True,
        "total_works": len(rows),
        "review_tiers": review.get("tiers"),
        "total_bars": review.get("total_bars"),
        "total_pages": review.get("total_pages"),
        "works": rows,
    }
    if args.work:
        match = next((row for row in rows if row["key"] == args.work), None)
        if match is None:
            raise KeyError(f"Unknown work {args.work!r}")
        payload = {"ok": True, "work": match, "review": review_by_key.get(args.work), "site": site_by_key.get(args.work)}
    return payload


def _printed_range_for_mei(mei_path: Path, root: Path) -> dict[str, str] | None:
    editorial = _load_json(root / load_edition_config(root).paths.editorial_works)
    site = _load_json(root / load_edition_config(root).paths.site_works)
    resolved = mei_path.resolve()
    for work in editorial.get("works") or []:
        rel = work.get("file")
        if rel and (root / rel).resolve() == resolved:
            printed = work.get("printed_page_range") or {}
            if printed.get("from") is not None:
                return {"from": str(printed["from"]), "to": str(printed.get("to") or printed["from"])}
    for work in site.get("works") or []:
        # site catalog has no file path; match by stem
        key = str(work.get("key") or "")
        if key and resolved.stem in {f"{key}_corr", key}:
            pages = work.get("pages") or {}
            if pages.get("from") is not None:
                return {"from": str(pages["from"]), "to": str(pages.get("to") or pages["from"])}
    return None


def _walk_measures(mei_path: Path, *, printed_range: dict[str, str] | None = None, edition_config: EditionConfig | None = None) -> list[dict[str, Any]]:
    cfg = edition_config or load_edition_config(edition_root_for(mei_path))
    root, _raw = _parse_mei(mei_path)
    music = _music_element(root)
    if music is None:
        raise ValueError(f"No <music> body in {mei_path}")
    facsimile = music.find(f"{MEI}facsimile")
    surfaces = list(facsimile.findall(f"{MEI}surface")) if facsimile is not None else []
    pages = []
    for index, surf in enumerate(surfaces, start=1):
        stem, page_no = _surface_stem(surf, cfg)
        printed_page = cfg.printed_page(page_no) if page_no is not None else index
        if printed_range and printed_range.get("from") is not None:
            try:
                start = int(printed_range["from"])
                printed_page = start + index - 1
            except (TypeError, ValueError):
                pass
        pages.append({
            "surface_index": index,
            "surface_id": surf.get(XML_ID, ""),
            "bsb_stem": stem,
            "printed_page": printed_page,
            "surface": surf,
        })
    page_by_id = {page["surface_id"]: page for page in pages}
    score = music.find(f".//{MEI}score")
    section = music.find(f".//{MEI}section")
    context: dict[str, dict[str, str]] = {}
    globals_state = {"key_sig": "", "meter": ""}
    clef_by_id = _index_clefs(music)
    if score is not None:
        for child in score:
            if isinstance(child.tag, str) and _local(child.tag) == "scoreDef":
                _apply_score_def(context, child, globals_state)
    current_page = pages[0] if pages else None
    rows = []
    walk_root = section if section is not None else music
    for child in list(walk_root):
        if not isinstance(child.tag, str):
            continue
        tag = _local(child.tag)
        if tag == "scoreDef":
            _apply_score_def(context, child, globals_state)
        elif tag == "pb":
            sid = (child.get("facs") or "").removeprefix("#")
            current_page = page_by_id.get(sid) or current_page
        elif tag == "measure":
            entering = _copy_context(context)
            rows.append({
                "element": child,
                "measure_n": child.get("n") or "",
                "measure_id": child.get(XML_ID) or "",
                "surface_index": current_page["surface_index"] if current_page else None,
                "printed_page": current_page["printed_page"] if current_page else None,
                "bsb_stem": current_page["bsb_stem"] if current_page else None,
                "facs": child.get("facs"),
                "right": child.get("right"),
                "metcon": child.get("metcon"),
                "entering_context": entering,
                "page": current_page,
            })
            _apply_measure_context_events(context, child, clef_by_id=clef_by_id)
    return rows


def _accid_fields(el: ET.Element) -> dict[str, Any]:
    out: dict[str, Any] = {}
    mapping = {
        "accid": "accid",
        "accid.ges": "accid_ges",
        "accid.func": "accid_func",
        "func": "accid_func",
        "enclose": "accid_enclose",
    }
    for attr, key in mapping.items():
        if el.get(attr) is not None and key not in out:
            out[key] = el.get(attr)
    if _local(el.tag) == "note":
        child = next((c for c in el if isinstance(c.tag, str) and _local(c.tag) == "accid"), None)
        if child is not None:
            for attr, key in mapping.items():
                if child.get(attr) is not None and key not in out:
                    out[key] = child.get(attr)
    return out


def _event_summary(el: ET.Element) -> dict[str, Any]:
    tag = _local(el.tag)
    item = {"type": tag, "xml_id": el.get(XML_ID)}
    for attr in ("pname", "oct", "dur", "dots", "staff", "n"):
        if el.get(attr) is not None:
            item[attr] = el.get(attr)
    item.update(_accid_fields(el))
    if tag == "chord" or tag in _TIME_CONTAINER_TAGS:
        children = [_event_summary(ch) for ch in el if isinstance(ch.tag, str)]
        if tag == "chord":
            item["notes"] = [ch for ch in children if ch.get("type") == "note"]
        item["events"] = children
    return item


def _measure_payload(row: dict[str, Any], staff_filter: str | None = None) -> dict[str, Any]:
    measure = row["element"]
    staves = []
    for staff in measure.findall(f"{MEI}staff"):
        sn = staff.get("n") or ""
        if staff_filter and sn != str(staff_filter):
            continue
        layers = []
        for layer in staff.findall(f"{MEI}layer"):
            events = []
            for node in layer:
                if not isinstance(node.tag, str):
                    continue
                tag = _local(node.tag)
                if tag in {"note", "chord", "rest", "space", "clef", "beam", "tuplet", "mRest", "bTrem", "fTrem", "ligature", "mSpace"}:
                    events.append(_event_summary(node))
            layers.append({"layer_n": layer.get("n"), "events": events})
        staves.append({"staff_n": sn, "layers": layers})
    def collect(tag: str) -> list[dict[str, Any]]:
        out = []
        for node in measure.findall(f"{MEI}{tag}"):
            rec = {"xml_id": node.get(XML_ID)}
            for attr in ("startid", "endid", "staff", "plist", "curvedir"):
                if node.get(attr) is not None:
                    rec[attr] = node.get(attr)
            if tag in {"annot", "dir"}:
                rec["text"] = " ".join("".join(node.itertext()).split())
            out.append(rec)
        return out
    return {
        "measure_n": row["measure_n"],
        "measure_id": row["measure_id"],
        "surface_index": row["surface_index"],
        "printed_page": row["printed_page"],
        "bsb_stem": row["bsb_stem"],
        "facs": row["facs"],
        "right": row["right"],
        "metcon": row["metcon"],
        "entering_context": [
            {"staff": staff, **state} for staff, state in sorted(
                row["entering_context"].items(),
                key=lambda kv: (0, int(kv[0])) if str(kv[0]).isdigit() else (1, str(kv[0])),
            )
        ],
        "staves": staves,
        "ties": collect("tie"),
        "slurs": collect("slur"),
        "annots": collect("annot"),
        "dirs": collect("dir"),
    }


def cmd_inspect_measure(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    mei = _resolve_mei(args.mei_or_work, root)
    rows = _walk_measures(mei, printed_range=_printed_range_for_mei(mei, root), edition_config=load_edition_config(root))
    match = None
    for row in rows:
        if args.measure_id and row["measure_id"] == args.measure_id:
            match = row
            break
        if not args.measure_id and str(row["measure_n"]) == str(args.measure):
            match = row
            break
    if match is None:
        raise KeyError(f"Measure {args.measure_id or args.measure} not found in {mei}")
    return {"ok": True, "mei": str(mei), **_measure_payload(match, args.staff)}


def _flatten_layer_events(layer: ET.Element) -> list[ET.Element]:
    events: list[ET.Element] = []

    def _walk(container: ET.Element) -> None:
        for child in container:
            if not isinstance(child.tag, str):
                continue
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


def _effective_staff(note: ET.Element, chord: ET.Element | None, staff_n: str) -> str:
    if note.get("staff"):
        return str(note.get("staff"))
    if chord is not None and chord.get("staff"):
        return str(chord.get("staff"))
    return str(staff_n or "")


def _edge_notes(measure: ET.Element, *, last: bool) -> list[dict[str, Any]]:
    notes = []
    for staff in measure.findall(f"{MEI}staff"):
        staff_n = staff.get("n") or ""
        for layer in staff.findall(f"{MEI}layer"):
            events = _flatten_layer_events(layer)
            if not events:
                continue
            el = events[-1] if last else events[0]
            tag = _local(el.tag)
            if tag == "chord":
                for note in el.findall(f"{MEI}note"):
                    rec = _event_summary(note)
                    rec["staff_n"] = _effective_staff(note, el, staff_n)
                    rec["layer_n"] = layer.get("n")
                    notes.append(rec)
            elif tag == "note":
                rec = _event_summary(el)
                rec["staff_n"] = _effective_staff(el, None, staff_n)
                rec["layer_n"] = layer.get("n")
                notes.append(rec)
    return notes


def _note_pitches(rec: dict[str, Any]) -> set[tuple[str, str]]:
    return {(rec.get("pname") or "", rec.get("oct") or "")}


def cmd_inspect_boundary(args: argparse.Namespace) -> dict[str, Any]:
    mei_a = Path(args.mei_a)
    mei_b = Path(args.mei_b)
    rows_a = _walk_measures(mei_a)
    rows_b = _walk_measures(mei_b)
    if not rows_a or not rows_b:
        raise ValueError("Both MEI files must contain measures")
    last = rows_a[-1]
    first = rows_b[0]
    mismatches = []
    root_a, _ = _parse_mei(mei_a)
    trailing = _copy_context(last["entering_context"])
    from edition_pipeline.review_status import _apply_measure_context_events as apply_ev, _index_clefs as index_clefs
    music_a = _music_element(root_a)
    apply_ev(trailing, last["element"], clef_by_id=index_clefs(music_a) if music_a is not None else {})
    opening = first["entering_context"]
    for staff in sorted(set(trailing) | set(opening)):
        a_state = trailing.get(staff) or {}
        b_state = opening.get(staff) or {}
        for field in ("clef", "key_sig", "meter"):
            if (a_state.get(field) or "") != (b_state.get(field) or ""):
                mismatches.append({"staff": staff, "field": field, "a": a_state.get(field), "b": b_state.get(field)})
    end_notes = _edge_notes(last["element"], last=True)
    start_notes = _edge_notes(first["element"], last=False)
    candidates = []
    from_page = None
    to_page = None
    if last.get("bsb_stem"):
        from_page = int(str(last["bsb_stem"]).rsplit("_", 1)[-1])
    if first.get("bsb_stem"):
        to_page = int(str(first["bsb_stem"]).rsplit("_", 1)[-1])
    for left in end_notes:
        for right in start_notes:
            if str(left.get("staff_n")) != str(right.get("staff_n")):
                continue
            if _note_pitches(left) & _note_pitches(right):
                candidates.append({
                    "from_page": from_page,
                    "to_page": to_page,
                    "startid": left.get("xml_id"),
                    "endid": right.get("xml_id"),
                    "staff": str(left.get("staff_n")),
                    "from_measure_local": last["measure_n"],
                    "to_measure_local": first["measure_n"],
                })
    return {
        "ok": True,
        "mei_a": str(mei_a),
        "mei_b": str(mei_b),
        "trailing_state": trailing,
        "last_measure": _measure_payload(last),
        "edge_notes_a": end_notes,
        "opening_state": opening,
        "first_measure": _measure_payload(first),
        "edge_notes_b": start_notes,
        "continuity_mismatches": mismatches,
        "candidate_cross_page_ties": candidates,
    }


def cmd_inspect_changes(args: argparse.Namespace) -> dict[str, Any]:
    a = Path(args.mei_a).read_bytes()
    b = Path(args.mei_b).read_bytes()
    diffs = diff_mei_elements(a, b)
    changed = sum(len(v) for v in diffs.values())
    concise = []
    for group, items in diffs.items():
        for item in items[:20]:
            concise.append({"group": group, "kind": item.get("kind"), "xml_id": item.get("xml_id"), "tag": item.get("tag")})
    return {
        "ok": True,
        "sha256_before": sha256_bytes(a),
        "sha256_after": sha256_bytes(b),
        "canonical_equal": changed == 0,
        "changed_element_count": changed,
        "diffs": concise,
    }


def _ledger_in_dir(folder: Path) -> Path | None:
    for loc in (folder / LEDGER_FILENAME, folder / "stage3" / LEDGER_FILENAME):
        if loc.is_file():
            return loc
    return None


def _resolve_ledger(value: str, root: Path) -> Path:
    path = Path(value)
    if path.is_file():
        return path
    if path.is_dir():
        found = _ledger_in_dir(path)
        if found is not None:
            return found
    candidate = root / value
    if candidate.is_file():
        return candidate
    if candidate.is_dir():
        found = _ledger_in_dir(candidate)
        if found is not None:
            return found
    try:
        run = _run_dir(value, root)
    except Exception:
        run = None
    if run is not None:
        found = _ledger_in_dir(run)
        if found is not None:
            return found
        if value and not Path(value).exists() and run != path:
            raise FileNotFoundError(f"Could not resolve ledger {value!r} under canonical run directory {run}")
    editorial = _load_json(root / load_edition_config(root).paths.editorial_works)
    for work in editorial.get("works") or []:
        if work.get("key") == value:
            run = _run_dir(value, root)
            found = _ledger_in_dir(run)
            if found is not None:
                return found
            raise FileNotFoundError(f"Could not resolve ledger {value!r} under canonical run directory {run}")
    raise FileNotFoundError(f"Could not resolve ledger {value!r}")


def cmd_inspect_history(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    ledger = _resolve_ledger(args.ledger_or_work, root)
    entries = verify_ledger_chain(ledger)
    work_filter = None
    unit_filter = args.unit
    raw = args.ledger_or_work
    editorial = _load_json(root / load_edition_config(root).paths.editorial_works)
    if any(work.get("key") == raw for work in editorial.get("works") or []):
        work_filter = raw
    if work_filter:
        entries = [e for e in entries if e.get("work_key") == work_filter]
    if unit_filter:
        entries = [e for e in entries if e.get("unit_id") == unit_filter]
    receipts = []
    search_roots = [ledger.parent]
    if ledger.parent.name == "stage3":
        search_roots.append(ledger.parent.parent)
    seen_receipts: set[Path] = set()
    shared_run = ledger.parent.name in {"part1_14_canones_aliquot", "stage3"} or (
        ledger.parent.parent.name == "part1_14_canones_aliquot"
    )
    for folder in search_roots:
        for path in sorted(folder.rglob("*_receipt.json")):
            if path in seen_receipts:
                continue
            seen_receipts.add(path)
            name = path.name
            blob = f"{name} {path}"
            if work_filter or unit_filter:
                if not _receipt_matches(path, work_key=work_filter, unit_id=unit_filter):
                    continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                receipts.append({"path": str(path), "stage": data.get("stage"), "status": data.get("status")})
            except (OSError, ValueError):
                receipts.append({"path": str(path), "error": "unreadable"})
    return {
        "ok": True,
        "ledger": str(ledger),
        "entry_count": len(entries),
        "head": entries[-1]["entry_sha256"] if entries else None,
        "entries": [
            {k: e.get(k) for k in ("seq", "entry_id", "work_key", "unit_id", "target_scope", "stage", "output_sha256")}
            for e in entries
        ],
        "receipts": receipts,
    }


def cmd_crop(args: argparse.Namespace) -> dict[str, Any]:
    from ai_editorial_loop.locale_guard import ensure_c_locale
    from PIL import Image

    ensure_c_locale()
    root = _resolve_root(args.root)
    mei = _resolve_mei(args.mei_or_work, root)
    rows = _walk_measures(mei, printed_range=_printed_range_for_mei(mei, root), edition_config=load_edition_config(root))
    match = None
    for row in rows:
        if args.measure_id and row["measure_id"] == args.measure_id:
            match = row
            break
        if not args.measure_id and str(row["measure_n"]) == str(args.measure):
            match = row
            break
    if match is None:
        raise KeyError("Measure not found")
    surface_index = int(match["surface_index"] or 1)
    mei_root, _ = _parse_mei(mei)
    scan = Path(args.scan).resolve() if args.scan else None
    if scan is None:
        from ai_editorial_loop.notehead_geometry import resolve_scan_for_mei
        scan = resolve_scan_for_mei(mei_root, surface_index=surface_index, corpus_root=root)
    if scan is None or not Path(scan).is_file():
        raise FileNotFoundError("Could not resolve facsimile scan")
    facs = (match["facs"] or "").removeprefix("#").split()
    zone = None
    page = match.get("page") or {}
    surface = page.get("surface")
    if surface is not None and facs:
        for z in surface.findall(f"{MEI}zone"):
            if z.get(XML_ID) == facs[0]:
                zone = z
                break
    if zone is None:
        raise ValueError(f"No facsimile zone for measure {match['measure_id']}")
    stage0 = load_edition_config(root).stage0
    pad_x, pad_y = stage0.staff_ruler_pad_x, stage0.staff_ruler_pad_y
    with Image.open(scan) as im:
        im = im.convert("RGB")
        ulx = max(0, int(float(zone.get("ulx") or 0)) - pad_x)
        uly = max(0, int(float(zone.get("uly") or 0)) - pad_y)
        lrx = min(im.width, int(float(zone.get("lrx") or im.width)) + pad_x)
        lry = min(im.height, int(float(zone.get("lry") or im.height)) + pad_y)
        box = [ulx, uly, lrx, lry]
        if args.with_ruler:
            from ai_editorial_loop.notehead_geometry import load_page_for_mei, plan_measure_ruler_clefs, render_staff_ruler_overlay
            geom = load_page_for_mei(mei, scan_path=Path(scan), surface_index=surface_index, corpus_root=root)
            if geom is None:
                raise RuntimeError("Could not load page geometry for ruler overlay")
            clefs, mixed_staves, _ = plan_measure_ruler_clefs(mei_root, match["measure_id"])
            crop = render_staff_ruler_overlay(
                im, geom, match["measure_id"], clefs_by_staff=clefs, pitchless_staves=mixed_staves,
                scale=float(args.scale), pad_x=pad_x, pad_y=pad_y,
            )
        else:
            crop = im.crop((ulx, uly, lrx, lry))
            scale = float(args.scale)
            if scale != 1.0:
                crop = crop.resize((int(round(crop.width * scale)), int(round(crop.height * scale))), Image.Resampling.BICUBIC)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    crop.save(out)
    return {
        "ok": True,
        "out": str(out),
        "measure_id": match["measure_id"],
        "measure_n": match["measure_n"],
        "surface_index": surface_index,
        "scan": str(scan),
        "box": box,
        "with_ruler": bool(args.with_ruler),
    }


def _discover_ledger(mei: Path, explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit
    for folder in (mei.parent, mei.parent.parent):
        cand = folder / LEDGER_FILENAME
        if cand.is_file():
            return cand
    return None


def cmd_patch(args: argparse.Namespace) -> dict[str, Any]:
    from ai_editorial_loop.locale_guard import ensure_c_locale
    from ai_editorial_loop import patch_ops

    ensure_c_locale()
    mei = Path(args.mei)
    ops_payload = load_json_strict(args.ops)
    if isinstance(ops_payload, dict):
        if "ops" not in ops_payload or not isinstance(ops_payload["ops"], list):
            raise RuntimeError("ops payload object must contain an 'ops' list")
        ops = ops_payload["ops"]
    elif isinstance(ops_payload, list):
        ops = ops_payload
    else:
        raise RuntimeError("ops payload must be a list or an object with an 'ops' list")
    from ai_editorial_loop.op_registry import OpValidationError, validate_ops
    try:
        validate_ops(ops, scope=args.target_scope)
    except OpValidationError as exc:
        raise RuntimeError(str(exc)) from exc
    if args.patch_cmd == "validate":
        import tempfile
        before = mei.read_bytes()
        mei_root = ET.parse(mei).getroot()
        by_id, parents, _used = patch_ops._build_indexes(mei_root)
        touched = []
        for op in ops:
            mid = patch_ops._op_target_measure_id(op, by_id, parents)
            if mid and mid not in touched:
                touched.append(mid)
        with tempfile.TemporaryDirectory(prefix="patch-validate-") as tmp:
            staged = Path(tmp) / mei.name
            staged.write_bytes(before)
            result = patch_ops.apply_patch_file(staged, ops, mei_out=staged, regen_accid_ges=False)
        if mei.read_bytes() != before:
            raise RuntimeError("patch validate mutated the input MEI")
        return {
            "ok": True,
            "ops_count": len(ops),
            "ops_applied": result.get("ops_applied"),
            "measure_ids_touched": touched,
            "log": result.get("log"),
        }
    ledger = None if args.no_ledger else _discover_ledger(mei, Path(args.ledger) if args.ledger else None)
    if not args.no_ledger and ledger is None:
        raise RuntimeError(
            "No editorial ledger found beside the MEI. Pass --ledger PATH or --no-ledger to apply without recording."
        )
    out = Path(args.out) if args.out else mei
    work_key = args.work_key or _infer_work_key(mei, ledger)
    if args.target_scope == "work":
        unit_id = args.unit_id or work_key
    else:
        unit_id = args.unit_id or _strip_stage_suffix(mei.stem)
    if args.no_ledger:
        result = patch_ops.apply_patch_file(mei, ops, mei_out=out)
        return {"ok": True, "ops_applied": result.get("ops_applied"), "output": str(out), "ledger": None}
    from edition_pipeline.replay import apply_and_record_ledger_ops
    result = apply_and_record_ledger_ops(
        mei, ops,
        ledger_path=ledger,
        work_key=work_key,
        unit_id=unit_id,
        target_scope=args.target_scope,
        stage=args.stage,
        classification=args.classification,
        author=args.author,
        mei_out=out,
    )
    return {"ok": True, "result": result, "ledger": str(ledger), "work_key": work_key, "unit_id": unit_id}


def _strip_stage_suffix(stem: str) -> str:
    for suffix in ("_stage3", "_stage2", "_stage0"):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem


def _infer_work_key(mei: Path, ledger: Path | None) -> str:
    mei = mei.resolve()
    # Manifest match by assembled filename.
    root = edition_root_for(mei)
    paths = load_edition_config(root).paths
    for manifest_name in (paths.editorial_works, paths.works_manifest):
        data = _load_json(root / manifest_name)
        for work in data.get("works") or []:
            rel = work.get("file")
            if rel and (root / rel).resolve() == mei:
                return str(work["key"])
            if work.get("key") and mei.stem in {str(work["key"]), f"{work['key']}_corr"}:
                return str(work["key"])
    parents = [mei.parent, mei.parent.parent]
    if ledger is not None:
        parents.extend([ledger.parent, ledger.parent.parent])
    names = {p.name for p in parents}
    if "pilot_a" in names:
        return "part1_01_wir_glaeuben_all"
    if "part1_14_canones_aliquot" in names:
        raise RuntimeError(
            "Ambiguous work_key for shared run directory part1_14_canones_aliquot; pass --work-key"
        )
    for parent in parents:
        editorial = _load_json(root / paths.editorial_works)
        keys = {str(w.get("key")) for w in editorial.get("works") or []}
        if parent.name in keys:
            return parent.name
    if ledger is not None and ledger.is_file():
        try:
            from edition_pipeline.ledger import verify_ledger_chain
            keys = {e.get("work_key") for e in verify_ledger_chain(ledger) if e.get("work_key")}
            if len(keys) == 1:
                return next(iter(keys))
        except Exception:
            pass
    raise RuntimeError(
        f"Could not infer work_key for {mei}; pass --work-key"
    )


def cmd_docs(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    action = args.docs_cmd
    if action == "summary":
        return {"ok": True, "text": render_readme_summary(root)}
    if action == "tables":
        return {"ok": True, "text": render_readme_tables(root)}
    if action == "changelog-stub":
        if not args.work:
            raise ValueError("docs changelog-stub requires --work")
        return {"ok": True, "text": render_changelog_stub(args.work, root=root)}
    if action == "handoff-block":
        return {"ok": True, "text": render_handoff_status(root)}
    if action == "sync":
        return {"ok": True, **sync_docs(root, dry_run=args.dry_run)}
    if action == "check":
        return check_docs(root)
    raise ValueError(f"Unknown docs command {action}")


def _classify(path: str, edition_config: EditionConfig | None = None) -> str:
    paths = (edition_config or load_edition_config(ROOT)).paths
    posix = path.replace("\\", "/")
    name = Path(posix).name
    suffix = Path(posix).suffix
    if (
        posix.startswith("site/")
        or posix.startswith("schemas/")
        or posix.startswith(".github/")
        or posix in {"validation/rules.py", paths.profile}
        or name in CODE_NAMES
        or suffix in CODE_MARKERS
    ):
        return "code"
    if posix.startswith(f"{paths.final_dir.rstrip('/')}/") and suffix == ".mei":
        return "mei"
    if name.endswith("_consistency_report.csv") or posix == "validation/editorial-reports.json":
        return "reports"
    if posix in MANIFEST_NAMES | {paths.works_manifest, paths.editorial_works, paths.site_works,
                                     paths.kritische_bemerkungen, paths.zone_overrides, paths.alignment_overrides} or posix.startswith("validation/provenance/"):
        return "manifests"
    if suffix == ".md":
        return "docs"
    return "unknown"


def _run_git(root: Path, args: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *args], cwd=str(root), capture_output=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err or proc.returncode}")
    return proc


def _parse_porcelain_z(raw: bytes) -> list[str]:
    files: list[str] = []
    entries = raw.split(b"\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if not entry:
            continue
        text = entry.decode("utf-8", errors="replace")
        status = text[:2]
        path = text[3:]
        files.append(path)
        if status[0] in {"R", "C"} or status[1] in {"R", "C"}:
            if i < len(entries) and entries[i]:
                files.append(entries[i].decode("utf-8", errors="replace"))
                i += 1
    return files


def _parse_name_status_z(raw: bytes) -> list[str]:
    files: list[str] = []
    entries = [item for item in raw.split(b"\0") if item]
    i = 0
    while i < len(entries):
        status = entries[i].decode("utf-8", errors="replace")
        i += 1
        if i >= len(entries):
            break
        first = entries[i].decode("utf-8", errors="replace")
        i += 1
        files.append(first)
        if status[:1] in {"R", "C"} and i < len(entries):
            files.append(entries[i].decode("utf-8", errors="replace"))
            i += 1
    return files


def _git_paths(root: Path, base: str | None, staged: bool) -> list[str]:
    files: list[str] = []
    proc = _run_git(root, ["status", "--porcelain=v1", "-z", "-uall"])
    files.extend(_parse_porcelain_z(proc.stdout))
    if staged:
        proc = _run_git(root, ["diff", "--cached", "--name-status", "-z", "--no-renames"])
        files.extend(_parse_name_status_z(proc.stdout))
    if base:
        _run_git(root, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"])
        proc = _run_git(root, ["diff", "--name-status", "-z", base, "--"])
        files.extend(_parse_name_status_z(proc.stdout))
    seen = set()
    out = []
    for item in files:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def cmd_telemetry(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    if bool(args.work) == bool(args.dir):
        raise ValueError("telemetry requires exactly one of --work or --dir")
    if args.dir:
        directory = Path(args.dir)
        if not directory.is_absolute():
            directory = (root / directory).resolve()
    else:
        directory = _run_dir(str(args.work), root)
    rolled = aggregate_directory_telemetry(directory)
    summary = compact_telemetry_summary(rolled)
    return {
        "ok": True,
        "dir": str(directory),
        "fresh_tokens": summary["fresh_tokens"],
        "resumed_tokens": summary["resumed_tokens"],
        "effective_tokens": summary["effective_tokens"],
        "fresh_total_tokens": summary["fresh_total_tokens"],
        "resumed_total_tokens": summary["resumed_total_tokens"],
        "effective_total_tokens": summary["effective_total_tokens"],
        "total_calls": summary["total_calls"],
        "image_count": summary["image_count"],
        "child_wall_seconds_sum": summary["child_wall_seconds_sum"],
        "local_wall_seconds_sum": summary["local_wall_seconds_sum"],
        "models": summary["models"],
        "model_revisions": summary["model_revisions"],
        "telemetry": summary,
    }


def cmd_telemetry_enrich(args: argparse.Namespace) -> dict[str, Any]:
    path = Path(args.file)
    if not path.is_file():
        raise FileNotFoundError(f"Telemetry file not found: {path}")
    return enrich_telemetry_model_revisions(path)


def cmd_benchmark_status(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    protocol_path = Path(args.protocol) if args.protocol else (root / "validation" / "benchmark_protocol.json")
    if not protocol_path.is_absolute():
        protocol_path = (root / protocol_path).resolve()
    protocol = load_benchmark_protocol(protocol_path)
    validate_benchmark_protocol(protocol)
    payload = protocol_readiness_counts(protocol)
    payload["protocol"] = str(protocol_path)
    return payload


def cmd_verify_plan(args: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(args.root)
    files = _git_paths(root, args.base, args.staged)
    categories: dict[str, list[str]] = {k: [] for k in ("code", "mei", "reports", "manifests", "docs", "unknown")}
    cfg = load_edition_config(root)
    for path in files:
        kind = _classify(path, cfg)
        categories[kind].append(path)
    full = bool(categories["code"] or categories["unknown"])
    commands = [
        "python3 -S -c \"import sys; sys.path.insert(0, 'scripts'); import edition_pipeline, edition_cli; print('STDLIB_OK')\"",
        ".venv/bin/python scripts/build_review_status.py --verify-offline",
        ".venv/bin/python scripts/export_provenance.py --verify-offline",
        ".venv/bin/python scripts/validate_corpus.py --mode review",
    ]
    if full:
        commands.extend([
            "LC_NUMERIC=C MPLCONFIGDIR=.venv/.mplconfig .venv/bin/python -m pytest -q tests",
            "node --check scripts/ai_editorial_loop/review_workbench.js && node --check scripts/ai_editorial_loop/verification_packet.js && node --test tests/js/*.test.mjs",
        ])
    else:
        commands.append(
            "LC_NUMERIC=C MPLCONFIGDIR=.venv/.mplconfig .venv/bin/python -m pytest -q "
            "tests/test_attribute_whitespace.py tests/test_build_site.py tests/test_track_a3_release_gates.py"
        )
    return {
        "ok": True,
        "categories": categories,
        "files": files,
        "full_suite_required": full,
        "commands": commands,
        "git_commit_template": "git commit -m \"Describe the edition change.\"",
        "git_push_command": "git push",
    }


def build_parser() -> argparse.ArgumentParser:
    ap = _JSONArgumentParser(description=__doc__)
    ap.add_argument("--pretty", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("status")
    st.add_argument("--work")
    st.add_argument("--root")

    insp = sub.add_parser("inspect")
    insp_sub = insp.add_subparsers(dest="inspect_cmd", required=True)
    m = insp_sub.add_parser("measure")
    m.add_argument("mei_or_work")
    m.add_argument("--measure")
    m.add_argument("--measure-id")
    m.add_argument("--staff")
    m.add_argument("--root")
    b = insp_sub.add_parser("boundary")
    b.add_argument("mei_a")
    b.add_argument("mei_b")
    c = insp_sub.add_parser("changes")
    c.add_argument("mei_a")
    c.add_argument("mei_b")
    h = insp_sub.add_parser("history")
    h.add_argument("ledger_or_work")
    h.add_argument("--unit")
    h.add_argument("--root")

    crop = sub.add_parser("crop")
    crop.add_argument("mei_or_work")
    crop.add_argument("--measure")
    crop.add_argument("--measure-id")
    crop.add_argument("--out", required=True)
    crop.add_argument("--scan")
    crop.add_argument("--with-ruler", action="store_true")
    crop.add_argument("--scale", default=2.0)
    crop.add_argument("--root")

    patch = sub.add_parser("patch")
    patch.add_argument("patch_cmd", choices=("validate", "apply"))
    patch.add_argument("mei")
    patch.add_argument("--ops", required=True)
    patch.add_argument("--out")
    patch.add_argument("--ledger")
    patch.add_argument("--no-ledger", action="store_true")
    patch.add_argument("--work-key")
    patch.add_argument("--unit-id")
    patch.add_argument("--target-scope", default="page", choices=("page", "work"))
    patch.add_argument("--stage", default="stage3")
    patch.add_argument("--classification", default="manual_patch")
    patch.add_argument("--author", default="edition_cli")

    fin = sub.add_parser("finalize")
    fin.add_argument("finalize_args", nargs=argparse.REMAINDER)

    docs = sub.add_parser("docs")
    docs.add_argument("docs_cmd", choices=("summary", "tables", "changelog-stub", "handoff-block", "sync", "check"))
    docs.add_argument("--work")
    docs.add_argument("--dry-run", action="store_true")
    docs.add_argument("--root")

    vp = sub.add_parser("verify-plan")
    vp.add_argument("--base")
    vp.add_argument("--staged", action="store_true")
    vp.add_argument("--root")

    tel = sub.add_parser("telemetry")
    tel.add_argument("--work")
    tel.add_argument("--dir")
    tel.add_argument("--root")

    ten = sub.add_parser("telemetry-enrich")
    ten.add_argument("--file", required=True)

    bs = sub.add_parser("benchmark-status")
    bs.add_argument("--protocol", default="validation/benchmark_protocol.json")
    bs.add_argument("--root")
    return ap


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    pretty = False
    if raw and raw[0] == "--pretty":
        pretty = True
        raw = raw[1:]
    if raw and raw[0] == "finalize":
        from finalize_work import main as finalize_main
        forwarded = list(raw[1:])
        if pretty and "--pretty" not in forwarded:
            forwarded = ["--pretty", *forwarded]
        return finalize_main(forwarded)
    parser = build_parser()
    try:
        args = parser.parse_args(raw)
    except _CLIParseError as exc:
        _emit({"ok": False, "error": str(exc)}, pretty=pretty, ok=False)
        return 2
    pretty = pretty or bool(getattr(args, "pretty", False))
    try:
        if args.cmd == "status":
            payload = cmd_status(args)
        elif args.cmd == "inspect":
            if args.inspect_cmd == "measure":
                payload = cmd_inspect_measure(args)
            elif args.inspect_cmd == "boundary":
                payload = cmd_inspect_boundary(args)
            elif args.inspect_cmd == "changes":
                payload = cmd_inspect_changes(args)
            else:
                payload = cmd_inspect_history(args)
        elif args.cmd == "crop":
            payload = cmd_crop(args)
        elif args.cmd == "patch":
            payload = cmd_patch(args)
        elif args.cmd == "docs":
            payload = cmd_docs(args)
        elif args.cmd == "verify-plan":
            payload = cmd_verify_plan(args)
        elif args.cmd == "telemetry":
            payload = cmd_telemetry(args)
        elif args.cmd == "telemetry-enrich":
            payload = cmd_telemetry_enrich(args)
        elif args.cmd == "benchmark-status":
            payload = cmd_benchmark_status(args)
        else:
            raise ValueError(f"Unknown command {args.cmd}")
        return _emit(payload, pretty=pretty, ok=bool(payload.get("ok", True)))
    except _CLIParseError as exc:
        _emit({"ok": False, "error": str(exc)}, pretty=pretty, ok=False)
        return 2
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, pretty=pretty, ok=False)


if __name__ == "__main__":
    raise SystemExit(main())
