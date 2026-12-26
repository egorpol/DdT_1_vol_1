#!/usr/bin/env python3
"""Thin CLI for transactional work finalization."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.finalize import finalize_work  # noqa: E402
from edition_pipeline.work_spec import load_work_spec  # noqa: E402


class _CLIParseError(Exception):
    pass


class _JSONArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CLIParseError(message)


def _resolve_spec(value: str, root: Path) -> Path | dict[str, Any]:
    path = Path(value)
    if path.is_file():
        return path
    candidate = root / "validation" / "work_specs" / f"{value}.json"
    if candidate.is_file():
        return candidate
    if path.suffix == ".json":
        return path
    raise FileNotFoundError(f"Could not resolve work spec {value!r}")


def build_arg_parser() -> argparse.ArgumentParser:
    ap = _JSONArgumentParser(description=__doc__)
    ap.add_argument("work_spec_or_key", nargs="?", default=None)
    ap.add_argument("--spec", type=Path, default=None)
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--cross-page-ties", type=Path, default=None)
    ap.add_argument("--work-ops", type=Path, default=None)
    ap.add_argument("--receipt-out", type=Path, default=None)
    ap.add_argument("--update-docs", action="store_true")
    ap.add_argument("--skip-reports", action="store_true")
    ap.add_argument("--skip-site", action="store_true")
    ap.add_argument("--skip-review-status", action="store_true")
    ap.add_argument("--skip-provenance", action="store_true")
    ap.add_argument("--render-review", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pretty", action="store_true")
    ap.add_argument("--allow-rest-collisions", action="store_true")
    ap.add_argument("--allow-unresolved-position-flags", action="store_true")
    ap.add_argument("--skip-replay-gate", action="store_true")
    ap.add_argument("--skip-position-gate", action="store_true")
    ap.add_argument("--skip-assemble", action="store_true")
    ap.add_argument("--skip-gate", action="store_true")
    ap.add_argument("--skip-manifests", action="store_true")
    ap.add_argument("--site-out", type=Path, default=None)
    return ap


def _emit(payload: dict[str, Any], *, pretty: bool, ok: bool) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2 if pretty else None, separators=None if pretty else (",", ":"))
    print(text, file=sys.stdout if ok else sys.stderr)


def main(argv: list[str] | None = None) -> int:
    pretty = False
    try:
        args = build_arg_parser().parse_args(argv)
        pretty = bool(args.pretty)
    except _CLIParseError as exc:
        _emit({"ok": False, "error": str(exc)}, pretty=False, ok=False)
        return 2
    root = Path(args.root).resolve()
    spec_ref = args.spec or args.work_spec_or_key
    if spec_ref is None:
        _emit({"ok": False, "error": "Provide --spec or a work_spec_or_key"}, pretty=pretty, ok=False)
        return 2
    try:
        spec_path = _resolve_spec(str(spec_ref), root)
        cli_overrides: dict[str, Any] = {}
        if args.cross_page_ties is not None:
            cli_overrides["cross_page_ties_file"] = str(args.cross_page_ties)
        if args.work_ops is not None:
            cli_overrides["work_ops_file"] = str(args.work_ops)
        spec = load_work_spec(spec_path, root=root, overrides=cli_overrides or None)
        result = finalize_work(
            spec,
            root=root,
            dry_run=args.dry_run,
            skip_assemble=args.skip_assemble,
            skip_gate=args.skip_gate,
            skip_manifests=args.skip_manifests,
            skip_reports=args.skip_reports,
            skip_site=args.skip_site,
            render_review=args.render_review,
            allow_rest_collisions=args.allow_rest_collisions,
            allow_unresolved_position_flags=args.allow_unresolved_position_flags,
            skip_replay_gate=args.skip_replay_gate,
            skip_position_gate=args.skip_position_gate,
            site_out=args.site_out,
            update_review_status=False if args.skip_review_status else None,
            update_provenance=False if args.skip_provenance else None,
            update_docs=args.update_docs,
            receipt_out=args.receipt_out,
        )
        payload = {"ok": True, **{k: result[k] for k in ("dry_run", "work_key", "work_id", "output_mei", "steps") if k in result}}
        _emit(payload, pretty=pretty, ok=True)
        return 0
    except Exception as exc:
        _emit({"ok": False, "error": str(exc)}, pretty=pretty, ok=False)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
