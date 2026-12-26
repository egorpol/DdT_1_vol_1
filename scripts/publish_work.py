#!/usr/bin/env python3
"""Bundle post-Stage-3 work finalization into one deterministic, idempotent command.

Backward-compatible wrapper around ``edition_pipeline.finalize.finalize_work``.
JSON site catalogs are updated through ``validation/site-works.json``; the legacy
AST helper remains available for synthetic ``WORKS = [...]`` Python files.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.finalize import (  # noqa: E402
    DEFAULT_CANVAS_PREFIX,
    DEFAULT_STAFF_ROLES,
    KNOWN_ROLE_LABELS,
    count_exact_svg_rest_collisions,
    finalize_work,
    upsert_work_manifest,
)
from edition_pipeline.site_catalog import WORK_ID_RE, upsert_site_work  # noqa: E402
from edition_pipeline.work_spec import validate_work_spec  # noqa: E402


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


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


def _upsert_build_site_works_ast(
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
    """AST-guided idempotent upsert of a work entry into a synthetic WORKS = [...] list."""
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
    ast.parse(updated_source, filename=str(build_site_path))
    if not dry_run:
        _atomic_write_text(build_site_path, updated_source)
    return action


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
    """Upsert a viewer catalog entry. JSON catalogs are preferred; `.py` AST is legacy-only."""
    path = Path(build_site_path)
    if path.suffix == ".json":
        return upsert_site_work(
            path,
            work_key=work_key,
            work_id=work_id,
            label=label,
            composer=composer,
            title=title,
            catalogue=catalogue,
            printed_from=printed_from,
            printed_to=printed_to,
            staff_roles=staff_roles,
            dry_run=dry_run,
        )
    return _upsert_build_site_works_ast(
        path,
        work_key=work_key,
        work_id=work_id,
        label=label,
        composer=composer,
        title=title,
        catalogue=catalogue,
        printed_from=printed_from,
        printed_to=printed_to,
        staff_roles=staff_roles,
        dry_run=dry_run,
    )


def _validate_spec(spec: dict[str, Any], *, skip_assemble: bool) -> None:
    validate_work_spec(spec, skip_assemble=skip_assemble)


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
    update_review_status: bool = False,
    update_provenance: bool = False,
    update_docs: bool = False,
) -> dict[str, Any]:
    """Execute the bundled post-Stage-3 work finalization pipeline."""
    return finalize_work(
        spec,
        root=root,
        dry_run=dry_run,
        skip_page_rest_fix=skip_page_rest_fix,
        skip_assemble=skip_assemble,
        skip_work_rest_fix=skip_work_rest_fix,
        skip_gate=skip_gate,
        skip_manifests=skip_manifests,
        skip_reports=skip_reports,
        skip_site=skip_site,
        render_review=render_review,
        allow_rest_collisions=allow_rest_collisions,
        position_decisions=position_decisions,
        allow_unresolved_position_flags=allow_unresolved_position_flags,
        skip_position_gate=skip_position_gate,
        ledger_path=ledger_path,
        expected_ledger_head=expected_ledger_head,
        skip_replay_gate=skip_replay_gate,
        require_stage2_receipts=require_stage2_receipts,
        site_out=site_out,
        gate_json_out=gate_json_out,
        update_review_status=update_review_status,
        update_provenance=update_provenance,
        update_docs=update_docs,
        use_site_catalog=None,
    )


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
    ap.add_argument("--skip-manifests", action="store_true", help="Skip updating manifests and the site catalog")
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
    from edition_pipeline.work_spec import load_work_spec
    spec_source_in: Any = args.spec_json if args.spec_json is not None else {}
    spec = load_work_spec(
        spec_source_in,
        root=args.root,
        overrides=overrides,
        clear_printed_on_pages_override=True,
    )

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
