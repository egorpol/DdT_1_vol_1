#!/usr/bin/env python3
"""Bundle post-Stage-3 work finalization into one deterministic, idempotent command.

Executes the full publication pipeline under LC_NUMERIC=C:
  0. Verify Stage 3 against Stage 2 receipts and the editorial ledger
  1. Polish rest placements on staged copies of Stage 3 page MEIs (fix_rest_placements) + verify 0 exact SVG collisions
  2. Assemble publication-profile work MEI (assemble_work_mei) + regenerate whole-work @accid.ges
  3. Polish rest placements on assembled work MEI + verify 0 exact SVG rest collisions
  4. Run full work-mode deterministic gate (XML, RELAX NG, Schematron, CAMAT, @accid.ges, musical_lint, Verovio)
  5. Idempotently upsert work metadata into validation/editorial-works.json, validation/works.json,
     and scripts/build_site.py (preserving existing human review records)
  6. Refresh tracked editorial consistency CSVs and validation/editorial-reports.json
  7. Rebuild the static Verovio + MIDI web viewer (_site)
  8. Optionally render Review Workbench v3 HTMLs for every page of the assembled work
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.locale_guard import ensure_c_locale
from edition_pipeline.exceptions import LedgerError, ReplayMismatchError
from edition_pipeline.fingerprints import sha256_bytes
from edition_pipeline.ledger import LEDGER_FILENAME

WORK_ID_RE = re.compile(r"^[a-z0-9_]+$")
DEFAULT_CANVAS_PREFIX = "https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/"
DEFAULT_STAFF_ROLES = {"1": "organ_upper", "2": "organ_lower"}

KNOWN_ROLE_LABELS = {
    "organ_upper", "organ_lower", "organ_pedal",
    "keyboard_upper", "keyboard_lower",
    "cantus", "cantus_1", "cantus_2",
    "altus", "altus_1", "altus_2",
    "tenor", "tenor_1", "tenor_2", "tenor_3", "tenor_4",
    "bassus",
}


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _parse_versus_headings(items: list[str] | dict[str, str] | None) -> dict[tuple[int, str], str]:
    out: dict[tuple[int, str], str] = {}
    if not items:
        return out
    if isinstance(items, dict):
        for loc, txt in items.items():
            p_s, m_s = str(loc).split(":", 1)
            out[(int(p_s), str(m_s))] = str(txt).strip()
        return out
    for raw in items:
        loc, txt = raw.split("=", 1)
        p_s, m_s = loc.split(":", 1)
        out[(int(p_s), m_s)] = txt.strip()
    return out


def _parse_versus_meters(
    items: list[str] | dict[str, dict[str, str] | str] | None,
) -> dict[tuple[int, str], dict[str, str]]:
    out: dict[tuple[int, str], dict[str, str]] = {}
    if not items:
        return out
    if isinstance(items, dict):
        for loc, val in items.items():
            p_s, m_s = str(loc).split(":", 1)
            if isinstance(val, dict):
                out[(int(p_s), str(m_s))] = {str(k): str(v) for k, v in val.items()}
            else:
                parts = str(val).split(":")
                cu = parts[0].split("/")
                d = {"count": cu[0], "unit": cu[1]}
                if len(parts) > 1 and parts[1]:
                    d["sym"] = parts[1]
                out[(int(p_s), str(m_s))] = d
        return out
    for raw in items:
        loc, spec = raw.split("=", 1)
        p_s, m_s = loc.split(":", 1)
        parts = spec.split(":")
        cu = parts[0].split("/")
        d = {"count": cu[0], "unit": cu[1]}
        if len(parts) > 1 and parts[1]:
            d["sym"] = parts[1]
        out[(int(p_s), m_s)] = d
    return out


def count_exact_svg_rest_collisions(mei_source: Path | bytes) -> list[dict[str, Any]]:
    """Render MEI via Verovio and return any exact SVG bounding-box collisions on rests."""
    ensure_c_locale()
    import fix_rest_placements

    mei_bytes = mei_source.read_bytes() if isinstance(mei_source, Path) else mei_source
    rendered = fix_rest_placements._render_and_extract(mei_bytes)
    collisions: list[dict[str, Any]] = []
    for mid, mr in rendered.items():
        for rid, rinfo in mr.rests.items():
            for item in mr.ink:
                if item.owner_id == rid or item.kind == "curve":
                    continue
                if fix_rest_placements._boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0):
                    collisions.append({
                        "measure_id": mid,
                        "rest_id": rid,
                        "staff_n": rinfo.staff_n,
                        "layer_n": getattr(rinfo, "layer_n", None),
                        "collider_kind": item.kind,
                        "collider_owner": item.owner_id,
                    })
                    break
    return collisions


def _sync_manifest_scope_counts(data: dict[str, Any]) -> None:
    """Keep explicit ``N numbered work(s)`` / ``M SSWV work(s)`` counts in ``scope`` aligned with ``works``."""
    scope = data.get("scope")
    if not isinstance(scope, str) or not scope.strip():
        return
    works = data.get("works") or []
    numbered = {
        (m.group(1) if (m := re.match(r"^(part\d+_\d+)(?:_|$)", str(w.get("key", "")))) else str(w.get("key", "")))
        for w in works
    }
    sswv = sum(1 for w in works if re.match(r"^SSWV\s+\d+\b", str(w.get("catalogue", ""))))
    scope = re.sub(
        r"\b\d+\s+numbered\s+works?\b",
        f"{len(numbered)} numbered {'work' if len(numbered) == 1 else 'works'}",
        scope,
        flags=re.IGNORECASE,
    )
    scope = re.sub(
        r"\b\d+\s+SSWV\s+works?\b",
        f"{sswv} SSWV {'work' if sswv == 1 else 'works'}",
        scope,
        flags=re.IGNORECASE,
    )
    data["scope"] = scope


def upsert_work_manifest(
    manifest_path: Path,
    *,
    work_key: str,
    rel_file: str,
    catalogue: str,
    printed_from: str,
    printed_to: str,
    staff_roles: dict[str, str],
    consulted_sources: list[str],
    primary_canvas_prefix: str,
    explicit_status: str | None = None,
    dry_run: bool = False,
    rel_final_file: str | None = None,
) -> str:
    """Idempotently insert or update a work record in editorial-works.json / works.json.

    Preserves existing ``review``, ``annotation_reviews``, and ``editorial_status`` when updating
    an already-listed work (unless ``explicit_status`` is explicitly provided).
    Accepts the obsolete ``rel_final_file`` keyword for older callers.
    Returns ``"insert"`` or ``"update"``.
    """
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    works = data.setdefault("works", [])
    existing_idx = next((i for i, w in enumerate(works) if w.get("key") == work_key), None)

    if existing_idx is not None:
        old = works[existing_idx]
        updated = {
            **old,
            "key": work_key,
            "file": rel_file,
            "catalogue": catalogue,
            "consulted_sources": list(consulted_sources),
            "printed_page_range": {"from": printed_from, "to": printed_to},
            "primary_canvas_prefix": primary_canvas_prefix,
            "staff_roles": dict(staff_roles),
            "editorial_status": explicit_status or old.get("editorial_status") or "ai-audited-pending-human-review",
            "review": old.get("review"),
            "annotation_reviews": old.get("annotation_reviews", {}),
        }
        updated.pop("final_file", None)
        works[existing_idx] = updated
        action = "update"
    else:
        works.append({
            "key": work_key,
            "file": rel_file,
            "catalogue": catalogue,
            "consulted_sources": list(consulted_sources),
            "printed_page_range": {"from": printed_from, "to": printed_to},
            "primary_canvas_prefix": primary_canvas_prefix,
            "staff_roles": dict(staff_roles),
            "editorial_status": explicit_status or "ai-audited-pending-human-review",
            "review": None,
            "annotation_reviews": {},
        })
        action = "insert"

    _sync_manifest_scope_counts(data)

    if not dry_run:
        _atomic_write_text(manifest_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return action


def _format_build_site_parts_expr(staff_roles: dict[str, str]) -> str:
    ordered_keys = sorted(staff_roles.keys(), key=lambda s: (0, int(s)) if str(s).isdigit() else (1, 0))
    roles = [staff_roles[k] for k in ordered_keys]
    if roles == ["organ_upper", "organ_lower"]:
        return "DEFAULT_KEYBOARD_PARTS"
    if roles and all(r in KNOWN_ROLE_LABELS for r in roles):
        quoted = ", ".join(json.dumps(r, ensure_ascii=False) for r in roles)
        return f"_open_score_parts([{quoted}])"
    parts = [
        {"role": role, "label": role, "channel": ch, "program": 19}
        for ch, role in enumerate(roles)
    ]
    return repr(parts)


def _format_build_site_entry(entry: dict[str, Any], staff_roles: dict[str, str]) -> list[str]:
    parts_expr = _format_build_site_parts_expr(staff_roles)
    pages_json = json.dumps(entry["pages"], ensure_ascii=False)
    return [
        "    {\n",
        f'        "key": {json.dumps(entry["key"], ensure_ascii=False)},\n',
        f'        "id": {json.dumps(entry["id"], ensure_ascii=False)},\n',
        f'        "label": {json.dumps(entry["label"], ensure_ascii=False)},\n',
        f'        "composer": {json.dumps(entry["composer"], ensure_ascii=False)},\n',
        f'        "title": {json.dumps(entry["title"], ensure_ascii=False)},\n',
        f'        "catalogue": {json.dumps(entry["catalogue"], ensure_ascii=False)},\n',
        f'        "pages": {pages_json},\n',
        f'        "parts": {parts_expr},\n',
        "    },\n",
    ]


def upsert_build_site_works(
    build_site_path: Path,
    *,
    work_key: str,
    work_id: str,
    label: str,
    composer: str,
    title: str,
    catalogue: str,
    printed_from: str,
    printed_to: str,
    staff_roles: dict[str, str],
    dry_run: bool = False,
) -> str:
    """AST-guided idempotent upsert of a work entry into scripts/build_site.py's WORKS list."""
    if not WORK_ID_RE.fullmatch(work_id):
        raise ValueError(f"work_id {work_id!r} violates site/viewer.js pattern ^[a-z0-9_]+$")

    source = build_site_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(build_site_path))
    works_list_node: ast.List | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "WORKS" for t in node.targets
        ):
            if isinstance(node.value, ast.List):
                works_list_node = node.value
                break
    if works_list_node is None:
        raise ValueError(f"Could not find top-level `WORKS = [...]` list in {build_site_path}")

    existing_node: ast.Dict | None = None
    for elt in works_list_node.elts:
        if not isinstance(elt, ast.Dict):
            continue
        elt_key = None
        elt_id = None
        for k, v in zip(elt.keys, elt.values):
            if isinstance(k, ast.Constant) and isinstance(v, ast.Constant):
                if k.value == "key":
                    elt_key = v.value
                elif k.value == "id":
                    elt_id = v.value
        if elt_key == work_key:
            existing_node = elt
        elif elt_id == work_id:
            raise ValueError(
                f"work_id {work_id!r} is already used by {elt_key!r} in {build_site_path}"
            )

    entry_lines = _format_build_site_entry(
        {
            "key": work_key,
            "id": work_id,
            "label": label,
            "composer": composer,
            "title": title,
            "catalogue": catalogue,
            "pages": {"from": printed_from, "to": printed_to},
        },
        staff_roles,
    )

    lines = source.splitlines(keepends=True)
    if existing_node is not None:
        start_idx = existing_node.lineno - 1
        end_idx = existing_node.end_lineno
        new_lines = lines[:start_idx] + entry_lines + lines[end_idx:]
        action = "update"
    elif not works_list_node.elts and works_list_node.lineno == works_list_node.end_lineno:
        # Handle single-line empty `WORKS = []` cleanly.
        line_idx = works_list_node.lineno - 1
        orig_line = lines[line_idx]
        before_bracket = orig_line[:works_list_node.col_offset]
        after_bracket = orig_line[works_list_node.end_col_offset:]
        new_lines = (
            lines[:line_idx]
            + [before_bracket + "[\n"]
            + entry_lines
            + ["]" + after_bracket]
            + lines[line_idx + 1:]
        )
        action = "insert"
    else:
        close_idx = works_list_node.end_lineno - 1
        prefix = list(lines[:close_idx])
        # Ensure previous list item ends with a trailing comma before appending.
        for back in range(len(prefix) - 1, -1, -1):
            stripped = prefix[back].strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.endswith("}"):
                prefix[back] = prefix[back].rstrip("\r\n") + ",\n"
            break
        new_lines = prefix + entry_lines + lines[close_idx:]
        action = "insert"

    updated_source = "".join(new_lines)
    # Validate syntax strictly before touching disk.
    ast.parse(updated_source, filename=str(build_site_path))
    if not dry_run:
        _atomic_write_text(build_site_path, updated_source)
    return action


