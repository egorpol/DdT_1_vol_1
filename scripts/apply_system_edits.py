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
    args = parser.parse_args(argv)

    raw = json.loads(args.ops_json.read_text(encoding="utf-8"))
    ops = raw["ops"] if isinstance(raw, dict) and "ops" in raw else raw
    if not isinstance(ops, list):
        parser.error("ops_json must be a JSON array or object with an 'ops' list.")

    try:
        report = apply_patch_file(
            args.mei,
            ops,
            mei_out=args.out,
            strip_ppq=not args.keep_ppq,
            regen_accid_ges=not args.no_regen_accid_ges,
        )
    except (PatchError, ValueError) as exc:
        print(f"PATCH ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
