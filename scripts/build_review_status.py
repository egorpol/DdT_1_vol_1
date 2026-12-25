#!/usr/bin/env python3
"""Generate and verify tracked corpus review status from MEI topology + manifests."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.receipts import atomic_write_json
from edition_pipeline.review_status import (
    build_corpus_review_status,
    sync_mei_review_change,
    verify_corpus_review_status,
)


def _load_optional_json(path: Path | None) -> dict | None:
    if path is None or not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--write", action="store_true", help="Write validation/review_status.json")
    parser.add_argument("--verify-offline", action="store_true", help="Verify tracked review_status.json")
    parser.add_argument("--out", type=Path, default=None, help="Output path (default: validation/review_status.json)")
    parser.add_argument("--bundle", type=Path, default=None, help="Optional local review bundle overlay")
    parser.add_argument("--calibration-summary", type=Path, default=None)
    parser.add_argument("--position-receipts-dir", type=Path, default=None)
    parser.add_argument("--sync-header", action="store_true")
    parser.add_argument("--work", default=None, help="Work key for --sync-header")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--manifest", action="append", default=None, help="Manifest to refresh after header sync")
    parser.add_argument("--editorial-manifest", type=Path, default=None)
    parser.add_argument("--works-manifest", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    root = args.root.resolve()
    out = (args.out or (root / "validation" / "review_status.json")).resolve()
    editorial = args.editorial_manifest or (root / "validation" / "editorial-works.json")
    works_manifest = args.works_manifest or (root / "validation" / "works.json")

    calibration = _load_optional_json(args.calibration_summary)
    if calibration is None:
        auto = root / "validation" / "calibration_summary.json"
        calibration = _load_optional_json(auto)

    bundle = _load_optional_json(args.bundle)

    if args.sync_header:
        if not args.work:
            print("--sync-header requires --work", file=sys.stderr)
            return 2
        status = build_corpus_review_status(
            root,
            editorial_manifest=editorial,
            works_manifest=works_manifest,
            bundle=bundle,
            calibration_summary=calibration,
            position_receipts_dir=args.position_receipts_dir,
        )
        work = next(
            (
                item
                for item in status["works"]
                if item.get("work_key") == args.work or item.get("key") == args.work
            ),
            None,
        )
        if work is None:
            print(f"Unknown work {args.work}", file=sys.stderr)
            return 2
        mei_path = root / work["file"]
        manifests = [Path(p) for p in (args.manifest or [])]
        result = sync_mei_review_change(
            mei_path,
            work,
            calibration_summary=calibration,
            manifest_paths=manifests or None,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if args.verify_offline:
        report = verify_corpus_review_status(
            root,
            out,
            editorial_manifest=editorial,
            works_manifest=works_manifest,
            bundle=bundle,
            calibration_summary=calibration,
            position_receipts_dir=args.position_receipts_dir,
        )
        if not report["ok"]:
            for error in report["errors"]:
                print(error, file=sys.stderr)
            return 1
        rebuilt = report["rebuilt"]
        print(
            f"VERIFY_OK works={rebuilt['total_works']} pages={rebuilt['total_pages']} "
            f"systems={rebuilt['total_systems']} bars={rebuilt['total_bars']} "
            f"tiers={rebuilt['tiers']}"
        )
        return 0

    status = build_corpus_review_status(
        root,
        editorial_manifest=editorial,
        works_manifest=works_manifest,
        bundle=bundle,
        calibration_summary=calibration,
        position_receipts_dir=args.position_receipts_dir,
    )
    atomic_write_json(out, status)
    print(
        f"Wrote {out} works={status['total_works']} pages={status['total_pages']} "
        f"systems={status['total_systems']} bars={status['total_bars']} tiers={status['tiers']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
