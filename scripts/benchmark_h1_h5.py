#!/usr/bin/env python3
"""Pre-registered H1–H5 benchmark materializer, deterministic A3/H5 runners, and scorer."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from edition_pipeline.benchmark import (  # noqa: E402
    CLEAN_991_WORKS,
    NON_OPUS79_PRIORITY_ITEM_IDS,
    evaluate_hypotheses,
    load_benchmark_protocol,
    render_benchmark_markdown,
    score_arm_predictions,
    score_spotcheck_responses,
    validate_benchmark_protocol,
)
from edition_pipeline.fingerprints import sha256_file  # noqa: E402
from edition_pipeline.receipts import atomic_write_json  # noqa: E402
from edition_pipeline.review_status import compute_mei_review_targets  # noqa: E402

MEI_NS = "http://www.music-encoding.org/ns/mei"
MEI = f"{{{MEI_NS}}}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
SPOILER_STRINGS = (
    "answer_key", "ground_truth", "planted", "error_type",
    "calibration_key", "staff_dsl", "pname",
)
FORBIDDEN_OUT_PARTS = (
    "01_scheidt_tabulatura_nova_final",
    "01_scheidt_tabulatura_nova_bsb00023110",
    "scripts",
    "tests",
    "schemas",
    "site",
    "docs",
    "validation/provenance",
    "validation/remediation",
    "validation/runs/pilot_a",
)
DEFAULT_IMG_DIR = ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img"
TRACKED_MANIFESTS = {
    "validation/editorial-works.json",
    "validation/works.json",
    "validation/profile.json",
    "validation/review_status.json",
    "validation/benchmark_protocol.json",
    "validation/site-works.json",
    "validation/editorial-reports.json",
}
PITCHES = ("c", "d", "e", "f", "g", "a", "b")

ET.register_namespace("", MEI_NS)


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _is_lexically_within(candidate: Path, base: Path) -> bool:
    try:
        candidate.relative_to(base)
        return True
    except ValueError:
        return False


def _symlink_ancestors(path: Path, root_abs: Path, root_resolved: Path) -> None:
    cursor = path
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
                raise SystemExit(f"Benchmark path traverses a symlink component: {cursor}")
        if cursor.parent == cursor:
            break
        cursor = cursor.parent


def refuse_out_dir(out_dir: Path, root: Path = ROOT) -> None:
    out_dir = Path(out_dir)
    root_raw = Path(root)
    root_abs = root_raw if root_raw.is_absolute() else (Path.cwd() / root_raw)
    root_resolved = root_raw.resolve()
    raw_abs = out_dir if out_dir.is_absolute() else (Path.cwd() / out_dir)
    if out_dir.is_symlink() or raw_abs.is_symlink():
        raise SystemExit(f"Benchmark --out-dir must not be a symlink: {out_dir}")
    _symlink_ancestors(raw_abs, root_abs, root_resolved)
    resolved = out_dir.resolve()
    if resolved == root_resolved:
        raise SystemExit(f"Refusing benchmark --out-dir at repo root: {resolved}")
    allowed_runs = (root_resolved / "validation" / "runs").resolve()
    inside_repo = _is_lexically_within(resolved, root_resolved)
    if inside_repo:
        rel = resolved.relative_to(root_resolved).as_posix()
        allowed = rel.startswith("validation/runs/benchmark_")
        if not allowed:
            raise SystemExit(f"Refusing benchmark --out-dir inside repo root: {resolved}")
        if not _is_lexically_within(resolved, allowed_runs):
            raise SystemExit(f"Refusing benchmark --out-dir outside validation/runs: {resolved}")
    for part in FORBIDDEN_OUT_PARTS:
        forbidden = (root_resolved / part).resolve()
        if resolved == forbidden or forbidden in resolved.parents:
            raise SystemExit(f"Refusing benchmark --out-dir inside protected path: {resolved}")
    runs = root_resolved / "validation" / "runs"
    if runs.exists():
        for child in runs.iterdir():
            name = child.name
            if name == "pilot_a" or name.startswith("part") or name.startswith("band1_"):
                forbidden = child.resolve()
                if resolved == forbidden or forbidden in resolved.parents:
                    raise SystemExit(f"Refusing benchmark --out-dir inside Band 1 runs: {resolved}")
    for manifest in TRACKED_MANIFESTS:
        tracked = (root_resolved / manifest).resolve()
        if resolved == tracked or tracked in resolved.parents:
            raise SystemExit(f"Refusing to overwrite tracked manifest {manifest}")
    tracked_validation = root_resolved / "validation"
    if tracked_validation.is_dir():
        for child in tracked_validation.glob("*.json"):
            if resolved == child.resolve():
                raise SystemExit(f"Refusing to overwrite tracked validation JSON {child.name}")
    if resolved.exists():
        if not resolved.is_dir() or resolved.is_symlink():
            raise SystemExit(f"Benchmark --out-dir must be a real directory: {resolved}")
        if any(resolved.iterdir()):
            raise SystemExit(f"Benchmark --out-dir must be empty: {resolved}")


def refuse_out_file(out_file: Path, root: Path = ROOT) -> None:
    out_file = Path(out_file)
    root_raw = Path(root)
    root_abs = root_raw if root_raw.is_absolute() else (Path.cwd() / root_raw)
    root_resolved = root_raw.resolve()
    raw_abs = out_file if out_file.is_absolute() else (Path.cwd() / out_file)
    if out_file.is_symlink() or raw_abs.is_symlink():
        raise SystemExit(f"Benchmark output file must not be a symlink: {out_file}")
    _symlink_ancestors(raw_abs, root_abs, root_resolved)
    resolved = out_file.resolve()
    if resolved == root_resolved:
        raise SystemExit(f"Refusing benchmark output at repo root: {resolved}")
    inside_repo = _is_lexically_within(resolved, root_resolved) or _is_lexically_within(raw_abs, root_abs)
    if inside_repo:
        rel = (resolved if _is_lexically_within(resolved, root_resolved) else raw_abs).relative_to(
            root_resolved if _is_lexically_within(resolved, root_resolved) else root_abs
        ).as_posix()
        protected_prefixes = (
            "01_scheidt_tabulatura_nova_final",
            "validation/provenance",
            "validation/remediation",
            "scripts",
            "tests",
            "schemas",
            "site",
            "docs",
            "validation/runs/pilot_a",
        )
        for prefix in protected_prefixes:
            if rel == prefix or rel.startswith(prefix + "/"):
                raise SystemExit(f"Refusing benchmark output inside protected path: {resolved}")
        if rel.startswith("validation/") and rel.count("/") == 1 and rel.endswith(".json"):
            raise SystemExit(f"Refusing to overwrite tracked validation JSON: {resolved}")
        runs = root_resolved / "validation" / "runs"
        if runs.exists():
            for child in runs.iterdir():
                name = child.name
                if name == "pilot_a" or name.startswith("part") or name.startswith("band1_"):
                    forbidden = child.resolve()
                    if resolved == forbidden or forbidden in resolved.parents:
                        raise SystemExit(f"Refusing benchmark output inside Band 1 runs: {resolved}")
    for part in FORBIDDEN_OUT_PARTS:
        forbidden = (root_resolved / part).resolve()
        if resolved == forbidden or forbidden in resolved.parents:
            raise SystemExit(f"Refusing benchmark output inside protected path: {resolved}")
    for manifest in TRACKED_MANIFESTS:
        tracked = (root_resolved / manifest).resolve()
        if resolved == tracked:
            raise SystemExit(f"Refusing to overwrite tracked manifest {manifest}")


def _assert_dest_inside(dest: Path, out_dir: Path) -> Path:
    dest = Path(dest)
    out_resolved = Path(out_dir).resolve()
    if dest.is_symlink():
        raise SystemExit(f"Refusing symlink destination: {dest}")
    cursor = dest
    out_abs = Path(out_dir) if Path(out_dir).is_absolute() else (Path.cwd() / out_dir)
    while True:
        if cursor.is_symlink():
            raise SystemExit(f"Refusing symlink path component: {cursor}")
        if cursor == cursor.parent:
            break
        try:
            if cursor.resolve() == out_resolved:
                break
        except OSError:
            pass
        if cursor == out_abs or cursor == Path(out_dir):
            break
        cursor = cursor.parent
    resolved_parent = dest.parent.resolve() if dest.parent.exists() else dest.parent
    dest_resolved = dest.resolve() if dest.exists() else (resolved_parent / dest.name)
    try:
        dest_resolved.relative_to(out_resolved)
    except ValueError as exc:
        raise SystemExit(f"Destination {dest} is outside --out-dir {out_dir}") from exc
    return dest


def _ensure_out_dir(out_dir: Path) -> Path:
    refuse_out_dir(out_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    _assert_dest_inside(out_dir, out_dir)
    return out_dir.resolve()


def _safe_mkdir(path: Path, out_dir: Path) -> Path:
    _assert_dest_inside(path, out_dir)
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise SystemExit(f"Refusing symlink directory: {path}")
    return path


def _safe_write_json(path: Path, payload: Any, out_dir: Path) -> None:
    _assert_dest_inside(path, out_dir)
    atomic_write_json(path, payload)


def _safe_write_bytes(path: Path, data: bytes, out_dir: Path) -> None:
    _assert_dest_inside(path, out_dir)
    path.write_bytes(data)


def _editorial_files(root: Path = ROOT) -> dict[str, Path]:
    data = json.loads((root / "validation" / "editorial-works.json").read_text(encoding="utf-8"))
    return {work["key"]: root / work["file"] for work in data.get("works") or [] if work.get("key") and work.get("file")}


def _index_clef_ids(root: ET.Element) -> dict[str, ET.Element]:
    indexed: dict[str, ET.Element] = {}
    for node in root.iter():
        if isinstance(node.tag, str) and _local(node.tag) == "clef":
            xid = node.get(XML_ID)
            if xid:
                indexed[xid] = node
    return indexed


def _clef_token_from_node(node: ET.Element, clef_by_id: dict[str, ET.Element] | None = None) -> str:
    sameas = (node.get("sameas") or "").lstrip("#")
    if sameas and clef_by_id and sameas in clef_by_id:
        node = clef_by_id[sameas]
    shape = (node.get("shape") or "").upper()
    line = node.get("line") or ""
    return f"{shape}{line}" if (shape or line) else ""


def _clef_group_for_measure(
    root: ET.Element,
    measure: ET.Element,
    clefs: dict[str, str],
    clef_by_id: dict[str, ET.Element] | None = None,
) -> tuple[str, list[str], dict[str, str]]:
    during = dict(clefs)
    saw_c = any(v.startswith("C") for v in during.values())
    for staff in measure.findall(f"{MEI}staff"):
        n = staff.get("n") or ""
        for node in staff.iter():
            if _local(node.tag) == "clef":
                token = _clef_token_from_node(node, clef_by_id)
                if n and token:
                    during[n] = token
                    clefs[n] = token
                    if token.startswith("C"):
                        saw_c = True
    active = sorted({v for v in during.values() if v})
    group = "c_clef" if saw_c else "g_f_clef"
    return group, active, clefs


def _apply_staff_def_clefs(staff_def: ET.Element, clefs: dict[str, str], clef_by_id: dict[str, ET.Element]) -> None:
    n = staff_def.get("n") or ""
    nested = staff_def.find(f"{MEI}clef")
    token = ""
    if nested is not None:
        token = _clef_token_from_node(nested, clef_by_id)
    if not token:
        shape = (staff_def.get("clef.shape") or "").upper()
        line = staff_def.get("clef.line") or ""
        token = f"{shape}{line}" if (shape or line) else ""
    if n and token:
        clefs[n] = token


def _initial_clefs(root: ET.Element, clef_by_id: dict[str, ET.Element] | None = None) -> dict[str, str]:
    clefs: dict[str, str] = {}
    clef_by_id = clef_by_id or _index_clef_ids(root)
    score_def = root.find(f".//{MEI}scoreDef")
    if score_def is None:
        return clefs
    for staff_def in score_def.iter(f"{MEI}staffDef"):
        _apply_staff_def_clefs(staff_def, clefs, clef_by_id)
    return clefs


def inventory_work(mei_path: Path, work_key: str) -> list[dict[str, Any]]:
    targets = compute_mei_review_targets(mei_path)
    tree = ET.parse(mei_path)
    root = tree.getroot()
    by_id = {m.get(XML_ID): m for m in root.iter(f"{MEI}measure")}
    clef_by_id = _index_clef_ids(root)
    clefs = _initial_clefs(root, clef_by_id)
    # Walk measures in document order so mid-score clef changes propagate.
    walk: list[tuple[str, ET.Element | str]] = []
    section = root.find(f".//{MEI}section")
    if section is not None:
        for child in list(section):
            if isinstance(child.tag, str) and _local(child.tag) == "measure":
                walk.append(("measure", child.get(XML_ID) or ""))
            elif isinstance(child.tag, str) and _local(child.tag) == "scoreDef":
                walk.append(("scoreDef", child))
    meta_by_id: dict[str, dict[str, Any]] = {}
    for page in targets["pages"]:
        for system in page["systems"]:
            for mid, mn in zip(system["measure_ids"], system["measure_ns"]):
                meta_by_id[mid] = {
                    "bsb_stem": page["bsb_stem"],
                    "printed_page": page["printed_page"],
                    "system": system["system"],
                    "measure_n": mn,
                    "surface_index": page["surface_index"],
                }
    rows = []
    seen = set()
    for kind, payload in walk:
        if kind == "scoreDef":
            for staff_def in payload.iter(f"{MEI}staffDef"):
                _apply_staff_def_clefs(staff_def, clefs, clef_by_id)
            continue
        mid = str(payload)
        measure = by_id.get(mid)
        if measure is None:
            continue
        group, active, clefs = _clef_group_for_measure(root, measure, clefs, clef_by_id)
        meta = meta_by_id.get(mid) or {}
        note_count = sum(1 for _ in measure.iter(f"{MEI}note"))
        rows.append({
            "work_key": work_key,
            "measure_id": mid,
            "measure_n": str(meta.get("measure_n") or measure.get("n") or ""),
            "bsb_stem": meta.get("bsb_stem"),
            "printed_page": meta.get("printed_page"),
            "system": meta.get("system"),
            "surface_index": meta.get("surface_index"),
            "clef_group": group,
            "c_clef_any_staff": group == "c_clef",
            "active_clefs": active,
            "note_count": note_count,
            "bar_id": f"{work_key}::{mid}",
            "page_key": f"{work_key}:{meta.get('bsb_stem')}",
        })
        seen.add(mid)
    return rows


def clean991_inventory(root: Path = ROOT) -> dict[str, Any]:
    files = _editorial_files(root)
    works = []
    pages = systems = bars = 0
    inventory = []
    for key in CLEAN_991_WORKS:
        mei = files[key]
        targets = compute_mei_review_targets(mei)
        pages += targets["total_pages"]
        systems += targets["total_systems"]
        bars += targets["total_bars"]
        rows = inventory_work(mei, key)
        inventory.extend(rows)
        works.append({
            "work_key": key,
            "file": str(mei.relative_to(root)),
            "pages": targets["total_pages"],
            "systems": targets["total_systems"],
            "bars": targets["total_bars"],
        })
    return {
        "works": works,
        "counts": {"works": len(works), "pages": pages, "systems": systems, "bars": bars},
        "bars": inventory,
        "c_clef_bars": sum(1 for row in inventory if row["c_clef_any_staff"]),
    }


def _git_show(rev: str, rel: str, root: Path = ROOT) -> bytes:
    return subprocess.check_output(["git", "show", f"{rev}:{rel}"], cwd=str(root))


def _known79_from_decisions(root: Path = ROOT) -> list[dict[str, Any]]:
    data = json.loads((root / "validation" / "remediation" / "band1_position_decisions.json").read_text(encoding="utf-8"))
    skip = set(NON_OPUS79_PRIORITY_ITEM_IDS)
    return [row for row in data.get("decisions") or [] if row.get("item_id") not in skip]


def verify_protocol_live(protocol_path: Path, root: Path = ROOT) -> dict[str, Any]:
    protocol = load_benchmark_protocol(protocol_path)
    validate_benchmark_protocol(protocol)
    inv = clean991_inventory(root)
    expected = protocol["clean_991"]["expected"]
    for key in ("works", "pages", "systems", "bars"):
        if inv["counts"][key] != expected[key]:
            raise SystemExit(f"Clean 991 live {key}={inv['counts'][key]} != {expected[key]}")
    decisions = _known79_from_decisions(root)
    if len(decisions) != 79:
        raise SystemExit(f"Known 79 decision filter yielded {len(decisions)}")
    protocol_ids = [row["item_id"] for row in protocol["known_79"]["error_bars"]]
    decision_ids = [row["item_id"] for row in decisions]
    if protocol_ids != decision_ids:
        raise SystemExit("Protocol Known 79 item_id order/content does not match tracked decisions minus 3 priority IDs")
    rev = protocol["known_79"]["uncorrected_git_rev"]
    missing = []
    decisions_by_id = {row["item_id"]: row for row in decisions}
    inventories: dict[str, dict[str, dict[str, Any]]] = {}
    for row in protocol["known_79"]["error_bars"]:
        decision = decisions_by_id.get(row["item_id"])
        if decision is None:
            raise SystemExit(f"Known 79 item {row['item_id']} missing from decisions")
        if decision.get("work_key") != row["work_key"] or decision.get("measure_id") != row["measure_id"]:
            raise SystemExit(f"Known 79 item {row['item_id']} disagrees with decisions work/measure")
        if decision.get("unit_id") and decision.get("unit_id") != row["bsb_stem"]:
            raise SystemExit(f"Known 79 item {row['item_id']} bsb_stem disagrees with decisions unit_id")
        work = row["work_key"]
        if work not in inventories:
            rel = f"01_scheidt_tabulatura_nova_final/{work}_corr.mei"
            blob = _git_show(rev, rel, root)
            fd, tmp = tempfile.mkstemp(suffix=".mei")
            os.close(fd)
            Path(tmp).write_bytes(blob)
            try:
                inventories[work] = {item["measure_id"]: item for item in inventory_work(Path(tmp), work)}
            finally:
                Path(tmp).unlink(missing_ok=True)
        live = inventories[work].get(row["measure_id"])
        if live is None:
            missing.append(row["item_id"])
            continue
        for field in ("item_id", "work_key", "bsb_stem", "measure_id", "measure_n", "printed_page", "c_clef_any_staff"):
            if field == "item_id":
                continue
            live_val = live.get(field) if field != "c_clef_any_staff" else live.get("c_clef_any_staff")
            proto_val = row.get(field)
            if field in {"measure_n", "printed_page"}:
                if str(live_val) != str(proto_val):
                    raise SystemExit(f"Known 79 {row['item_id']} field {field} live={live_val!r} protocol={proto_val!r}")
            elif live_val != proto_val and field != "c_clef_any_staff":
                raise SystemExit(f"Known 79 {row['item_id']} field {field} live={live_val!r} protocol={proto_val!r}")
            elif field == "c_clef_any_staff" and bool(live_val) != bool(proto_val):
                raise SystemExit(f"Known 79 {row['item_id']} c_clef_any_staff mismatch")
        if str(live.get("measure_n")) != str(row["measure_n"]):
            raise SystemExit(f"Known 79 {row['item_id']} measure_n mismatch")
        live_clefs = list(live.get("active_clefs") or [])
        proto_clefs = list(row.get("active_clefs") or [])
        if sorted(live_clefs) != sorted(proto_clefs):
            raise SystemExit(
                f"Known 79 {row['item_id']} active_clefs live={live_clefs!r} protocol={proto_clefs!r}"
            )
    if missing:
        raise SystemExit(f"Known 79 bars missing from {rev}: {missing}")
    return {
        "ok": True,
        "clean_991": inv["counts"],
        "known_79_bars": 79,
        "known_79_works": protocol["known_79"]["expected_works"],
        "hypotheses": ["H1", "H2", "H3", "H4", "H5"],
    }


def _live_unsettled_cv_extra(protocol: dict[str, Any], root: Path = ROOT) -> list[Any]:
    baseline = list(protocol["clean_991"]["ground_truth_prerequisites"]["unsettled_cv_extra_bars"])
    decisions = json.loads((root / "validation" / "remediation" / "band1_position_decisions.json").read_text(encoding="utf-8"))
    settled = {
        (row.get("work_key"), row.get("measure_id"))
        for row in decisions.get("decisions") or []
        if row.get("decision") in {"corrected", "accepted", "settled", "keep"}
    }
    remaining = []
    for item in baseline:
        if isinstance(item, (list, tuple)) and len(item) >= 4:
            key = (item[0], item[3])
        elif isinstance(item, dict):
            key = (item.get("work_key"), item.get("measure_id"))
        else:
            remaining.append(item)
            continue
        if key not in settled:
            remaining.append(item)
    return remaining


def cmd_prepare_clean991(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = _ensure_out_dir(Path(args.out_dir))
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    inv = clean991_inventory(ROOT)
    baseline = protocol["clean_991"]["ground_truth_prerequisites"]["unsettled_cv_extra_bars"]
    live_unsettled = _live_unsettled_cv_extra(protocol, ROOT)
    ground_truth_ready = False
    spotcheck_verdict = None
    inventory_sha = hashlib.sha256(
        json.dumps(sorted((b["work_key"], b["measure_id"]) for b in inv["bars"]), separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if getattr(args, "spotcheck_verdict", None):
        spotcheck_verdict = json.loads(Path(args.spotcheck_verdict).read_text(encoding="utf-8"))
        ground_truth_ready = (
            spotcheck_verdict.get("passed") is True
            and int(spotcheck_verdict.get("total") or 0) == 120
            and int(spotcheck_verdict.get("expected_count") or 0) == 120
            and spotcheck_verdict.get("clean991_inventory_sha256") == inventory_sha
            and len(live_unsettled) == 0
        )
    payload = {
        "schema_version": 1,
        "dataset": "clean_991",
        "counts": inv["counts"],
        "c_clef_bars": inv["c_clef_bars"],
        "preregistered_unsettled_cv_extra": len(baseline),
        "unsettled_cv_extra": len(live_unsettled),
        "unsettled_cv_extra_bars": live_unsettled,
        "preregistered_unsettled_cv_extra_bars": baseline,
        "ground_truth_ready": ground_truth_ready,
        "spotcheck": protocol["clean_991"]["ground_truth_prerequisites"]["blind_spot_check"],
        "spotcheck_verdict": spotcheck_verdict,
        "works": inv["works"],
        "bars": inv["bars"],
    }
    _safe_write_json(out_dir / "clean991_manifest.json", payload, out_dir)
    return {
        "ok": True,
        "out_dir": str(out_dir),
        **inv["counts"],
        "unsettled_cv_extra": len(live_unsettled),
        "ground_truth_ready": ground_truth_ready,
    }


def _scan_spoilers(text: str, label: str) -> None:
    lowered = text.lower()
    for spoiler in SPOILER_STRINGS:
        if spoiler.lower() in lowered:
            raise SystemExit(f"Spoiler {spoiler!r} found in {label}")


def cmd_prepare_spotcheck(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = _ensure_out_dir(Path(args.out_dir))
    inv = clean991_inventory(ROOT)
    bars = list(inv["bars"])
    rng = random.Random(int(args.seed))
    count = int(args.count)
    c_bars = [b for b in bars if b["c_clef_any_staff"]]
    g_bars = [b for b in bars if not b["c_clef_any_staff"]]
    min_c = max(24, int(round(count * (len(c_bars) / max(1, len(bars))))))
    min_c = min(min_c, len(c_bars), count)

    def stratified(pool: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
        by_work: dict[str, list[dict[str, Any]]] = {}
        for bar in pool:
            by_work.setdefault(bar["work_key"], []).append(bar)
        works = sorted(by_work)
        for work in works:
            rng.shuffle(by_work[work])
            by_work[work].sort(key=lambda b: (str(b.get("bsb_stem") or ""), str(b.get("measure_id") or "")))
        chosen: list[dict[str, Any]] = []
        used: set[tuple[str, str]] = set()
        idx = {work: 0 for work in works}
        while len(chosen) < n and works:
            progressed = False
            for work in list(works):
                rows = by_work[work]
                while idx[work] < len(rows):
                    bar = rows[idx[work]]
                    idx[work] += 1
                    key = (bar["work_key"], bar["measure_id"])
                    if key in used:
                        continue
                    used.add(key)
                    chosen.append(bar)
                    progressed = True
                    break
                if len(chosen) >= n:
                    break
            if not progressed:
                break
        return chosen

    def _bar_key(bar: dict[str, Any]) -> tuple[str, str]:
        return (str(bar["work_key"]), str(bar["measure_id"]))

    shuffled = list(bars)
    rng.shuffle(shuffled)
    selected: list[dict[str, Any]] = []
    used: set[tuple[str, str]] = set()

    def _take(bar: dict[str, Any]) -> None:
        key = _bar_key(bar)
        if key in used or len(selected) >= count:
            return
        used.add(key)
        selected.append(bar)

    scans = []
    seen_scans = set()
    for bar in shuffled:
        stem = str(bar.get("bsb_stem") or "")
        if stem and stem not in seen_scans:
            seen_scans.add(stem)
            scans.append(stem)
    if count >= 27:
        for stem in scans:
            pool = [b for b in shuffled if str(b.get("bsb_stem") or "") == stem]
            if pool:
                _take(pool[0])
    works = []
    seen_works = set()
    for bar in shuffled:
        work = str(bar.get("work_key") or "")
        if work and work not in seen_works:
            seen_works.add(work)
            works.append(work)
    for work in works:
        pool = [b for b in shuffled if str(b.get("work_key") or "") == work]
        if pool:
            _take(pool[0])
    c_needed = min(24, count, len(c_bars))
    c_have = sum(1 for b in selected if b.get("c_clef_any_staff"))
    for bar in shuffled:
        if c_have >= c_needed:
            break
        if bar.get("c_clef_any_staff") and _bar_key(bar) not in used:
            _take(bar)
            c_have += 1
    for bar in shuffled:
        if len(selected) >= count:
            break
        _take(bar)
    selected = selected[:count]
    if len({(b["work_key"], b["measure_id"]) for b in selected}) != count:
        raise SystemExit("Spot-check sample is not distinct")
    if count >= 27 and len({b.get("bsb_stem") for b in selected}) < min(27, len(scans)):
        raise SystemExit("Spot-check sample does not cover every Clean 991 physical scan")
    if sum(1 for b in selected if b.get("c_clef_any_staff")) < min(24, count, len(c_bars)):
        raise SystemExit("Spot-check sample misses the C-clef coverage floor")
    crops_dir = _safe_mkdir(out_dir / "crops", out_dir)
    packet_bars = []
    key_bars = []
    img_dir = ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img"
    for idx, bar in enumerate(selected, start=1):
        bar_id = f"bar_{idx:03d}"
        crop_name = None
        if not args.no_crops:
            scan = img_dir / f"{bar['bsb_stem']}.jpg"
            mei = _editorial_files()[bar["work_key"]]
            if scan.is_file() and mei.is_file():
                try:
                    crop_name = _render_facs_crop(mei, scan, bar, crops_dir / f"{bar_id}.png")
                except Exception:
                    crop_name = None
        packet_bars.append({
            "bar_id": bar_id,
            "printed_page": bar["printed_page"],
            "crop": crop_name,
        })
        mei_path = _editorial_files()[bar["work_key"]]
        canonical_staff_dsl = None
        canonical_events = None
        try:
            from ai_editorial_loop.dsl import mei_measure_to_dsl
            from compare_readings import extract_measure_events
            from fractions import Fraction
            root = ET.parse(mei_path).getroot()
            measure = next((m for m in root.iter(f"{MEI}measure") if m.get(XML_ID) == bar["measure_id"]), None)
            if measure is not None:
                canonical_staff_dsl = mei_measure_to_dsl(measure)
                ties = list(root.iter(f"{MEI}tie"))
                starts: dict[str, list[str]] = {}
                ends: dict[str, list[str]] = {}
                for tie in ties:
                    sid = (tie.get("startid") or "").removeprefix("#")
                    eid = (tie.get("endid") or "").removeprefix("#")
                    if sid:
                        starts.setdefault(sid, []).append(eid)
                    if eid:
                        ends.setdefault(eid, []).append(sid)
                raw_events = extract_measure_events(
                    measure, tie_starts=starts, tie_ends=ends, meter_q=None,
                )
                canonical_events = json.loads(json.dumps(raw_events, default=str))
        except Exception:
            canonical_staff_dsl = None
        key_bars.append({
            "bar_id": bar_id,
            "work_key": bar["work_key"],
            "measure_id": bar["measure_id"],
            "measure_n": bar["measure_n"],
            "bsb_stem": bar["bsb_stem"],
            "clef_group": bar["clef_group"],
            "c_clef_any_staff": bar["c_clef_any_staff"],
            "is_correct": True,
            "canonical_staff_dsl": canonical_staff_dsl,
            "canonical_events": canonical_events,
        })
    packet = {"schema_version": 1, "sample_size": count, "bars": packet_bars}
    packet_path = out_dir / "spotcheck_packet.json"
    _safe_write_json(packet_path, packet, out_dir)
    packet_sha = sha256_file(packet_path)
    inventory_sha = hashlib.sha256(
        json.dumps(sorted((b["work_key"], b["measure_id"]) for b in inv["bars"]), separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    key = {
        "schema_version": 1,
        "sample_size": count,
        "expected_count": count,
        "clean991_inventory_sha256": inventory_sha,
        "packet_sha256": packet_sha,
        "bars": key_bars,
    }
    _safe_write_json(out_dir / "spotcheck_key.json", key, out_dir)
    html = _spotcheck_html(packet)
    _assert_dest_inside(out_dir / "spotcheck.html", out_dir)
    (out_dir / "spotcheck.html").write_text(html, encoding="utf-8")
    _scan_spoilers(packet_path.read_text(encoding="utf-8"), "spotcheck_packet.json")
    _scan_spoilers(html, "spotcheck.html")
    return {
        "ok": True,
        "count": count,
        "c_clef": sum(1 for b in key_bars if b["c_clef_any_staff"]),
        "packet": str(packet_path),
        "key": str(out_dir / "spotcheck_key.json"),
    }


def _render_facs_crop(mei: Path, scan: Path, bar: dict[str, Any], dest: Path) -> str | None:
    from PIL import Image
    root = ET.parse(mei).getroot()
    zone = None
    measure = None
    for m in root.iter(f"{MEI}measure"):
        if m.get(XML_ID) == bar["measure_id"]:
            measure = m
            break
    if measure is None:
        return None
    facs = (measure.get("facs") or "").lstrip("#")
    for z in root.iter(f"{MEI}zone"):
        if z.get(XML_ID) == facs:
            zone = z
            break
    if zone is None:
        return None
    with Image.open(scan) as im:
        crop = im.crop((
            max(0, int(zone.get("ulx") or 0) - 20),
            max(0, int(zone.get("uly") or 0) - 40),
            min(im.size[0], int(zone.get("lrx") or im.size[0]) + 20),
            min(im.size[1], int(zone.get("lry") or im.size[1]) + 40),
        ))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.parent.is_symlink() or dest.is_symlink():
            raise SystemExit(f"Refusing symlink crop destination: {dest}")
        crop.save(dest)
    return f"crops/{dest.name}"


def _spotcheck_html(packet: dict[str, Any]) -> str:
    rows = []
    for bar in packet["bars"]:
        img = f'<img src="{bar["crop"]}" alt="{bar["bar_id"]}"/>' if bar.get("crop") else "<p>crop unavailable</p>"
        rows.append(f"<section><h2>{bar['bar_id']}</h2><p>printed page {bar.get('printed_page')}</p>{img}</section>")
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Blind spot check</title></head><body>"
        "<h1>Blind facsimile spot check</h1>"
        + "\n".join(rows)
        + "</body></html>\n"
    )


def cmd_score_spotcheck(args: argparse.Namespace) -> int:
    key = json.loads(Path(args.key).read_text(encoding="utf-8"))
    responses = json.loads(Path(args.responses).read_text(encoding="utf-8"))
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    max_allowed = int(protocol["clean_991"]["ground_truth_prerequisites"]["blind_spot_check"]["max_allowed_discrepancies"])
    required = int(protocol["clean_991"]["ground_truth_prerequisites"]["blind_spot_check"]["sample_size"])
    verdict = score_spotcheck_responses(
        key, responses, max_allowed_discrepancies=max_allowed, required_sample_size=required,
    )
    text = json.dumps(verdict, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        refuse_out_file(Path(args.out))
        Path(args.out).write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if verdict["passed"] else 2


def _a2_measure_keys(root: Path = ROOT) -> set[tuple[str, str]]:
    data = json.loads((root / "validation" / "remediation" / "band1_position_decisions.json").read_text(encoding="utf-8"))
    return {(row["work_key"], row["measure_id"]) for row in data.get("decisions") or []}


def cmd_prepare_known79(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = _ensure_out_dir(Path(args.out_dir))
    mei_dir = _safe_mkdir(out_dir / "mei", out_dir)
    sibling_dir = out_dir / "sibling_mei"
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    rev = args.git_rev
    error_bars = protocol["known_79"]["error_bars"]
    works = sorted({row["work_key"] for row in error_bars})
    extracted = []
    inventories: dict[str, list[dict[str, Any]]] = {}
    for work in works:
        rel = f"01_scheidt_tabulatura_nova_final/{work}_corr.mei"
        blob = _git_show(rev, rel)
        dest = mei_dir / f"{work}_corr.mei"
        _safe_write_bytes(dest, blob, out_dir)
        extracted.append(work)
        inventories[work] = inventory_work(dest, work)
        mids = {row["measure_id"] for row in inventories[work]}
        for err in error_bars:
            if err["work_key"] == work and err["measure_id"] not in mids:
                raise SystemExit(f"Missing error measure {err['item_id']} in {rev}")
    # Include sibling works that share Known-79 BSB pages (page 00102 includes canon_10).
    stems = {row["bsb_stem"] for row in error_bars}
    sibling_works = []
    listing = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", rev, "01_scheidt_tabulatura_nova_final"],
        cwd=str(ROOT), text=True,
    )
    known_set = set(works)
    page_rows: list[dict[str, Any]] = []
    for work, rows in inventories.items():
        page_rows.extend(rows)
    for rel in listing.splitlines():
        if not rel.endswith("_corr.mei"):
            continue
        work = Path(rel).name.removesuffix("_corr.mei")
        if work in known_set:
            continue
        blob = _git_show(rev, rel)
        fd, tmp = tempfile.mkstemp(suffix=".mei")
        os.close(fd)
        Path(tmp).write_bytes(blob)
        try:
            rows = inventory_work(Path(tmp), work)
        finally:
            Path(tmp).unlink(missing_ok=True)
        if any(row.get("bsb_stem") in stems for row in rows):
            _safe_mkdir(sibling_dir, out_dir)
            dest = sibling_dir / f"{work}_corr.mei"
            _safe_write_bytes(dest, blob, out_dir)
            sibling_works.append(work)
            inventories[work] = inventory_work(dest, work)
            page_rows.extend(inventories[work])

    a2 = _a2_measure_keys()
    error_keys = {(row["work_key"], row["measure_id"]) for row in error_bars}
    by_page: dict[str, list[dict[str, Any]]] = {}
    for row in page_rows:
        by_page.setdefault(row["bsb_stem"], []).append(row)

    controls: list[dict[str, Any]] = []
    used: set[tuple[str, str]] = set()
    diagnostics = []
    rng = random.Random(int(args.seed))

    def candidates_for(stem: str) -> list[dict[str, Any]]:
        out = []
        for row in by_page.get(stem) or []:
            key = (row["work_key"], row["measure_id"])
            if key in error_keys or key in a2 or key in used:
                continue
            out.append(row)
        return out

    for err in error_bars:
        pool = candidates_for(err["bsb_stem"])
        pool.sort(key=lambda r: (abs(int(r["note_count"]) - int(next(
            (e["note_count"] for e in inventories[err["work_key"]] if e["measure_id"] == err["measure_id"]), 0
        ))), r["measure_id"]))
        taken = 0
        err_notes = next(e["note_count"] for e in inventories[err["work_key"]] if e["measure_id"] == err["measure_id"])
        pool.sort(key=lambda r: (abs(int(r["note_count"]) - int(err_notes)), r["measure_id"]))
        for cand in pool:
            if taken >= 2:
                break
            key = (cand["work_key"], cand["measure_id"])
            if key in used:
                continue
            used.add(key)
            rec = dict(cand)
            rec["role"] = "control"
            rec["matched_error_item_id"] = err["item_id"]
            rec["control_match_scope"] = "same_page"
            rec["density_delta"] = abs(int(cand["note_count"]) - int(err_notes))
            controls.append(rec)
            taken += 1
        diagnostics.append({"item_id": err["item_id"], "same_page_controls": taken, "needed": 2})

    # Density-matched 00102 backfill from 00103 for error bars still short of 2 controls.
    short = [row for row in diagnostics if int(row["same_page_controls"]) < 2]
    for diag in short:
        err = next(item for item in error_bars if item["item_id"] == diag["item_id"])
        needed = 2 - int(diag["same_page_controls"])
        err_notes = next(e["note_count"] for e in inventories[err["work_key"]] if e["measure_id"] == err["measure_id"])
        pool = candidates_for("bsb00023110_00103")
        pool.sort(key=lambda r: (abs(int(r["note_count"]) - int(err_notes)), r["measure_id"]))
        taken = 0
        for cand in pool:
            if taken >= needed:
                break
            key = (cand["work_key"], cand["measure_id"])
            if key in used:
                continue
            used.add(key)
            rec = dict(cand)
            rec["role"] = "control"
            rec["matched_error_item_id"] = err["item_id"]
            rec["control_match_scope"] = "adjacent_known79_page_backfill"
            rec["density_delta"] = abs(int(cand["note_count"]) - int(err_notes))
            controls.append(rec)
            taken += 1
            diag["backfill_controls"] = taken

    if len(controls) != 158:
        raise SystemExit(f"Expected 158 controls, got {len(controls)}")
    errors_out = []
    for err in error_bars:
        live = next(e for e in inventories[err["work_key"]] if e["measure_id"] == err["measure_id"])
        rec = dict(live)
        rec.update({k: err[k] for k in ("item_id", "c_clef_any_staff", "active_clefs")})
        rec["role"] = "error"
        rec["is_error"] = True
        errors_out.append(rec)
    for rec in controls:
        rec["is_error"] = False
    manifest = {
        "schema_version": 1,
        "dataset": "known_79",
        "git_rev": rev,
        "extracted_works": extracted,
        "sibling_page_works": sibling_works,
        "error_bars": errors_out,
        "control_bars": controls,
        "counts": {"errors": len(errors_out), "controls": len(controls), "total": len(errors_out) + len(controls)},
        "backfill_controls": sum(1 for c in controls if c.get("control_match_scope") == "adjacent_known79_page_backfill"),
        "diagnostics": diagnostics,
    }
    _safe_write_json(out_dir / "known79_manifest.json", manifest, out_dir)
    return {
        "ok": True,
        "extracted_meis": len(extracted),
        "errors": 79,
        "controls": 158,
        "total": 237,
        "backfill_controls": manifest["backfill_controls"],
        "out_dir": str(out_dir),
    }


def _existing_ids(root: ET.Element) -> set[str]:
    ids = set()
    for node in root.iter():
        if isinstance(node.tag, str) and node.get(XML_ID):
            ids.add(node.get(XML_ID))
    return ids


def _alloc_id(rng: random.Random, used: set[str]) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    for _ in range(10000):
        xid = rng.choice("abcdefghijklmnopqrstuvwxyz") + "".join(rng.choice(alphabet) for _ in range(6))
        if xid not in used:
            used.add(xid)
            return xid
    raise RuntimeError("Unable to allocate xml:id")


def _note_tied(root: ET.Element, note: ET.Element) -> bool:
    from review_calibration import _is_tied, _referenced_control_ids
    nid = note.get(XML_ID) or ""
    if not nid:
        return False
    return _is_tied(root, nid) or nid in _referenced_control_ids(root)


def _ties_have_mismatched_endpoints(root: ET.Element) -> bool:
    notes = {n.get(XML_ID): n for n in root.iter(f"{MEI}note") if n.get(XML_ID)}
    for tie in root.iter(f"{MEI}tie"):
        start = (tie.get("startid") or "").lstrip("#")
        end = (tie.get("endid") or "").lstrip("#")
        a = notes.get(start)
        b = notes.get(end)
        if a is None or b is None:
            continue
        if (a.get("pname"), a.get("oct")) != (b.get("pname"), b.get("oct")):
            return True
    return False


def _apply_extra_note(mei_path: Path, measure_id: str, rng: random.Random) -> dict[str, Any] | None:
    from review_calibration import _shift_pitch
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    tree = ET.parse(mei_path, parser=parser)
    root = tree.getroot()
    used = _existing_ids(root)
    measure = next((m for m in root.iter(f"{MEI}measure") if m.get(XML_ID) == measure_id), None)
    if measure is None:
        return None
    notes = [n for n in measure.iter(f"{MEI}note") if n.get("pname") and n.get("oct") and not _note_tied(root, n)]
    rests = [r for r in measure.iter(f"{MEI}rest")]
    if notes:
        note = rng.choice(notes)
        parent = None
        for cand in root.iter():
            if note in list(cand):
                parent = cand
                break
        if parent is None:
            return None
        extra = ET.Element(f"{MEI}note")
        extra.set(XML_ID, _alloc_id(rng, used))
        new_pname, new_oct = _shift_pitch(note.get("pname"), int(note.get("oct")), 2)
        extra.set("pname", new_pname)
        extra.set("oct", str(new_oct))
        if _local(parent.tag) == "chord":
            parent.append(extra)
        else:
            chord = ET.Element(f"{MEI}chord")
            chord.set(XML_ID, _alloc_id(rng, used))
            if note.get("dur"):
                chord.set("dur", note.get("dur"))
            if note.get("dots"):
                chord.set("dots", note.get("dots"))
            pos = list(parent).index(note)
            parent.remove(note)
            for attr in ("dur", "dots", "stem.dir"):
                if attr in note.attrib:
                    del note.attrib[attr]
            chord.append(note)
            chord.append(extra)
            parent.insert(pos, chord)
        tree.write(mei_path, encoding="utf-8", xml_declaration=True)
        try:
            ET.parse(mei_path)
        except ET.ParseError:
            return None
        return {"subtype": "extra_note", "mode": "chord"}
    if rests:
        rest = rests[0]
        parent = None
        for cand in root.iter():
            if rest in list(cand):
                parent = cand
                break
        if parent is None:
            return None
        note = ET.Element(f"{MEI}note")
        note.set(XML_ID, _alloc_id(rng, used))
        note.set("pname", "c")
        note.set("oct", "4")
        if rest.get("dur"):
            note.set("dur", rest.get("dur"))
        if rest.get("dots"):
            note.set("dots", rest.get("dots"))
        pos = list(parent).index(rest)
        parent.remove(rest)
        parent.insert(pos, note)
        tree.write(mei_path, encoding="utf-8", xml_declaration=True)
        try:
            ET.parse(mei_path)
        except ET.ParseError:
            return None
        return {"subtype": "extra_note", "mode": "rest_replace"}
    return None


def cmd_prepare_planted400(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = _ensure_out_dir(Path(args.out_dir))
    mei_dir = _safe_mkdir(out_dir / "mei", out_dir)
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    quotas = dict(protocol["planted_400"]["quotas"])
    rng = random.Random(int(args.seed))
    inv = clean991_inventory(ROOT)
    files = _editorial_files()
    for key, src in files.items():
        if key in CLEAN_991_WORKS:
            dest = mei_dir / src.name
            _assert_dest_inside(dest, out_dir)
            shutil.copy2(src, dest)

    from review_calibration import _apply_candidate, _collect_candidates, _is_tied, _xml_ok

    candidates_by_type: dict[str, list[dict[str, Any]]] = {k: [] for k in ("pitch_step", "accidental", "tie", "duration", "missing_note")}
    bar_meta = {(b["work_key"], b["measure_id"]): b for b in inv["bars"]}
    for key in CLEAN_991_WORKS:
        mei = mei_dir / files[key].name
        tree = ET.parse(mei)
        root = tree.getroot()
        for cand in _collect_candidates(mei, key):
            et = cand["error_type"]
            if et not in candidates_by_type:
                continue
            if et == "pitch_step":
                nid = cand.get("note_id") or ""
                if nid and _is_tied(root, nid):
                    continue
            meta = bar_meta.get((key, cand["measure_id"])) or {}
            cand = dict(cand)
            cand["clef_group"] = meta.get("clef_group") or cand.get("clef_group")
            candidates_by_type[et].append(cand)
        for bar in inv["bars"]:
            if bar["work_key"] != key:
                continue
            measure = next((m for m in root.iter(f"{MEI}measure") if m.get(XML_ID) == bar["measure_id"]), None)
            if measure is None:
                continue
            notes = [n for n in measure.iter(f"{MEI}note") if n.get("pname") and n.get("oct") and not _note_tied(root, n)]
            rests = list(measure.iter(f"{MEI}rest"))
            if not notes and not rests:
                continue
            candidates_by_type.setdefault("extra_note", []).append({
                "work_key": key,
                "measure_id": bar["measure_id"],
                "measure_n": bar["measure_n"],
                "error_type": "extra_note",
                "clef_group": bar["clef_group"],
            })

    used_bars: set[tuple[str, str]] = set()

    def pick_bars(pool: list[dict[str, Any]], n: int, *, c_only: bool = False) -> list[dict[str, Any]]:
        avail = []
        seen_local = set()
        for item in pool:
            key = (item["work_key"], item["measure_id"])
            if key in used_bars or key in seen_local:
                continue
            if c_only and item.get("clef_group") != "c_clef":
                continue
            seen_local.add(key)
            avail.append(item)
        rng.shuffle(avail)
        chosen = []
        for item in avail:
            if len(chosen) >= n:
                break
            key = (item["work_key"], item["measure_id"])
            if key in used_bars:
                continue
            used_bars.add(key)
            chosen.append(item)
        if len(chosen) < n:
            raise SystemExit(f"Unable to fill quota {n}; got {len(chosen)}")
        return chosen

    type_order = [
        ("pitch_step", quotas["pitch_step"], 50),
        ("accidental", quotas["accidental"], 15),
        ("tie", quotas["tie"], 15),
        ("duration", quotas["duration"], 15),
        ("missing_note", 25, 8),
        ("extra_note", 25, 8),
    ]
    plan: list[tuple[str, dict[str, Any]]] = []
    for label, n, c_floor in type_order:
        pool = candidates_by_type.get(label) or []
        c_chosen = pick_bars(pool, min(c_floor, n), c_only=True)
        remain = n - len(c_chosen)
        rest = pick_bars(pool, remain) if remain else []
        for item in c_chosen + rest:
            plan.append((label, item))

    mutations = []
    mutated_ok = 0
    for label, cand in plan:
        mei = mei_dir / files[cand["work_key"]].name
        if label == "extra_note":
            applied = _apply_extra_note(mei, cand["measure_id"], rng)
            if applied is None:
                raise SystemExit(f"extra_note mutation failed for {cand['work_key']} {cand['measure_id']}")
            category = "missing_or_extra_note"
            subtype = "extra_note"
        else:
            applied = _apply_candidate(mei, cand, rng)
            if applied is None:
                raise SystemExit(f"{label} mutation failed for {cand['work_key']} {cand['measure_id']}")
            if label == "pitch_step":
                root = ET.parse(mei).getroot()
                if _ties_have_mismatched_endpoints(root):
                    raise SystemExit(f"pitch_step created mismatched tie endpoints in {cand['work_key']} {cand['measure_id']}")
            category = "missing_or_extra_note" if label == "missing_note" else label
            subtype = "missing_note" if label == "missing_note" else label
        if not _xml_ok(mei):
            raise SystemExit(f"XML invalid after mutating {mei}")
        mutated_ok += 1
        meta = bar_meta[(cand["work_key"], cand["measure_id"])]
        if meta.get("surface_index") is None:
            raise SystemExit(f"Missing surface_index for {cand['work_key']} {cand['measure_id']}")
        mutations.append({
            "work_key": cand["work_key"],
            "measure_id": cand["measure_id"],
            "measure_n": cand.get("measure_n") or meta["measure_n"],
            "bsb_stem": meta["bsb_stem"],
            "printed_page": meta["printed_page"],
            "surface_index": meta["surface_index"],
            "system": meta["system"],
            "clef_group": meta["clef_group"],
            "c_clef_any_staff": meta["c_clef_any_staff"],
            "error_type": category,
            "subtype": subtype,
            "bar_id": meta["bar_id"],
            "is_error": True,
        })

    import regenerate_accid_ges
    for key in CLEAN_991_WORKS:
        mei = mei_dir / files[key].name
        _assert_dest_inside(mei, out_dir)
        regenerate_accid_ges.write_work({"key": mei.stem, "file": str(mei)})
        if args.verify_verovio:
            from review_calibration import _verovio_ok
            if not _verovio_ok(mei):
                raise SystemExit(f"Verovio failed for {mei}")

    live_by_work = {
        key: inventory_work(mei_dir / files[key].name, key)
        for key in CLEAN_991_WORKS
    }
    for bar in inv["bars"]:
        live_ids = {
            row["measure_id"]
            for row in live_by_work[bar["work_key"]]
            if row.get("surface_index") == bar.get("surface_index")
        }
        if bar["measure_id"] not in live_ids:
            raise SystemExit(
                f"measure_id {bar['measure_id']} is not on post-mutation surface_index {bar.get('surface_index')}"
            )

    mutated_keys = {(r["work_key"], r["measure_id"]) for r in mutations}
    c_count = sum(1 for row in mutations if row["c_clef_any_staff"])
    floors = {"pitch_step": 50, "accidental": 15, "tie": 15, "duration": 15, "missing_note": 8, "extra_note": 8}
    by_sub = {}
    for row in mutations:
        by_sub.setdefault(row["subtype"], 0)
        if row["c_clef_any_staff"]:
            by_sub[row["subtype"]] += 1
    for subtype, floor in floors.items():
        if by_sub.get(subtype, 0) < floor:
            raise SystemExit(f"C-clef floor missed for {subtype}: {by_sub.get(subtype, 0)} < {floor}")
    if len(mutations) != 400 or c_count < 100:
        raise SystemExit(f"Planted 400 invariants failed: n={len(mutations)} c_clef={c_count}")
    if len(mutated_keys) != 400:
        raise SystemExit("Planted bars are not distinct")
    if len(inv["bars"]) != 991:
        raise SystemExit(f"Clean inventory is {len(inv['bars'])} bars, expected 991")

    blind_bars = []
    key_bars = []
    mutation_lookup = {(r["work_key"], r["measure_id"]): r for r in mutations}
    for bar in inv["bars"]:
        rec = {
            "bar_id": bar["bar_id"],
            "work_key": bar["work_key"],
            "measure_id": bar["measure_id"],
            "measure_n": bar["measure_n"],
            "bsb_stem": bar["bsb_stem"],
            "printed_page": bar["printed_page"],
            "surface_index": bar["surface_index"],
            "system": bar["system"],
            "clef_group": bar["clef_group"],
            "mei_file": f"mei/{files[bar['work_key']].name}",
        }
        if rec["surface_index"] is None or rec["system"] is None:
            raise SystemExit(f"Missing surface_index/system for {bar['bar_id']}")
        blind_bars.append(rec)
        key_rec = dict(rec)
        mut = mutation_lookup.get((bar["work_key"], bar["measure_id"]))
        key_rec["is_error"] = bool(mut)
        if mut:
            key_rec["error_type"] = mut["error_type"]
            key_rec["subtype"] = mut["subtype"]
            key_rec["c_clef_any_staff"] = mut["c_clef_any_staff"]
        else:
            key_rec["c_clef_any_staff"] = bar["c_clef_any_staff"]
        key_bars.append(key_rec)
    manifest = {
        "schema_version": 1,
        "dataset": "set_400",
        "seed": int(args.seed),
        "total_bars": 991,
        "bars": blind_bars,
    }
    key = {
        "schema_version": 1,
        "dataset": "planted_400",
        "seed": int(args.seed),
        "bars": key_bars,
        "mutations": mutations,
        "c_clef_bars": c_count,
        "quotas": quotas,
    }
    man_path = out_dir / "planted400_manifest.json"
    _safe_write_json(man_path, manifest, out_dir)
    _safe_write_json(out_dir / "planted400_key.json", key, out_dir)
    _scan_spoilers(man_path.read_text(encoding="utf-8"), "planted400_manifest.json")
    return {"ok": True, "bars": 991, "mutations": 400, "c_clef_bars": c_count, "xml_valid": mutated_ok}


def _clef_tuple(token: str) -> tuple[str, int]:
    token = (token or "").strip().upper()
    if not token:
        return ("G", 2)
    shape = token[0]
    line = int(token[1:]) if token[1:].isdigit() else 2
    return (shape, line)


def _sounding(node: ET.Element) -> bool:
    return _local(node.tag) in {"note", "chord"}


def _staff_clef_plan(mei: Path, measure_id: str) -> tuple[dict[int, tuple[str, int]], list[int], dict[str, str]]:
    tree = ET.parse(mei)
    root = tree.getroot()
    clef_by_id = _index_clef_ids(root)
    clefs = _initial_clefs(root, clef_by_id)
    section = root.find(f".//{MEI}section")
    entering = dict(clefs)
    target = None
    if section is not None:
        for child in list(section):
            if isinstance(child.tag, str) and _local(child.tag) == "scoreDef":
                for staff_def in child.iter(f"{MEI}staffDef"):
                    _apply_staff_def_clefs(staff_def, clefs, clef_by_id)
            elif isinstance(child.tag, str) and _local(child.tag) == "measure":
                if child.get(XML_ID) == measure_id:
                    entering = dict(clefs)
                    target = child
                    break
                _group, _active, clefs = _clef_group_for_measure(root, child, clefs, clef_by_id)
    mixed: list[int] = []
    labels: dict[int, tuple[str, int]] = {}
    if target is None:
        for staff, token in entering.items():
            try:
                labels[int(staff)] = _clef_tuple(token)
            except (TypeError, ValueError):
                continue
        return labels, mixed, entering
    for staff in target.findall(f"{MEI}staff"):
        n = staff.get("n") or ""
        try:
            staff_n = int(n)
        except (TypeError, ValueError):
            continue
        token = entering.get(n) or "G2"
        events = []
        for node in staff.iter():
            kind = _local(node.tag)
            if kind == "clef":
                events.append(("clef", _clef_token_from_node(node, clef_by_id) or token))
            elif kind in {"note", "chord"}:
                events.append(("note", None))
        in_bar_clefs = [item for item in events if item[0] == "clef"]
        if not in_bar_clefs:
            labels[staff_n] = _clef_tuple(token)
            continue
        saw_note = False
        saw_clef_after_note = False
        notes_before = False
        notes_after = False
        pending_clef = False
        token_after = token
        for kind, value in events:
            if kind == "note":
                saw_note = True
                if pending_clef:
                    notes_after = True
                else:
                    notes_before = True
            elif kind == "clef":
                if saw_note:
                    saw_clef_after_note = True
                pending_clef = True
                if value:
                    token_after = value
        if notes_before and notes_after:
            mixed.append(staff_n)
            labels[staff_n] = _clef_tuple(entering.get(n) or "G2")
        elif saw_clef_after_note and not notes_after:
            labels[staff_n] = _clef_tuple(entering.get(n) or "G2")
        elif notes_after and not notes_before:
            labels[staff_n] = _clef_tuple(token_after)
        else:
            labels[staff_n] = _clef_tuple(entering.get(n) or token)
    return labels, mixed, entering


def _clefs_by_staff_for_measure(mei: Path, measure_id: str) -> dict[int, tuple[str, int]]:
    labels, _mixed, _entering = _staff_clef_plan(mei, measure_id)
    return labels


def _render_ruler_with_mixed_clefs(scan, page, measure_id, clefs_by_staff, mixed_staves, scale: float):
    from PIL import Image, ImageDraw
    import numpy as np
    from ai_editorial_loop.notehead_geometry import staff_pos_to_pitch_label

    sys_geom, zone = page.system_for_measure(measure_id)
    if sys_geom is None or zone is None:
        raise ValueError(f"Measure {measure_id!r} not found in PageGeometry")
    if isinstance(scan, Image.Image):
        im = scan.convert("RGB")
    else:
        with Image.open(scan) as src:
            im = src.convert("RGB")
    pad_x, pad_y = 36, 56
    iw, ih = im.size
    ulx = max(0, int(zone["ulx"]) - pad_x)
    lrx = min(iw, int(zone["lrx"]) + pad_x)
    uly = max(0, int(zone["uly"]) - pad_y)
    lry = min(ih, int(zone["lry"]) + pad_y)
    crop = im.crop((ulx, uly, lrx, lry))
    if scale != 1.0:
        crop = crop.resize((int(round(crop.width * scale)), int(round(crop.height * scale))), Image.Resampling.BICUBIC)
    draw = ImageDraw.Draw(crop, "RGBA")
    xm_rel = 0.5 * ((zone["ulx"] - sys_geom.crop_ulx) + (zone["lrx"] - sys_geom.crop_ulx))
    mixed = set(mixed_staves or [])
    for st in sys_geom.staves:
        for k in range(5):
            pts = []
            for x_abs in range(ulx, lrx, 16):
                xr = int(np.clip(x_abs - sys_geom.crop_ulx, 0, sys_geom.bw.shape[1] - 1))
                y_abs = sys_geom.crop_uly + float(st.y_top[xr] + k * st.spacing[xr])
                pts.append(((x_abs - ulx) * scale, (y_abs - uly) * scale))
            if len(pts) >= 2:
                draw.line(pts, fill=(37, 99, 235, 110), width=max(1, int(round(scale * 0.75))))
        if st.staff_n in mixed:
            continue
        clef_shape, clef_line = (clefs_by_staff or {}).get(st.staff_n, ("G", 2) if st.staff_n == 1 else ("F", 4))
        for k in range(5):
            pos = 8 - 2 * k
            lbl = staff_pos_to_pitch_label(pos, clef_shape, clef_line)
            y_lbl = (sys_geom.crop_uly + st.pos_to_y(float(pos), xm_rel) - uly) * scale
            draw.text((4, y_lbl - 6), lbl, fill=(37, 99, 235, 220))
    return crop


def _resolve_mei_for_bar(bar: dict[str, Any], manifest_path: Path) -> Path:
    files = _editorial_files()
    work = bar["work_key"]
    candidates = []
    if bar.get("mei_file"):
        raw = Path(bar["mei_file"])
        candidates.append(raw if raw.is_absolute() else (manifest_path.parent / raw))
    candidates.extend([
        manifest_path.parent / "mei" / f"{work}_corr.mei",
        manifest_path.parent / "sibling_mei" / f"{work}_corr.mei",
    ])
    if work in files:
        candidates.append(files[work])
    for cand in candidates:
        if cand.is_file():
            return cand
    raise SystemExit(f"Missing MEI for {work} {bar.get('measure_id')}")


def cmd_render_ruler_crops(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = _ensure_out_dir(Path(args.out_dir))
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    from ai_editorial_loop.notehead_geometry import load_page_for_mei, render_staff_ruler_overlay
    written = []
    bars = []
    if manifest.get("error_bars") or manifest.get("control_bars"):
        bars.extend(list(manifest.get("error_bars") or []))
        bars.extend(list(manifest.get("control_bars") or []))
    else:
        bars = list(manifest.get("bars") or [])
    if getattr(args, "limit_bars", 0):
        bars = bars[: int(args.limit_bars)]
    img_dir = Path(args.img_dir) if getattr(args, "img_dir", None) else DEFAULT_IMG_DIR
    crop_map = {}
    for bar in bars:
        if bar.get("surface_index") is None:
            raise SystemExit(f"Missing surface_index for {bar.get('bar_id') or bar.get('measure_id')}")
        mei = _resolve_mei_for_bar(bar, manifest_path)
        inv = {row["measure_id"]: row for row in inventory_work(mei, bar["work_key"])}
        live = inv.get(bar["measure_id"])
        if live is None or int(live.get("surface_index") or -1) != int(bar["surface_index"]):
            raise SystemExit(f"measure_id {bar['measure_id']} is not on surface_index {bar['surface_index']}")
        scan = img_dir / f"{bar.get('bsb_stem')}.jpg"
        if not scan.is_file():
            raise SystemExit(f"Missing scan JPEG: {scan}")
        page = load_page_for_mei(mei, scan_path=scan, surface_index=int(bar["surface_index"]), corpus_root=ROOT)
        if page is None:
            raise SystemExit(f"Unable to load page geometry for {bar['measure_id']}")
        clefs_by_staff, mixed_staves, _entering = _staff_clef_plan(mei, bar["measure_id"])
        if mixed_staves:
            img = _render_ruler_with_mixed_clefs(
                scan, page, bar["measure_id"], clefs_by_staff, mixed_staves, float(args.scale),
            )
        else:
            img = render_staff_ruler_overlay(
                scan, page, bar["measure_id"],
                clefs_by_staff=clefs_by_staff, measure_score=None, scale=float(args.scale),
            )
        dest = out_dir / f"{bar.get('bar_id') or bar['measure_id']}_ruler.png"
        _assert_dest_inside(dest, out_dir)
        img.save(dest)
        written.append(str(dest))
        crop_map[bar["measure_id"]] = str(dest)
        if mixed_staves:
            crop_map.setdefault("_mixed", [])
            crop_map["_mixed"].append({"measure_id": bar["measure_id"], "mixed_clef_staves": mixed_staves})
    bundle_src = Path(args.stage0_bundle) if getattr(args, "stage0_bundle", None) else (manifest_path.parent / "stage0_bundle.json")
    if bundle_src.is_file():
        bundle = json.loads(bundle_src.read_text(encoding="utf-8"))
        systems = bundle if isinstance(bundle, list) else bundle.get("systems") or bundle.get("bundles") or []
        if isinstance(bundle, dict) and not systems:
            systems = [bundle]
        for system in systems if isinstance(systems, list) else []:
            if not isinstance(system, dict):
                continue
            for measure in system.get("measures") or []:
                mid = measure.get("measure_id")
                if mid in crop_map:
                    crops = measure.setdefault("crops", {})
                    crops["facs_measure_png"] = crop_map[mid]
        _safe_write_json(out_dir / "stage0_bundle.json", bundle, out_dir)
    mixed_rows = crop_map.pop("_mixed", []) if isinstance(crop_map.get("_mixed"), list) else []
    manifest_out = {
        "schema_version": 1,
        "crops": {k: v for k, v in crop_map.items() if not str(k).startswith("_")},
        "mixed_clef_staves": mixed_rows,
    }
    _safe_write_json(out_dir / "ruler_crops_manifest.json", manifest_out, out_dir)
    stage0_dir = Path(args.stage0_dir) if getattr(args, "stage0_dir", None) else None
    if stage0_dir is not None:
        src_manifest = stage0_dir / "stage0_manifest.json"
        if not src_manifest.is_file():
            raise SystemExit(f"Missing stage0_manifest.json in {stage0_dir}")
        dest_stage0 = _safe_mkdir(out_dir / "stage0", out_dir)
        dest_bundles = _safe_mkdir(dest_stage0 / "bundles", out_dir)
        copied_manifest = json.loads(src_manifest.read_text(encoding="utf-8"))
        for rec in copied_manifest.get("pages") or []:
            facs_crops = rec.get("facs_crops")
            if isinstance(facs_crops, dict) and isinstance(facs_crops.get("measure_pngs"), dict):
                for mid in list(facs_crops["measure_pngs"]):
                    if mid in crop_map:
                        facs_crops["measure_pngs"][mid] = crop_map[mid]
            raw_bundle = rec.get("bundles_json")
            if not raw_bundle:
                continue
            bundle_path = Path(raw_bundle)
            if not bundle_path.is_file():
                alt = stage0_dir / "bundles" / Path(raw_bundle).name
                bundle_path = alt if alt.is_file() else bundle_path
            if not bundle_path.is_file():
                raise SystemExit(f"Missing Stage 0 bundles JSON: {raw_bundle}")
            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
            systems = bundle if isinstance(bundle, list) else bundle.get("systems") or bundle.get("bundles") or []
            if isinstance(bundle, dict) and not systems:
                systems = [bundle]
            for system in systems if isinstance(systems, list) else []:
                if not isinstance(system, dict):
                    continue
                for measure in system.get("measures") or []:
                    mid = measure.get("measure_id")
                    if mid in crop_map:
                        crops = measure.setdefault("crops", {})
                        crops["facs_measure_png"] = crop_map[mid]
            dest_bundle = dest_bundles / bundle_path.name
            _safe_write_json(dest_bundle, bundle, out_dir)
            rec["bundles_json"] = str(dest_bundle)
        _safe_write_json(dest_stage0 / "stage0_manifest.json", copied_manifest, out_dir)
    return {"ok": True, "crops": len(written), "out_dir": str(out_dir), "mixed_clef_staves": mixed_rows}


def _score_page_flags(mei: Path, scan: Path, surface_index: int, threshold: float, breve_threshold: float) -> set[str]:
    from ai_editorial_loop.notehead_geometry import load_page_for_mei, score_notes
    page = load_page_for_mei(mei, scan_path=scan, surface_index=surface_index, corpus_root=ROOT)
    if page is None:
        raise SystemExit(f"Unable to load page geometry for {mei} surface {surface_index}")
    result = score_notes(mei, page, threshold=threshold, breve_threshold=breve_threshold)
    return set(result.to_dict().get("flagged_measure_ids") or [])


def cmd_run_a3(args: argparse.Namespace) -> dict[str, Any]:
    t0 = time.monotonic()
    manifest_path = Path(args.manifest)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dataset = args.dataset
    key = None
    if dataset == "planted400":
        key_path = Path(args.key) if args.key else (manifest_path.parent / "planted400_key.json")
        if not key_path.is_file():
            raise SystemExit("planted400 requires --key or planted400_key.json beside --manifest")
        key = json.loads(key_path.read_text(encoding="utf-8"))
        bars = list(key.get("bars") or [])
        if len(bars) == 0:
            raise SystemExit("planted400 key has no bars")
        man_bars = list(manifest.get("bars") or [])
        if len(man_bars) != len(bars):
            raise SystemExit("planted400 manifest/key bar counts differ")
        man_index = {str(row.get("bar_id")): row for row in man_bars}
        for row in bars:
            other = man_index.get(str(row.get("bar_id")))
            if other is None:
                raise SystemExit(f"planted400 key bar_id {row.get('bar_id')} missing from manifest")
            for field in ("bar_id", "work_key", "measure_id", "surface_index"):
                if str(other.get(field)) != str(row.get(field)):
                    raise SystemExit(f"planted400 manifest/key mismatch on {field} for {row.get('bar_id')}")
    else:
        bars = list(manifest.get("error_bars") or []) + list(manifest.get("control_bars") or [])
        if not bars:
            bars = list(manifest.get("bars") or [])
        if len(bars) == 0:
            raise SystemExit("known79 manifest has no bars")
    mei_root = manifest_path.parent
    pages = []
    seen = set()
    for bar in bars:
        if bar.get("surface_index") is None:
            raise SystemExit(f"Missing surface_index for {bar.get('bar_id') or bar.get('measure_id')}")
        pk = (bar["work_key"], bar.get("bsb_stem"), int(bar["surface_index"]))
        if pk not in seen:
            seen.add(pk)
            pages.append(pk)
    if args.limit_pages:
        pages = pages[: int(args.limit_pages)]
        allowed = {(w, s) for w, s, _i in pages}
        bars = [b for b in bars if (b["work_key"], b.get("bsb_stem")) in allowed]
    flagged: set[tuple[str, str]] = set()
    img_dir = Path(args.img_dir) if getattr(args, "img_dir", None) else DEFAULT_IMG_DIR
    inventories: dict[str, dict[str, Any]] = {}
    for work, stem, surface_index in pages:
        mei = mei_root / "mei" / f"{work}_corr.mei"
        if not mei.is_file():
            sib = mei_root / "sibling_mei" / f"{work}_corr.mei"
            mei = sib if sib.is_file() else None
        if mei is None or not Path(mei).is_file():
            raise SystemExit(f"Missing materialized MEI for {work} inside {mei_root}")
        mei_path = Path(mei)
        if mei_path.is_symlink():
            raise SystemExit(f"Refusing symlink MEI: {mei_path}")
        try:
            mei_path.resolve().relative_to(Path(mei_root).resolve())
        except ValueError as exc:
            raise SystemExit(f"MEI {mei_path} escapes mei_root {mei_root}") from exc
        scan = img_dir / f"{stem}.jpg"
        if not scan.is_file():
            raise SystemExit(f"Missing scan JPEG: {scan}")
        inventories[work] = {row["measure_id"]: row for row in inventory_work(Path(mei), work)}
        ids = _score_page_flags(Path(mei), scan, int(surface_index), float(args.threshold), float(args.breve_threshold))
        for mid in ids:
            flagged.add((work, mid))
    truth = []
    preds = {}
    for bar in bars:
        live = (inventories.get(bar["work_key"]) or {}).get(bar["measure_id"])
        if live is None or int(live.get("surface_index") or -1) != int(bar["surface_index"]):
            raise SystemExit(f"measure_id {bar['measure_id']} does not belong to surface_index {bar['surface_index']}")
        rec = dict(bar)
        if dataset == "planted400":
            rec["is_error"] = bool(bar.get("is_error"))
        else:
            rec["is_error"] = bool(bar.get("is_error") or bar.get("role") == "error")
        rec["page_key"] = bar.get("bsb_stem")
        rec["page_cluster_key"] = bar.get("bsb_stem")
        rec["work_surface_key"] = f"{bar['work_key']}:{bar.get('bsb_stem')}"
        rec["bar_id"] = bar.get("bar_id") or f"{bar['work_key']}::{bar['measure_id']}"
        truth.append(rec)
        preds[rec["bar_id"]] = {"predicted_error": (bar["work_key"], bar["measure_id"]) in flagged, "flagged": (bar["work_key"], bar["measure_id"]) in flagged}
    elapsed = time.monotonic() - t0
    scored = score_arm_predictions(
        truth, preds, arm_id="A3", arm_kind="audit",
        telemetry={
            "effective_tokens": {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            "workflow_wall_seconds": elapsed,
        },
    )
    scored["dataset"] = "known_79" if dataset == "known79" else "planted_400"
    scored["flagged_bars"] = len(flagged)
    scored["workflow_wall_seconds"] = elapsed
    refuse_out_file(Path(args.out))
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(Path(args.out), scored)
    return {"ok": True, "out": args.out, "recall": (scored.get("metrics") or {}).get("recall"), "n_bars": scored.get("n_bars"), "minutes_per_page": scored.get("minutes_per_page")}


def _h5_work_files(manifest: dict[str, Any]) -> dict[str, Path]:
    files: dict[str, Path] = {}
    works = manifest.get("works")
    if isinstance(works, list):
        for work in works:
            if not isinstance(work, dict):
                continue
            key = work.get("work_key") or work.get("key")
            rel = work.get("file")
            if key and rel:
                path = Path(rel)
                files[str(key)] = path if path.is_absolute() else (ROOT / path)
    if not files:
        files = _editorial_files()
        editorial = ROOT / "validation" / "editorial-works.json"
        if editorial.is_file():
            data = json.loads(editorial.read_text(encoding="utf-8"))
            for work in data.get("works") or []:
                key = work.get("key") or work.get("work_key")
                rel = work.get("file")
                if key and rel and key not in files:
                    path = Path(rel)
                    files[str(key)] = path if path.is_absolute() else (ROOT / path)
    return files


def cmd_run_h5(args: argparse.Namespace) -> dict[str, Any]:
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    files = _h5_work_files(manifest)
    work_pages: list[dict[str, Any]] = []
    inv_bars = manifest.get("bars") if isinstance(manifest.get("bars"), list) else None
    if inv_bars:
        seen = []
        for bar in inv_bars:
            key = (bar["work_key"], bar.get("bsb_stem"), bar.get("surface_index") or 1)
            if key not in seen:
                seen.append(key)
        work_pages = [{"work_key": w, "bsb_stem": s, "surface_index": i, "scan_path": None} for w, s, i in seen]
    elif manifest.get("pages"):
        work_pages = list(manifest.get("pages") or [])
    else:
        for work, mei in files.items():
            if not Path(mei).is_file():
                continue
            rows = inventory_work(Path(mei), work)
            seen = []
            for row in rows:
                key = (row.get("bsb_stem"), row.get("surface_index") or 1)
                if key not in seen:
                    seen.append(key)
                    work_pages.append({
                        "work_key": work,
                        "bsb_stem": row.get("bsb_stem"),
                        "surface_index": row.get("surface_index") or 1,
                    })
    physical = []
    by_stem: dict[str, list[dict[str, Any]]] = {}
    for page in work_pages:
        stem = str(page.get("bsb_stem") or "")
        if stem not in by_stem:
            physical.append(stem)
            by_stem[stem] = []
        by_stem[stem].append(page)
    physical = physical[: int(args.pages)]
    work_pages = [page for stem in physical for page in by_stem[stem]]
    rng = random.Random(int(args.seed))
    tp = fn = flagged_clean = clean_total = 0
    by_clef = {"c_clef": {"tp": 0, "fn": 0, "flagged_clean": 0, "clean_total": 0},
               "g_f_clef": {"tp": 0, "fn": 0, "flagged_clean": 0, "clean_total": 0}}
    from review_calibration import _apply_candidate, _collect_candidates, _is_tied
    import regenerate_accid_ges
    img_dir = Path(args.img_dir) if getattr(args, "img_dir", None) else Path(manifest.get("img_dir") or DEFAULT_IMG_DIR)
    with tempfile.TemporaryDirectory(prefix="h5_") as tmp:
        tmp_path = Path(tmp)
        for page in work_pages:
            work = page.get("work_key") or page.get("key")
            src = files[work]
            dest = tmp_path / f"{work}_{page['bsb_stem']}.mei"
            shutil.copy2(src, dest)
            cands = [c for c in _collect_candidates(dest, work) if c["error_type"] == "pitch_step"]
            root = ET.parse(dest).getroot()
            cands = [c for c in cands if not (c.get("note_id") and _is_tied(root, c["note_id"]))]
            inv = inventory_work(src, work)
            page_mids = {row["measure_id"] for row in inv if row.get("bsb_stem") == page.get("bsb_stem")}
            cands = [c for c in cands if c["measure_id"] in page_mids]
            planted_ids = set()
            rng.shuffle(cands)
            for cand in cands:
                if cand["measure_id"] in planted_ids:
                    continue
                applied = _apply_candidate(dest, cand, rng)
                if applied:
                    planted_ids.add(cand["measure_id"])
                    break
            if planted_ids:
                regenerate_accid_ges.write_work({"key": dest.stem, "file": str(dest)})
            scan = Path(page["scan_path"]) if page.get("scan_path") else (img_dir / f"{page['bsb_stem']}.jpg")
            if not scan.is_file():
                raise SystemExit(f"Missing scan JPEG: {scan}")
            flagged = _score_page_flags(dest, scan, int(page.get("surface_index") or 1), float(args.threshold), float(args.breve_threshold))
            meta = {row["measure_id"]: row for row in inv if row.get("bsb_stem") == page.get("bsb_stem")}
            for mid in planted_ids:
                hit = mid in flagged
                if hit:
                    tp += 1
                else:
                    fn += 1
                stratum = (meta.get(mid) or {}).get("clef_group") or "g_f_clef"
                by_clef[stratum]["tp" if hit else "fn"] += 1
            for mid, row in meta.items():
                if mid in planted_ids:
                    continue
                clean_total += 1
                stratum = row.get("clef_group") or "g_f_clef"
                by_clef[stratum]["clean_total"] += 1
                if mid in flagged:
                    flagged_clean += 1
                    by_clef[stratum]["flagged_clean"] += 1
    recall = (tp / (tp + fn)) if (tp + fn) else 0.0
    flag_rate = (flagged_clean / clean_total) if clean_total else 0.0
    volume = str(getattr(args, "volume", None) or "custom_volume")
    physical_pages = len(physical)
    if volume == "band2" and physical_pages == 20:
        dataset = "first_20_pages_band_2"
    else:
        dataset = f"{volume}_{physical_pages}_pages"
    result = {
        "schema_version": 1,
        "arm_id": "A3",
        "hypothesis": "H5",
        "dataset": dataset,
        "volume": volume,
        "pages": physical_pages,
        "pages_evaluated": physical_pages,
        "physical_pages_evaluated": physical_pages,
        "work_pages_evaluated": len(work_pages),
        "recall": recall,
        "flag_rate": flag_rate,
        "tp": tp,
        "fn": fn,
        "flagged_clean": flagged_clean,
        "clean_total": clean_total,
        "by_clef_stratum": {
            k: {
                "recall": (v["tp"] / (v["tp"] + v["fn"])) if (v["tp"] + v["fn"]) else None,
                "flag_rate": (v["flagged_clean"] / v["clean_total"]) if v["clean_total"] else None,
                **v,
            }
            for k, v in by_clef.items()
        },
        "passed": recall >= 0.65 and flag_rate <= 0.035,
    }
    refuse_out_file(Path(args.out))
    atomic_write_json(Path(args.out), result)
    return {"ok": True, **{k: result[k] for k in ("recall", "flag_rate", "passed", "pages")}}


def cmd_score(args: argparse.Namespace) -> dict[str, Any]:
    protocol = load_benchmark_protocol(args.protocol)
    arms = {}
    for spec in args.arm or []:
        arm_id, path = spec.split("=", 1)
        arms[arm_id] = json.loads(Path(path).read_text(encoding="utf-8"))
    h5 = json.loads(Path(args.h5).read_text(encoding="utf-8")) if args.h5 else None
    evaluation = evaluate_hypotheses(protocol, arms, h5_result=h5)
    refuse_out_file(Path(args.out))
    atomic_write_json(Path(args.out), evaluation)
    if args.markdown:
        refuse_out_file(Path(args.markdown))
        Path(args.markdown).write_text(render_benchmark_markdown(evaluation), encoding="utf-8")
    return {"ok": True, "out": args.out, "decisions": {k: v.get("status") for k, v in evaluation["decisions"].items()}}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify-protocol")
    v.add_argument("--protocol", default=str(ROOT / "validation" / "benchmark_protocol.json"))

    c = sub.add_parser("prepare-clean991")
    c.add_argument("--out-dir", required=True)
    c.add_argument("--spotcheck-verdict")

    s = sub.add_parser("prepare-spotcheck")
    s.add_argument("--out-dir", required=True)
    s.add_argument("--count", type=int, default=120)
    s.add_argument("--seed", type=int, default=20261226)
    s.add_argument("--no-crops", action="store_true")

    ss = sub.add_parser("score-spotcheck")
    ss.add_argument("--key", required=True)
    ss.add_argument("--responses", required=True)
    ss.add_argument("--out")

    k = sub.add_parser("prepare-known79")
    k.add_argument("--out-dir", required=True)
    k.add_argument("--git-rev", default="41cea34")
    k.add_argument("--seed", type=int, default=20261226)

    p = sub.add_parser("prepare-planted400")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--seed", type=int, default=20261226)
    p.add_argument("--verify-verovio", action="store_true")

    r = sub.add_parser("render-ruler-crops")
    r.add_argument("--manifest", required=True)
    r.add_argument("--out-dir", required=True)
    r.add_argument("--scale", type=float, default=2.0)
    r.add_argument("--limit-bars", type=int, default=0)
    r.add_argument("--stage0-bundle")
    r.add_argument("--stage0-dir")
    r.add_argument("--img-dir")

    a = sub.add_parser("run-a3")
    a.add_argument("--dataset", required=True, choices=("known79", "planted400"))
    a.add_argument("--manifest", required=True)
    a.add_argument("--key")
    a.add_argument("--out", required=True)
    a.add_argument("--threshold", type=float, default=0.70)
    a.add_argument("--breve-threshold", type=float, default=0.50)
    a.add_argument("--limit-pages", type=int, default=0)
    a.add_argument("--img-dir")

    h = sub.add_parser("run-h5")
    h.add_argument("--manifest", required=True)
    h.add_argument("--out", required=True)
    h.add_argument("--pages", type=int, default=20)
    h.add_argument("--volume", default="custom_volume")
    h.add_argument("--seed", type=int, default=20261226)
    h.add_argument("--threshold", type=float, default=0.70)
    h.add_argument("--breve-threshold", type=float, default=0.50)
    h.add_argument("--img-dir")

    sc = sub.add_parser("score")
    sc.add_argument("--protocol", default=str(ROOT / "validation" / "benchmark_protocol.json"))
    sc.add_argument("--arm", action="append", default=[])
    sc.add_argument("--h5")
    sc.add_argument("--out", required=True)
    sc.add_argument("--markdown")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "verify-protocol":
        print(json.dumps(verify_protocol_live(Path(args.protocol)), indent=2))
        return 0
    if args.cmd == "prepare-clean991":
        print(json.dumps(cmd_prepare_clean991(args), indent=2))
        return 0
    if args.cmd == "prepare-spotcheck":
        print(json.dumps(cmd_prepare_spotcheck(args), indent=2))
        return 0
    if args.cmd == "score-spotcheck":
        return cmd_score_spotcheck(args)
    if args.cmd == "prepare-known79":
        print(json.dumps(cmd_prepare_known79(args), indent=2))
        return 0
    if args.cmd == "prepare-planted400":
        print(json.dumps(cmd_prepare_planted400(args), indent=2))
        return 0
    if args.cmd == "render-ruler-crops":
        print(json.dumps(cmd_render_ruler_crops(args), indent=2))
        return 0
    if args.cmd == "run-a3":
        print(json.dumps(cmd_run_a3(args), indent=2))
        return 0
    if args.cmd == "run-h5":
        print(json.dumps(cmd_run_h5(args), indent=2))
        return 0
    if args.cmd == "score":
        print(json.dumps(cmd_score(args), indent=2))
        return 0
    raise SystemExit(f"Unknown command {args.cmd}")


if __name__ == "__main__":
    raise SystemExit(main())
