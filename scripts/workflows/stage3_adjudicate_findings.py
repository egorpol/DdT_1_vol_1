"""Stage 3b isolated zoomed-PNG visual adjudication workflow for Scheidt Tabulatura Nova.

Isolates all zoomed BSB facsimile and Verovio PNG inspection inside read-only adjudicator
agents so the coordinator never loads dozens of high-resolution PNGs into its main context.

Run via Antigravity `run_workflow` with Args:
  {
    "stage3_dir": "validation/runs/part2_01_fuga_contraria/stage3",
    "stage2_dir": "validation/runs/part2_01_fuga_contraria/stage2",
    "findings_json": "stage3_audit_findings.json",   # or list of JSON filenames/paths
    "work_context": "Part II No. 1: Fuga Contraria (SSWV 127)...",
    "out_filename": "stage3_adjudications.json",
    "batch_size": 8,
    "include_minor": true,
    "model": "inherit"
  }
"""
import json
import sys
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.fingerprints import sha256_file, sha256_json, sha256_text

from ai_editorial_loop.stage3_adjudication_common import (
    ADJUDICATION_SCHEMA,
    ADJUDICATOR_INSTRUCTIONS,
    aggregate_adjudications,
    build_adjudication_batches,
    build_adjudication_prompt,
    load_stage2_bundle_index,
    load_stage3_findings,
    stage3_findings_paths,
)

STAGE3_DIR = ROOT / args["stage3_dir"]
STAGE2_DIR = (ROOT / args["stage2_dir"]) if args.get("stage2_dir") else (STAGE3_DIR.parent / "stage2")
FINDINGS_JSON = args.get("findings_json", "stage3_audit_findings.json")
WORK_CONTEXT = str(args.get("work_context", "Samuel Scheidt, Tabulatura Nova (DdT 1, Vol. 1)"))
OUT_FILENAME = str(args.get("out_filename", "stage3_adjudications.json"))
BATCH_SIZE = int(args.get("batch_size", 8))
INCLUDE_MINOR = bool(args.get("include_minor", True))
MODEL = str(args.get("model", "inherit"))

(STAGE3_DIR / "stage3b_adjudication_receipt.json").unlink(missing_ok=True)
findings_paths = stage3_findings_paths(STAGE3_DIR, FINDINGS_JSON)
findings_hashes = {path: sha256_file(path) for path in findings_paths}
audit_slices = load_stage3_findings(STAGE3_DIR, FINDINGS_JSON)
bundle_index = load_stage2_bundle_index(STAGE2_DIR, STAGE3_DIR)
batches, total_findings = build_adjudication_batches(
    audit_slices,
    bundle_index,
    batch_size=BATCH_SIZE,
    include_minor=INCLUDE_MINOR,
)

prompts = [f"{ADJUDICATOR_INSTRUCTIONS}\n\n{build_adjudication_prompt(batch, WORK_CONTEXT)}" for batch in batches]
prompt_sha256 = sha256_json([sha256_text(prompt) for prompt in prompts])

if not batches:
    phase("Stage 3b Zoomed-PNG Adjudication (0 findings)")
    log("Zero Stage 3a findings to adjudicate; writing empty adjudication plan.")
    rollup = aggregate_adjudications(
        [],
        batches=[],
        total_input_findings=0,
        stage3_dir=STAGE3_DIR,
        out_filename=OUT_FILENAME,
        root=ROOT,
        findings_paths=findings_paths,
        model=MODEL,
        prompt_sha256=prompt_sha256,
    )
    print(json.dumps(rollup, indent=2, ensure_ascii=False))
else:
    phase(f"Stage 3b Isolated Zoomed-PNG Adjudication ({len(batches)} batch(es), {total_findings} finding(s))")
    log("Batches: " + ", ".join(f"{b['batch_id']} ({len(b['measures'])} bars)" for b in batches))

    async def adjudicate_batch(index: int) -> dict:
        batch = batches[index]
        return await agent(
            prompts[index],
            schema=ADJUDICATION_SCHEMA,
            role=f"Stage 3b Adjudicator ({batch['batch_id']})",
            model=MODEL,
        )

    batch_results = await parallel(list(range(len(batches))), adjudicate_batch)
    if any(sha256_file(path) != digest for path, digest in findings_hashes.items()):
        raise RuntimeError("Stage 3a findings changed during adjudication")
    rollup = aggregate_adjudications(
        batch_results,
        batches=batches,
        total_input_findings=total_findings,
        stage3_dir=STAGE3_DIR,
        out_filename=OUT_FILENAME,
        root=ROOT,
        findings_paths=findings_paths,
        model=MODEL,
        prompt_sha256=prompt_sha256,
    )
    log(
        f"Adjudication complete: {rollup['measure_groups_adjudicated']} measure(s) -> "
        f"{rollup['counts_by_verdict']} | escalations={len(rollup['escalations'])}"
    )
    print(json.dumps(rollup, indent=2, ensure_ascii=False))