def _validate_spec(spec: dict[str, Any], *, skip_assemble: bool) -> None:
    for req in ("work_key", "work_id", "label", "title", "catalogue", "pages"):
        if not spec.get(req):
            raise ValueError(f"Missing required publish parameter: {req}")
    if not WORK_ID_RE.fullmatch(str(spec["work_id"])):
        raise ValueError(f"Invalid work_id {spec['work_id']!r}: must match ^[a-z0-9_]+$")
    pages = [int(p) for p in spec["pages"]]
    if not pages or any(p <= 20 for p in pages):
        raise ValueError(f"pages must be BSB image numbers > 20, got {pages!r}")
    if pages != sorted(pages):
        raise ValueError(f"pages must be in ascending order, got {pages!r}")
    if not skip_assemble and not spec.get("stage3_dir") and not spec.get("input_meis"):
        raise ValueError("Either stage3_dir or input_meis is required unless --skip-assemble is set")


def publish_work(
    spec: dict[str, Any],
    *,
    root: Path = ROOT,
    dry_run: bool = False,
    skip_page_rest_fix: bool = False,
    skip_assemble: bool = False,
    skip_work_rest_fix: bool = False,
    skip_gate: bool = False,
    skip_manifests: bool = False,
    skip_reports: bool = False,
    skip_site: bool = False,
    render_review: bool = False,
    allow_rest_collisions: bool = False,
    position_decisions: Path | None = None,
    allow_unresolved_position_flags: bool = False,
    skip_position_gate: bool = False,
    ledger_path: Path | None = None,
    expected_ledger_head: str | None = None,
    skip_replay_gate: bool = False,
    require_stage2_receipts: bool = True,
    site_out: Path | None = None,
    gate_json_out: Path | None = None,
) -> dict[str, Any]:
    """Execute the bundled post-Stage-3 work finalization pipeline."""
    ensure_c_locale()
    root = Path(root).resolve()
    _validate_spec(spec, skip_assemble=skip_assemble)

    t0 = time.monotonic()
    work_key = str(spec["work_key"])
    work_id = str(spec["work_id"])
    label = str(spec["label"])
    composer = str(spec.get("composer") or "Samuel Scheidt")
    title = str(spec["title"])
    catalogue = str(spec["catalogue"])
    pages = [int(p) for p in spec["pages"]]
    printed_from = str(spec.get("printed_from") or (pages[0] - 20))
    printed_to = str(spec.get("printed_to") or (pages[-1] - 20))
    staff_roles = {str(k): str(v) for k, v in (spec.get("staff_roles") or DEFAULT_STAFF_ROLES).items()}
    staffgrp_symbol = spec.get("staffgrp_symbol")
    consulted_sources = list(spec.get("consulted_sources") or ["src.ddt1892"])
    primary_canvas_prefix = str(spec.get("primary_canvas_prefix") or DEFAULT_CANVAS_PREFIX)
    explicit_status = spec.get("editorial_status")
    revision_note = spec.get("revision_note")

    stage3_dir_raw = spec.get("stage3_dir")
    stage3_dir = (
        (Path(stage3_dir_raw) if Path(stage3_dir_raw).is_absolute() else (root / stage3_dir_raw))
        if stage3_dir_raw
        else None
    )
    stage2_dir_raw = spec.get("stage2_dir")
    stage2_dir = (
        (Path(stage2_dir_raw) if Path(stage2_dir_raw).is_absolute() else (root / stage2_dir_raw))
        if stage2_dir_raw
        else (stage3_dir.parent / "stage2" if stage3_dir is not None else None)
    )
    pos_decisions_path = position_decisions
    if pos_decisions_path is None and spec.get("position_decisions"):
        pd_raw = Path(str(spec["position_decisions"]))
        pos_decisions_path = pd_raw if pd_raw.is_absolute() else (root / pd_raw)

    out_rel = str(spec.get("file") or f"01_scheidt_tabulatura_nova_final/{work_key}_corr.mei")
    out_mei = (Path(out_rel) if Path(out_rel).is_absolute() else (root / out_rel)).resolve()
    try:
        out_rel_portable = out_mei.relative_to(root).as_posix()
    except ValueError:
        out_rel_portable = out_rel

    input_meis_raw = spec.get("input_meis")
    if input_meis_raw:
        input_meis = [
            (Path(p) if Path(p).is_absolute() else (root / p)).resolve()
            for p in input_meis_raw
        ]
    elif stage3_dir is not None:
        input_meis = [(stage3_dir / f"bsb00023110_{p:05d}_stage3.mei").resolve() for p in pages]
    else:
        input_meis = []

    output_paths = [out_mei]
    if gate_json_out is not None and not skip_gate:
        output_paths.append(gate_json_out.resolve())
    if any(output == source or (output.is_file() and source.is_file() and output.samefile(source))
           for output in output_paths for source in input_meis):
        raise ValueError("Publication outputs must be separate from the Stage 3 inputs")
    if not skip_assemble:
        if len(input_meis) != len(pages):
            raise ValueError(f"input_meis count ({len(input_meis)}) must match pages count ({len(pages)})")
        missing = [str(p) for p in input_meis if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"Missing Stage 3 page MEI(s): {', '.join(missing)}")
    elif not out_mei.is_file():
        raise FileNotFoundError(f"--skip-assemble requested, but assembled MEI does not exist: {out_mei}")

    editorial_manifest = root / "validation" / "editorial-works.json"
    works_manifest = root / "validation" / "works.json"
    build_site_path = root / "scripts" / "build_site.py"

    result: dict[str, Any] = {
        "dry_run": dry_run,
        "work_key": work_key,
        "work_id": work_id,
        "catalogue": catalogue,
        "pages": pages,
        "printed_pages": f"{printed_from}-{printed_to}",
        "output_mei": str(out_mei),
        "steps": {},
    }

    # Check unresolved Stage 2 position flags and Stage 3/Workbench pitch-edit holds.
    from ai_editorial_loop.notehead_geometry import check_unresolved_position_flags

    unit_stems = {p.name.removesuffix("_stage3.mei") for p in input_meis} if input_meis else {
        f"bsb00023110_{p:05d}" for p in pages
    }
    position_gate_report = (
        {"skipped": True, "passed": True, "unresolved_flag_count": 0, "unresolved_hold_count": 0}
        if skip_position_gate
        else check_unresolved_position_flags(
            stage2_dir=stage2_dir,
            stage3_dir=stage3_dir,
            decisions_path=pos_decisions_path,
            unit_stems=unit_stems or None,
        )
    )

    result["steps"]["position_gate"] = position_gate_report
    if not dry_run and not position_gate_report.get("passed", True) and not allow_unresolved_position_flags:
        flag_n = position_gate_report.get("unresolved_flag_count", 0)
        hold_n = position_gate_report.get("unresolved_hold_count", 0)
        sample_ids = [
            f"{r.get('unit_id')}:{r.get('measure_id')}(m.{r.get('measure_n')})"
            for r in (position_gate_report.get("unresolved_flags", []) + position_gate_report.get("unresolved_holds", []))[:5]
        ]
        raise RuntimeError(
            f"Position gate FAILED for {work_key}: {flag_n} unresolved Stage-2 flag(s) and "
            f"{hold_n} unresolved pitch-edit hold(s) lack recorded decisions in position_decisions.json "
            f"(examples: {', '.join(sample_ids)}). Record decisions or pass --allow-unresolved-position-flags."
        )

    replay_gate = {
        "passed": True,
        "skipped": True,
        "reason": "skip_assemble" if skip_assemble else "skip_replay_gate",
    }
    if not skip_replay_gate and not skip_assemble:
        from edition_pipeline.replay import verify_work_stage3_replay

        try:
            if ledger_path is None and spec.get("ledger_path"):
                ledger_path = Path(spec["ledger_path"])
            if ledger_path is None:
                ledger_dir = stage3_dir or (input_meis[0].parent if input_meis else None)
                if ledger_dir is not None:
                    candidates = [ledger_dir / LEDGER_FILENAME, ledger_dir.parent / LEDGER_FILENAME]
                    existing = [path for path in candidates if path.exists() or path.is_symlink()]
                    if len(existing) > 1:
                        raise LedgerError("Multiple default ledgers found. Supply --ledger.")
                    ledger_path = next(iter(existing), None)
            replay_gate = verify_work_stage3_replay(
                input_meis, work_key=work_key, stage2_dir=stage2_dir,
                ledger_path=(root / ledger_path) if ledger_path is not None else None,
                expected_ledger_head=(expected_ledger_head if expected_ledger_head is not None
                                      else spec.get("expected_ledger_head")),
                require_stage2_receipts=require_stage2_receipts, root=root,
            )
        except (ReplayMismatchError, LedgerError) as exc:
            if not dry_run:
                raise
            replay_gate = {"passed": False, "error": str(exc), **getattr(exc, "report", {})}
            if isinstance(exc, ReplayMismatchError) and exc.diffs:
                replay_gate["diffs"] = exc.diffs
    result["steps"]["replay_gate"] = replay_gate

    if dry_run:
        manifest_plan = {}
        if not skip_manifests:
            manifest_plan["editorial_works"] = upsert_work_manifest(
                editorial_manifest,
                work_key=work_key,
                rel_file=out_rel_portable,
                catalogue=catalogue,
                printed_from=printed_from,
                printed_to=printed_to,
                staff_roles=staff_roles,
                consulted_sources=consulted_sources,
                primary_canvas_prefix=primary_canvas_prefix,
                explicit_status=explicit_status,
                dry_run=True,
            )
            manifest_plan["works"] = upsert_work_manifest(
                works_manifest,
                work_key=work_key,
                rel_file=out_rel_portable,
                catalogue=catalogue,
                printed_from=printed_from,
                printed_to=printed_to,
                staff_roles=staff_roles,
                consulted_sources=consulted_sources,
                primary_canvas_prefix=primary_canvas_prefix,
                explicit_status=explicit_status,
                dry_run=True,
            )
            manifest_plan["build_site"] = upsert_build_site_works(
                build_site_path,
                work_key=work_key,
                work_id=work_id,
                label=label,
                composer=composer,
                title=title,
                catalogue=catalogue,
                printed_from=printed_from,
                printed_to=printed_to,
                staff_roles=staff_roles,
                dry_run=True,
            )
        result["steps"] = {
            "position_gate": position_gate_report,
            "replay_gate": replay_gate,
            "page_rest_fix": "skip" if (skip_page_rest_fix or skip_assemble) else f"would polish {len(input_meis)} page MEI(s)",
            "assemble": "skip" if skip_assemble else f"would assemble {len(input_meis)} page(s) -> {out_rel_portable}",
            "work_rest_fix": "skip" if skip_work_rest_fix else f"would polish {out_rel_portable} and verify 0 SVG collisions",
            "work_gate": "skip" if skip_gate else "would run full work-mode deterministic gate",
            "manifests": "skip" if skip_manifests else manifest_plan,
            "refresh_reports": "skip" if skip_reports else "would run refresh_editorial_reports.py",
            "build_site": "skip" if skip_site else f"would rebuild {(site_out or (root / '_site'))}",
            "render_review": "would render Review Workbench v3 HTMLs" if render_review else "skip",
        }
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return result

    import assemble_work_mei
    import fix_rest_placements
    from ai_editorial_loop.gate import run_deterministic_gate

    with ExitStack() as stack:
        assembly_inputs = input_meis
        if not skip_assemble and not (skip_page_rest_fix and skip_replay_gate):
            staging_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="publish-pages-")))
            assembly_inputs = []
            verified_hashes = {
                unit["unit_id"]: unit["stage3_sha256"] for unit in replay_gate.get("units", [])
            }
            for page_mei in input_meis:
                data = page_mei.read_bytes()
                if not skip_replay_gate and sha256_bytes(data) != verified_hashes[page_mei.stem.removesuffix("_stage3")]:
                    raise ReplayMismatchError(f"Stage 3 input changed after the replay gate: {page_mei.name}")
                staged_mei = staging_dir / page_mei.name
                staged_mei.write_bytes(data)
                assembly_inputs.append(staged_mei)

        # 1. Stage 3 page-level rest placement polish + exact SVG collision verification.
        if not skip_page_rest_fix and not skip_assemble:
            page_reports = []
            for staged_mei in assembly_inputs:
                out_bytes, rep = fix_rest_placements.optimize_rest_placements(staged_mei)
                staged_mei.write_bytes(out_bytes)
                colls = count_exact_svg_rest_collisions(staged_mei)
                page_reports.append({
                    "file": staged_mei.name,
                    "rests": rep["total_rendered_rests"],
                    "ho_edits": rep["ho_edits"],
                    "loc_edits": rep["loc_edits"],
                    "exact_svg_collisions": len(colls),
                })
                if colls and not allow_rest_collisions:
                    raise RuntimeError(
                        f"Page MEI {staged_mei.name} has {len(colls)} exact SVG rest collision(s) after fix_rest_placements: {colls[:3]}"
                    )
            result["steps"]["page_rest_fix"] = page_reports

        # 2. Assemble publication-profile work MEI.
        if not skip_assemble:
            asm = assemble_work_mei.assemble_work(
                work_key=work_key,
                title=title,
                catalogue=catalogue,
                pages=pages,
                stage3_dir=stage3_dir or input_meis[0].parent,
                out_path=out_mei,
                input_meis=assembly_inputs,
                staffgrp_symbol=staffgrp_symbol,
                versus_headings=_parse_versus_headings(spec.get("versus_headings")),
                versus_meter_breaks=_parse_versus_meters(spec.get("versus_meter_breaks")),
                revision_note=revision_note,
            )
            result["steps"]["assemble"] = {
                "total_measures": asm["total_measures"],
                "editorial_annots": asm["editorial_annots"],
                "accid_ges": asm["accid_ges"],
            }

    # 3. Assembled work rest placement polish + exact SVG collision verification.
    if not skip_work_rest_fix:
        w_bytes, w_rep = fix_rest_placements.optimize_rest_placements(out_mei)
        _atomic_write_bytes(out_mei, w_bytes)
        w_colls = count_exact_svg_rest_collisions(w_bytes)
        result["steps"]["work_rest_fix"] = {
            "rests": w_rep["total_rendered_rests"],
            "ho_edits": w_rep["ho_edits"],
            "loc_edits": w_rep["loc_edits"],
            "outside_staff_after": w_rep["outside_staff_after"],
            "exact_svg_collisions": len(w_colls),
        }
        if w_colls and not allow_rest_collisions:
            raise RuntimeError(
                f"Assembled work MEI {out_mei.name} has {len(w_colls)} exact SVG rest collision(s): {w_colls[:5]}"
            )

    # 4. Work-mode deterministic gate.
    if not skip_gate:
        gate_rep = run_deterministic_gate(
            out_mei,
            staff_roles=staff_roles,
            schematron_cache_dir=None,
            page_mode=False,
            fix_accid_ges=False,
        )
        g_out = gate_json_out
        if g_out is None and stage3_dir is not None:
            g_out = stage3_dir / f"{work_key}_work_gate.json"
        if g_out is not None:
            _atomic_write_text(g_out, json.dumps(gate_rep, indent=2, ensure_ascii=False) + "\n")
        result["steps"]["work_gate"] = {
            "passed": gate_rep["passed"],
            "blocking_error_count": gate_rep["blocking_error_count"],
            "warning_count": gate_rep["warning_count"],
            "gate_json": str(g_out) if g_out is not None else None,
        }
        if not gate_rep["passed"]:
            raise RuntimeError(
                f"Work-mode deterministic gate FAILED for {out_mei.name} "
                f"({gate_rep['blocking_error_count']} blocking error(s)): {gate_rep['blocking_errors'][:3]}"
            )

    # 5. Upsert work manifests + scripts/build_site.py.
    if not skip_manifests:
        result["steps"]["manifests"] = {
            "editorial_works": upsert_work_manifest(
                editorial_manifest,
                work_key=work_key,
                rel_file=out_rel_portable,
                catalogue=catalogue,
                printed_from=printed_from,
                printed_to=printed_to,
                staff_roles=staff_roles,
                consulted_sources=consulted_sources,
                primary_canvas_prefix=primary_canvas_prefix,
                explicit_status=explicit_status,
                dry_run=False,
            ),
            "works": upsert_work_manifest(
                works_manifest,
                work_key=work_key,
                rel_file=out_rel_portable,
                catalogue=catalogue,
                printed_from=printed_from,
                printed_to=printed_to,
                staff_roles=staff_roles,
                consulted_sources=consulted_sources,
                primary_canvas_prefix=primary_canvas_prefix,
                explicit_status=explicit_status,
                dry_run=False,
            ),
            "build_site": upsert_build_site_works(
                build_site_path,
                work_key=work_key,
                work_id=work_id,
                label=label,
                composer=composer,
                title=title,
                catalogue=catalogue,
                printed_from=printed_from,
                printed_to=printed_to,
                staff_roles=staff_roles,
                dry_run=False,
            ),
        }

    env = dict(os.environ)
    env["LC_NUMERIC"] = "C"
    env.setdefault("MPLCONFIGDIR", str(root / ".venv" / ".mplconfig"))

    # 6. Refresh tracked editorial consistency CSVs and their report manifest.
    if not skip_reports:
        t_rep = time.monotonic()
        cmd = [sys.executable, str(root / "scripts" / "refresh_editorial_reports.py")]
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
        result["steps"]["refresh_reports"] = {
            "returncode": proc.returncode,
            "elapsed_s": round(time.monotonic() - t_rep, 2),
            "tail": proc.stdout.strip().splitlines()[-3:] if proc.stdout.strip() else [],
        }
        if proc.returncode != 0:
            raise RuntimeError(
                f"refresh_editorial_reports.py failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
            )

    # 7. Build static web viewer (_site).
    if not skip_site:
        target_site = (site_out or (root / "_site")).resolve()
        cmd = [sys.executable, str(build_site_path), str(target_site)]
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"build_site.py failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
        works_json = json.loads((target_site / "works.json").read_text(encoding="utf-8"))
        result["steps"]["build_site"] = {
            "site_out": str(target_site),
            "works_total": len(works_json.get("works", [])),
            "works_with_mei": sum(1 for w in works_json.get("works", []) if "mei" in w),
        }

    # 8. Optional Review Workbench v3 HTML rendering for every page of the assembled work.
    if render_review:
        review_dir = stage3_artifact_dir or (out_mei.parent / "review_html")
        review_dir.mkdir(parents=True, exist_ok=True)
        rendered_htmls = []
        for idx, page_no in enumerate(pages, start=1):
            out_html = review_dir / f"review_{work_key}_p{idx:02d}_{page_no:05d}.html"
            cmd = [
                sys.executable,
                str(root / "scripts" / "render_3pane_review.py"),
                "--work-mei", str(out_mei),
                "--work-page", str(idx),
                "--out", str(out_html),
            ]
            proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"render_3pane_review.py failed on page {idx} (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
                )
            rendered_htmls.append(str(out_html))
        result["steps"]["render_review"] = rendered_htmls

    result["elapsed_s"] = round(time.monotonic() - t0, 2)
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--spec-json", type=Path, default=None, help="JSON work spec file (CLI flags override JSON fields)")
    ap.add_argument("--work-key", default=None, help="Canonical work key (e.g. part2_01_fuga_contraria)")
    ap.add_argument("--work-id", default=None, help="Viewer work ID matching ^[a-z0-9_]+$ (e.g. part2_01)")
    ap.add_argument("--label", default=None, help="Viewer label (e.g. 'Part II, No. 1')")
    ap.add_argument("--composer", default=None, help="Composer name (default: 'Samuel Scheidt')")
    ap.add_argument("--title", default=None, help="Work title")
    ap.add_argument("--catalogue", default=None, help="SSWV catalogue ID (e.g. 'SSWV 127')")
    ap.add_argument("--pages", nargs="+", type=int, default=None, help="BSB image numbers (e.g. 109 110 111)")
    ap.add_argument("--stage3-dir", type=Path, default=None, help="Stage 3 directory containing *_stage3.mei")
    ap.add_argument("--input-mei", action="append", type=Path, default=None, help="Explicit Stage 3 MEI path(s)")
    ap.add_argument("--out", type=Path, default=None, help="Output assembled MEI path")
    ap.add_argument("--staff-roles", default=None, help="JSON dict of staff_n -> role")
    ap.add_argument("--staffgrp-symbol", default=None, choices=("brace", "bracket", "bracketsq", "line", "none"))
    ap.add_argument("--versus-heading", action="append", default=None, help="PAGE:LOCAL_M=Heading text")
    ap.add_argument("--versus-meter", action="append", default=None, help="PAGE:LOCAL_M=COUNT/UNIT[:SYM]")
    ap.add_argument("--revision-note", default=None, help="Custom <revisionDesc> change description")
    ap.add_argument("--editorial-status", default=None, help="Explicit editorial_status override")
    ap.add_argument("--root", type=Path, default=ROOT, help="Repository root (default: project root)")
    ap.add_argument("--site-out", type=Path, default=None, help="Target directory for build_site.py (default: <root>/_site)")
    ap.add_argument("--gate-json-out", type=Path, default=None, help="Path for work-mode gate JSON report")
    ap.add_argument("--dry-run", action="store_true", help="Validate spec/inputs/manifests without modifying files")
    ap.add_argument("--skip-page-rest-fix", action="store_true", help="Skip fix_rest_placements on Stage 3 page MEIs")
    ap.add_argument("--skip-assemble", action="store_true", help="Skip assemble_work_mei (use existing assembled MEI)")
    ap.add_argument("--skip-work-rest-fix", action="store_true", help="Skip fix_rest_placements on assembled work MEI")
    ap.add_argument("--skip-gate", action="store_true", help="Skip work-mode deterministic gate")
    ap.add_argument("--skip-manifests", action="store_true", help="Skip updating manifests and scripts/build_site.py")
    ap.add_argument("--skip-reports", action="store_true", help="Skip refresh_editorial_reports.py")
    ap.add_argument("--skip-site", action="store_true", help="Skip build_site.py")
    ap.add_argument("--render-review", action="store_true", help="Also render Review Workbench v3 HTML per assembled page")
    ap.add_argument("--allow-rest-collisions", action="store_true", help="Do not fail if exact SVG rest collisions remain")
    ap.add_argument("--position-decisions", type=Path, default=None, help="JSON recording human decisions for flagged/held bars")
    ap.add_argument("--allow-unresolved-position-flags", action="store_true", help="Do not block publication on unresolved position flags/holds")
    ap.add_argument("--stage2-dir", type=Path, help="Directory holding Stage 2 MEIs and receipts")
    ap.add_argument("--ledger", type=Path, help="Editorial ledger used to replay Stage 3 page edits")
    ap.add_argument("--expected-ledger-head", help="Require this SHA-256 head for the editorial ledger")
    ap.add_argument("--skip-replay-gate", action="store_true", help="Bypass Stage 3 replay verification")
    ap.add_argument("--allow-legacy-stage2-no-receipt", action="store_true", help="Replay even if a Stage 2 receipt is absent")
    ap.add_argument("--skip-position-gate", action="store_true", help="Skip checking Stage 2/3 position flags and holds")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    spec: dict[str, Any] = {}
    if args.spec_json is not None:
        spec.update(json.loads(args.spec_json.read_text(encoding="utf-8")))

    overrides = {
        "work_key": args.work_key,
        "work_id": args.work_id,
        "label": args.label,
        "composer": args.composer,
        "title": args.title,
        "catalogue": args.catalogue,
        "pages": args.pages,
        "stage3_dir": str(args.stage3_dir) if args.stage3_dir is not None else None,
        "stage2_dir": str(args.stage2_dir) if args.stage2_dir is not None else None,
        "input_meis": [str(p) for p in args.input_mei] if args.input_mei else None,
        "file": str(args.out) if args.out is not None else None,
        "staff_roles": json.loads(args.staff_roles) if args.staff_roles else None,
        "staffgrp_symbol": args.staffgrp_symbol,
        "versus_headings": args.versus_heading,
        "versus_meter_breaks": args.versus_meter,
        "revision_note": args.revision_note,
        "editorial_status": args.editorial_status,
    }
    for k, v in overrides.items():
        if v is not None:
            spec[k] = v

    res = publish_work(
        spec,
        root=args.root,
        dry_run=args.dry_run,
        skip_page_rest_fix=args.skip_page_rest_fix,
        skip_assemble=args.skip_assemble,
        skip_work_rest_fix=args.skip_work_rest_fix,
        skip_gate=args.skip_gate,
        skip_manifests=args.skip_manifests,
        skip_reports=args.skip_reports,
        skip_site=args.skip_site,
        render_review=args.render_review,
        allow_rest_collisions=args.allow_rest_collisions,
        position_decisions=args.position_decisions,
        allow_unresolved_position_flags=args.allow_unresolved_position_flags,
        skip_position_gate=args.skip_position_gate,
        ledger_path=args.ledger,
        expected_ledger_head=args.expected_ledger_head,
        skip_replay_gate=args.skip_replay_gate,
        require_stage2_receipts=not args.allow_legacy_stage2_no_receipt,
        site_out=args.site_out,
        gate_json_out=args.gate_json_out,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["steps"]["replay_gate"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
