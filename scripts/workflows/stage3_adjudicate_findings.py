"""Stage 3b isolated zoomed-PNG visual adjudication workflow for Scheidt Tabulatura Nova.

Isolates all zoomed BSB facsimile (and, in anchored mode, Verovio) PNG inspection inside
read-only adjudicator agents so the coordinator never loads dozens of high-resolution
PNGs into its main context.

Run via Antigravity `run_workflow` with Args:
  {
    "stage3_dir": "validation/runs/part2_01_fuga_contraria/stage3",
    "stage2_dir": "validation/runs/part2_01_fuga_contraria/stage2",
    "findings_json": "stage3_comparison_findings.json",
    "work_context": "Part II No. 1: Fuga Contraria (SSWV 127)...",
    "out_filename": "stage3_adjudications.json",
    "batch_size": 8,
    "include_minor": true,
    "mode": "blind_comparison",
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
    BLIND_ADJUDICATION_SCHEMA,
    BLIND_ADJUDICATOR_INSTRUCTIONS,
    aggregate_adjudications,
    build_adjudication_batches,
    build_adjudication_prompt,
    load_stage2_bundle_index,
    load_stage3_findings,
    select_stage3_findings_json,
    stage3_findings_paths,
)

STAGE3_DIR = ROOT / args["stage3_dir"]
STAGE2_DIR = (ROOT / args["stage2_dir"]) if args.get("stage2_dir") else (STAGE3_DIR.parent / "stage2")
MODE = args.get("mode")
FINDINGS_JSON = select_stage3_findings_json(
    STAGE3_DIR,
    mode=MODE,
    findings_json=args.get("findings_json"),
    root=ROOT,
)
WORK_CONTEXT = str(args.get("work_context", "Samuel Scheidt, Tabulatura Nova (DdT 1, Vol. 1)"))
OUT_FILENAME = str(args.get("out_filename", "stage3_adjudications.json"))
BATCH_SIZE = int(args.get("batch_size", 8))
INCLUDE_MINOR = bool(args.get("include_minor", True))
MODEL = str(args.get("model", "inherit"))
SEED = str(args.get("seed", "stage3b-default"))
ALLOW_PACKET_FALLBACK = bool(args.get("allow_packet_fallback", False))
STRICT_BUNDLES = bool(args.get("strict_bundles", True))

(STAGE3_DIR / "stage3b_adjudication_receipt.json").unlink(missing_ok=True)
findings_paths = stage3_findings_paths(STAGE3_DIR, FINDINGS_JSON)
findings_hashes = {path: sha256_file(path) for path in findings_paths}
audit_slices = load_stage3_findings(STAGE3_DIR, FINDINGS_JSON)
AUDITED_STEMS = {
    str(sl.get("bsb_stem") or sl.get("unit_id") or "")
    for sl in audit_slices
    if sl.get("bsb_stem") or sl.get("unit_id")
}
bundle_index = load_stage2_bundle_index(
    STAGE2_DIR, STAGE3_DIR, allow_packet_fallback=ALLOW_PACKET_FALLBACK,
)
batches, total_findings = build_adjudication_batches(
    audit_slices,
    bundle_index,
    batch_size=BATCH_SIZE,
    include_minor=INCLUDE_MINOR,
    seed=SEED,
    mode=MODE,
    strict_bundles=STRICT_BUNDLES,
)
blind = bool(batches and batches[0].get("mode") == "blind_comparison") or MODE == "blind_comparison"
SCHEMA = BLIND_ADJUDICATION_SCHEMA if blind else ADJUDICATION_SCHEMA
INSTRUCTIONS = BLIND_ADJUDICATOR_INSTRUCTIONS if blind else ADJUDICATOR_INSTRUCTIONS

prompts = [f"{INSTRUCTIONS}\n\n{build_adjudication_prompt(batch, WORK_CONTEXT)}" for batch in batches]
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
        audited_stems=AUDITED_STEMS,
    )
    print(json.dumps(rollup, indent=2, ensure_ascii=False))
else:
    phase(f"Stage 3b Isolated Zoomed-PNG Adjudication ({len(batches)} batch(es), {total_findings} finding(s))")
    log("Batches: " + ", ".join(f"{b['batch_id']} ({len(b['measures'])} bars)" for b in batches))

    async def adjudicate_batch(index: int) -> dict:
        batch = batches[index]
        return await agent(
            prompts[index],
            schema=SCHEMA,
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
        audited_stems=AUDITED_STEMS,
    )
    log(
        f"Adjudication complete: {rollup['measure_groups_adjudicated']} measure(s) -> "
        f"{rollup['counts_by_verdict']} | escalations={len(rollup['escalations'])}"
    )
    print(json.dumps(rollup, indent=2, ensure_ascii=False))
