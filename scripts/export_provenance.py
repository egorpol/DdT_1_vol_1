#!/usr/bin/env python3
"""Export or verify the edition's compact, git-tracked provenance."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from edition_pipeline.audit_trail import export_corpus_provenance, verify_tracked_provenance_offline
from edition_pipeline.exceptions import EditionPipelineError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Override the validation/provenance directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-replay", action="store_true", help="Inspect Stage 3 replay against local run artifacts")
    mode.add_argument("--verify-offline", action="store_true", help="Verify tracked provenance without local run artifacts")
    args = parser.parse_args(argv)
    try:
        if args.verify_offline:
            result = verify_tracked_provenance_offline(out_dir=args.out)
        else:
            replay_options = {}
            if args.verify_replay:
                from edition_pipeline.replay import inspect_legacy_stage3_unit, verify_work_stage3_replay

                replay_options.update(inspect_stage3=inspect_legacy_stage3_unit, verify_replay=verify_work_stage3_replay)
            result = export_corpus_provenance(out_dir=args.out, **replay_options)
            result.pop("works")
            result.pop("artifacts")
    except (EditionPipelineError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
