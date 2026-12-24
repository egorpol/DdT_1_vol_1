#!/usr/bin/env python3
"""CLI wrapper to apply typed JSON patch operations / DSL replacements to an MEI file."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.patch_ops import PatchError, apply_patch_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mei", type=Path, help="Input MEI file")
    parser.add_argument("ops_json", type=Path, help="JSON file containing a list of ops or {'ops': [...]}")
    parser.add_argument("--out", type=Path, default=None, help="Output MEI path (default: overwrite input)")
    parser.add_argument("--no-regen-accid-ges", action="store_true", help="Skip automatic @accid.ges regeneration")
    parser.add_argument("--keep-ppq", action="store_true", help="Do not strip @ppq/@dur.ppq")
    parser.add_argument("--position-gate", action="store_true", help="Hold pitch edits unsupported by printed noteheads")
    parser.add_argument("--scan", type=Path, default=None, help="Optional BSB scan path for --position-gate")
    parser.add_argument("--zones", type=Path, default=None, help="Optional stage0_manifest/zones JSON for --position-gate")
    parser.add_argument("--unit", default=None, help="Optional unit_id in stage0_manifest.json (for split-page canons)")
    parser.add_argument("--holds-out", type=Path, default=None, help="Path to position_holds.json (default: next to output MEI)")
    parser.add_argument("--position-source", default="stage3", help="Source label for held pitch edits (default: stage3)")
    args = parser.parse_args(argv)

    raw = json.loads(args.ops_json.read_text(encoding="utf-8"))
    ops = raw["ops"] if isinstance(raw, dict) and "ops" in raw else raw
    if not isinstance(ops, list):
        parser.error("ops_json must be a JSON array or object with an 'ops' list.")

    zones_input = None
    if args.zones is not None:
        zraw = json.loads(args.zones.read_text(encoding="utf-8"))
        if isinstance(zraw, dict) and "pages" in zraw:
            import re
            mei_stem = re.sub(r"_(stage[023]|iter\d+)$", "", args.mei.stem)
            pages_list = zraw["pages"]
            rec = None
            if args.unit:
                rec = next((p for p in pages_list if p.get("unit_id") == args.unit or p.get("bsb_stem") == args.unit), None)
            if rec is None:
                # Match unit_id against the MEI stem first (required for split-page canons sharing one bsb_stem)
                rec = next((p for p in pages_list if p.get("unit_id") == mei_stem), None)
            if rec is None:
                stem = args.scan.stem if args.scan is not None else mei_stem
                rec = next((p for p in pages_list if p.get("bsb_stem") == stem), None)
            if rec is None:
                parser.error(f"Unit/stem {args.unit or mei_stem!r} not found in {args.zones}")
            zones_input = rec["zone_systems"]
        else:
            zones_input = zraw

    try:
        report = apply_patch_file(
            args.mei,
            ops,
            mei_out=args.out,
            strip_ppq=not args.keep_ppq,
            regen_accid_ges=not args.no_regen_accid_ges,
            position_gate=args.position_gate or args.scan is not None,
            position_scan=args.scan,
            position_zones=zones_input,
            position_holds_path=args.holds_out,
            position_source=args.position_source,
        )
    except (PatchError, ValueError) as exc:
        print(f"PATCH ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
