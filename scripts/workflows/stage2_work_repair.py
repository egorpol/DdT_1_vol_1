"""Stage 2 whole-work closed-loop parallel vision repair workflow for Scheidt Tabulatura Nova.

Runs Stage 2 vision repair across all pages/units of a work in a single `run_workflow` call,
eliminating per-page coordinator turns while preserving full per-page persistence and resume.

Run via Antigravity `run_workflow` with Args:
  {
    "stage0_dir": "validation/runs/part2_01_fuga_contraria/stage0",
    "out_dir": "validation/runs/part2_01_fuga_contraria/stage2",
    "pages": [109, 110, 111, 112, 113, 114],   # optional; omit to process all stage2_ready manifest entries
    "units": [],                                # optional; explicit unit_ids for multi-unit pages (e.g. canons)
    "max_rounds": 3,
    "model": "inherit",
    "max_parallel_pages": 3,                    # <=0 runs all pages in one wave
    "resume": true,                             # skip units with a valid completed Stage 2 receipt
    "stage3_dir": "validation/runs/part2_01_fuga_contraria/stage3"  # optional; builds Stage 3 audit packets
  }
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.stage2_workflow_common import (
    STANDING_INSTRUCTIONS,
    SYSTEM_REPAIR_SCHEMA,
    build_retry_prompt,
    build_round1_prompt,
    compact_page_outcome,
    compute_next_round_systems,
    finalize_page_stage2,
    stage2_context_fingerprints,
    is_unit_already_converged,
    run_apply_and_gate,
    run_post_stage2_position_check,
    select_manifest_units,
)
from edition_pipeline.receipts import atomic_write_json
from edition_pipeline.telemetry import (
    aggregate_telemetry_records,
    build_child_call_record,
    compact_telemetry_summary,
    count_prompt_images,
    load_telemetry_file,
    read_agent_tokens,
    retry_token_delta,
    stage2_round_image_map,
    utc_now,
)
from edition_pipeline.telemetry import resumed_call_wrapper

PYTHON = str(ROOT / ".venv" / "bin" / "python")

STAGE0_DIR = ROOT / args["stage0_dir"]
OUT_DIR = ROOT / args["out_dir"]
PAGES = [int(p) for p in args.get("pages", [])] if args.get("pages") else None
UNITS = [str(u) for u in args.get("units", [])] if args.get("units") else None
MAX_ROUNDS = int(args.get("max_rounds", 3))
MODEL = str(args.get("model", "inherit"))
MODEL_REVISION = args.get("model_revision")
SOFT_LINT_CAP = int(args.get("soft_lint_max_verify_rounds", 0))
try:
    TOKENS_USED_FN = tokens_used
except NameError:
    TOKENS_USED_FN = None
try:
    PARENT_CONVERSATION_ID = CONVERSATION_ID
except NameError:
    PARENT_CONVERSATION_ID = None
try:
    PARENT_STEP_INDEX = STEP_INDEX
except NameError:
    PARENT_STEP_INDEX = None
WORKFLOW_T0 = time.monotonic()
RETRY_LOW_CONFIDENCE = bool(args.get("retry_low_confidence", True)) and not bool(args.get("no_retry_low_confidence", False))
MAX_PARALLEL_PAGES = int(args.get("max_parallel_pages", 3))
RESUME = bool(args.get("resume", True))
STAGE3_DIR = (ROOT / args["stage3_dir"]) if args.get("stage3_dir") else None

manifest_path = STAGE0_DIR / "stage0_manifest.json"
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
selected_units = select_manifest_units(
    manifest,
    pages=PAGES,
    units=UNITS,
    manifest_path=manifest_path,
)
OUT_DIR.mkdir(parents=True, exist_ok=True)


async def repair_single_unit(page_rec: dict) -> dict:
    page_num = int(page_rec["bsb_image_number"])
    bsb_stem = page_rec["bsb_stem"]
    unit_id = page_rec.get("unit_id")
    unit_stem = unit_id or bsb_stem

    stage0_mei = Path(page_rec["stage0_mei"])
    bundles_path = Path(page_rec["bundles_json"])
    context = stage2_context_fingerprints(
        stage0_mei, MODEL, root=ROOT, manifest_path=manifest_path, bundles_path=bundles_path,
        soft_lint_max_verify_rounds=SOFT_LINT_CAP,
        retry_low_confidence=RETRY_LOW_CONFIDENCE,
    )
    if RESUME:
        existing = is_unit_already_converged(
            OUT_DIR, unit_stem, root=ROOT, stage0_mei=stage0_mei, model=MODEL, expected_context=context,
            allow_legacy_without_receipt=bool(args.get("allow_legacy_without_receipt", False)),
        )
        if existing is not None:
            log(f"[{unit_stem}] Skipping — already converged in {OUT_DIR / (unit_stem + '_stage2_report.json')}")
            skipped = compact_page_outcome(existing, skipped=True)
            tel_path = OUT_DIR / f"{unit_stem}_stage2_telemetry.json"
            existing_tel = load_telemetry_file(tel_path)
            if existing_tel is not None:
                skipped["telemetry"] = compact_telemetry_summary(existing_tel)
                skipped["telemetry_json"] = str(tel_path)
                skipped["_telemetry_doc"] = existing_tel
            return skipped

    current_mei = stage0_mei
    bundles = json.loads(bundles_path.read_bytes())
    sys_agents = {
        b["system"]: agent(
            STANDING_INSTRUCTIONS,
            schema=SYSTEM_REPAIR_SCHEMA,
            role=f"Sys {b['system']} Vision Editor ({unit_stem})",
            model=MODEL,
        )
        for b in bundles
    }

    history = []
    active_systems = [b["system"] for b in bundles]
    current_bundles = {b["system"]: b for b in bundles}
    last_summary = None
    prior_summary_path = None
    noop_stopped_systems = set()
    child_calls = []
    local_phases = []
    last_known_tokens = {}
    last_known_stale = {}
    unit_t0 = time.monotonic()

    async def run_system_turn(system_no: int, prompt: str, round_label: str, retry: bool):
        handle = sys_agents[system_no]
        before = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
        started = utc_now()
        t0 = time.monotonic()
        status = "ok"
        try:
            result = await handle(prompt)
        except Exception:
            status = "error"
            raise
        finally:
            wall = time.monotonic() - t0
            after = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
            conversation_id = getattr(handle, "conversation_id", None)
            images = count_prompt_images(stage2_round_image_map(current_bundles[system_no], retry=retry))
            delta, nxt = retry_token_delta(
                after, before,
                last_known=last_known_tokens.get(system_no),
                retry_round=retry,
                baseline_stale=bool(last_known_stale.get(system_no)),
            )
            if after is None:
                last_known_stale[system_no] = True
            elif nxt is not None:
                last_known_tokens[system_no] = nxt
                last_known_stale[system_no] = False
            child_calls.append(build_child_call_record(
                stage="stage2",
                unit_id=unit_stem,
                scope_id=str(system_no),
                round_label=round_label,
                role=f"Sys {system_no} Vision Editor ({unit_stem})",
                model=MODEL,
                model_revision=MODEL_REVISION,
                conversation_id=conversation_id,
                parent_conversation_id=PARENT_CONVERSATION_ID,
                parent_step_index=PARENT_STEP_INDEX,
                tokens=delta,
                image_count=images["image_count"],
                image_breakdown=images["image_breakdown"],
                wall_seconds=wall,
                started_utc=started,
                finished_utc=utc_now(),
                status=status,
            ))
        return result

    try:
        for round_num in range(1, MAX_ROUNDS + 1):
            round_label = f"iter{round_num}"
            log(f"[{unit_stem}] Round {round_num}: repairing {len(active_systems)} system(s): {active_systems}")

            if round_num == 1:
                results = await parallel(
                    active_systems,
                    lambda s, rl=round_label: run_system_turn(s, build_round1_prompt(current_bundles[s]), rl, False),
                )
            else:
                reasons_map = last_summary["retry_reasons"]
                results = await parallel(
                    active_systems,
                    lambda s, rl=round_label, rn=round_num, rm=reasons_map: run_system_turn(
                        s, build_retry_prompt(current_bundles[s], rm.get(str(s), []), rn), rl, True
                    ),
                )

            edits_by_sys = {str(s): res for s, res in zip(active_systems, results)}
            gate_t0 = time.monotonic()
            summary, summary_path = run_apply_and_gate(
                root=ROOT,
                python_bin=PYTHON,
                page_num=page_num,
                unit_stem=unit_stem,
                unit_arg=str(unit_id) if unit_id else None,
                stage0_dir=STAGE0_DIR,
                out_dir=OUT_DIR,
                base_mei=current_mei,
                edits_by_sys=edits_by_sys,
                round_label=round_label,
                prior_summary_path=prior_summary_path,
                soft_lint_max_verify_rounds=SOFT_LINT_CAP,
                retry_low_confidence=RETRY_LOW_CONFIDENCE,
            )
            local_phases.append({"name": "run_apply_and_gate", "unit_id": unit_stem, "round_label": round_label, "wall_seconds": time.monotonic() - gate_t0})
            prior_summary = last_summary
            history.append(summary)
            last_summary = summary
            prior_summary_path = summary_path

            next_active, newly_noop = compute_next_round_systems(
                summary,
                round_num=round_num,
                attempted_systems=active_systems,
                prior_summary=prior_summary,
            )
            noop_stopped_systems.update(newly_noop)

            log(
                f"[{unit_stem}] Round {round_num} gate: passed={summary['gate_passed']} "
                f"blocking={summary['blocking_error_count']} "
                f"suppressed={summary.get('suppressed_retry_warnings')} "
                f"retry={next_active} noop_stopped={newly_noop}"
            )

            current_mei = Path(summary["out_mei"])
            updated_bundles = json.loads(Path(summary["bundles_json"]).read_text(encoding="utf-8"))
            current_bundles = {b["system"]: b for b in updated_bundles}
            active_systems = next_active

            if not active_systems:
                break
        pos_t0 = time.monotonic()
        position_check = run_post_stage2_position_check(
            root=ROOT,
            python_bin=PYTHON,
            stage0_dir=STAGE0_DIR,
            out_dir=OUT_DIR,
            bsb_stem=bsb_stem,
            unit_stem=unit_stem,
            mei_path=current_mei,
        )
        local_phases.append({"name": "run_post_stage2_position_check", "unit_id": unit_stem, "wall_seconds": time.monotonic() - pos_t0})
        if position_check is not None:
            if position_check.get("error"):
                log(f"[{unit_stem}] Post-Stage-2 position check warning (advisory, continuing): {position_check['error']}")
            else:
                log(
                    f"[{unit_stem}] Post-Stage-2 position check (advisory, no retry): "
                    f"{position_check['flagged_measure_count']}/{position_check.get('total_measures', 0)} bar(s) flagged"
                )

        final_report = finalize_page_stage2(
            OUT_DIR,
            bsb_stem=bsb_stem,
            unit_stem=unit_stem,
            page_num=page_num,
            current_mei=current_mei,
            history=history,
            last_summary=last_summary,
            active_systems=active_systems,
            noop_stopped_systems=noop_stopped_systems,
            stage0_mei=stage0_mei, model=MODEL, root=ROOT, expected_context=context,
            position_check=position_check,
            telemetry=aggregate_telemetry_records(
                child_calls,
                local_phases=local_phases,
                workflow_wall_seconds=time.monotonic() - unit_t0,
                stage="stage2",
                metadata={"unit_id": unit_stem, "model": MODEL, "model_revision": MODEL_REVISION},
            ),
        )
        outcome = compact_page_outcome(final_report, skipped=False)
        outcome["_telemetry_doc"] = load_telemetry_file(OUT_DIR / f"{unit_stem}_stage2_telemetry.json")
        return outcome
    except Exception:
        atomic_write_json(
            OUT_DIR / f"{unit_stem}_stage2_attempts.json",
            aggregate_telemetry_records(
                child_calls,
                local_phases=local_phases,
                workflow_wall_seconds=time.monotonic() - unit_t0,
                stage="stage2",
                metadata={"unit_id": unit_stem, "model": MODEL, "model_revision": MODEL_REVISION, "status": "error"},
            ),
        )
        raise
    finally:
        # Release per-page vision agents promptly before the next wave begins.
        sys_agents.clear()


# Run pages/units in bounded concurrent waves so completed pages persist on disk even if a later wave errors.
wave_size = len(selected_units) if MAX_PARALLEL_PAGES <= 0 else max(1, MAX_PARALLEL_PAGES)
waves = [selected_units[i:i + wave_size] for i in range(0, len(selected_units), wave_size)]

outcomes = []
for wave_idx, wave in enumerate(waves, start=1):
    labels = [r.get("unit_id") or r["bsb_stem"] for r in wave]
    phase(f"Stage 2 Work Repair — Wave {wave_idx}/{len(waves)} ({', '.join(labels)})")
    wave_results = await parallel(wave, repair_single_unit)
    outcomes.extend(wave_results)

stage3_packets = []
stage3_wall = 0.0
if STAGE3_DIR is not None:
    phase("Build Stage 3 Audit Packets")
    pkt_t0 = time.monotonic()
    cmd = [
        PYTHON,
        str(ROOT / "scripts" / "build_stage3_audit_packet.py"),
        "--stage2-dir", str(OUT_DIR),
        "--stage3-dir", str(STAGE3_DIR),
    ]
    completed_ids = {outcome["unit_id"] for outcome in outcomes if outcome["completed"]}
    completed_units = [r for r in selected_units if (r.get("unit_id") or r["bsb_stem"]) in completed_ids]
    unit_ids = [r["unit_id"] for r in completed_units if r.get("unit_id")]
    page_nums = [str(int(r["bsb_image_number"])) for r in completed_units if not r.get("unit_id")]
    if page_nums:
        cmd.extend(["--pages", *page_nums])
    if unit_ids:
        cmd.extend(["--units", *unit_ids])
    if completed_units:
        env = dict(os.environ)
        env["LC_NUMERIC"] = "C"
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, env=env)
        if proc.returncode != 0:
            raise RuntimeError(f"build_stage3_audit_packet.py failed (rc={proc.returncode}):\n{proc.stderr}")
        stage3_packets = [line.removeprefix("Wrote ").strip() for line in proc.stdout.splitlines() if line.startswith("Wrote ")]
        log(f"Built {len(stage3_packets)} Stage 3 audit packet(s) in {STAGE3_DIR}")
    stage3_wall = time.monotonic() - pkt_t0


work_calls = []
work_local = []
if STAGE3_DIR is not None:
    work_local.append({"name": "build_stage3_audit_packet", "wall_seconds": stage3_wall})
for outcome in outcomes:
    tel = outcome.pop("_telemetry_doc", None)
    if not isinstance(tel, dict):
        tel_path = OUT_DIR / f"{outcome['unit_id']}_stage2_telemetry.json"
        tel = load_telemetry_file(tel_path)
    if not isinstance(tel, dict):
        continue
    work_local.extend(list(tel.get("local_phases") or []))
    for call in tel.get("calls") or []:
        if outcome.get("skipped"):
            work_calls.append(resumed_call_wrapper(call))
        else:
            work_calls.append(call)

work_telemetry = aggregate_telemetry_records(
    work_calls,
    local_phases=work_local,
    workflow_wall_seconds=time.monotonic() - WORKFLOW_T0,
    stage="stage2_work",
    metadata={
        "model": MODEL,
        "model_revision": MODEL_REVISION,
        "units": len(outcomes),
        "unit_ids": [str(o.get("unit_id")) for o in outcomes if o.get("unit_id")],
    },
)
work_telemetry_path = OUT_DIR / "stage2_work_telemetry.json"
atomic_write_json(work_telemetry_path, work_telemetry)

work_report = {
    "stage0_dir": str(STAGE0_DIR),
    "out_dir": str(OUT_DIR),
    "units_total": len(outcomes),
    "units_converged": sum(1 for o in outcomes if o["converged"]),
    "units_completed": sum(1 for o in outcomes if o.get("completed")),
    "units_skipped": sum(1 for o in outcomes if o["skipped"]),
    "total_rounds_executed": sum(int(o["rounds_executed"]) for o in outcomes if not o["skipped"]),
    "all_converged": all(o["converged"] for o in outcomes),
    "all_completed": all(o.get("completed") for o in outcomes),
    "stage3_packets": stage3_packets,
    "units": outcomes,
    "telemetry_json": str(work_telemetry_path),
    "telemetry": compact_telemetry_summary(work_telemetry),
}
work_report_path = OUT_DIR / "stage2_work_report.json"
work_report_path.write_text(json.dumps(work_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

print(json.dumps({
    "work_report": str(work_report_path),
    "telemetry_json": str(work_telemetry_path),
    "telemetry": compact_telemetry_summary(work_telemetry),
    "units_total": work_report["units_total"],
    "units_converged": work_report["units_converged"],
    "units_completed": work_report["units_completed"],
    "units_skipped": work_report["units_skipped"],
    "total_rounds_executed": work_report["total_rounds_executed"],
    "all_converged": work_report["all_converged"],
    "all_completed": work_report["all_completed"],
    "stage3_packets_count": len(stage3_packets),
    "units": [
        {
            "unit_id": o["unit_id"],
            "page": o["page"],
            "skipped": o["skipped"],
            "rounds": o["rounds_executed"],
            "converged": o["converged"],
            "completed": o.get("completed"),
            "stopped_reason": o["stopped_reason"],
            "blocking": o["blocking_errors"],
            "remaining_retry": o["remaining_retry_systems"],
        }
        for o in outcomes
    ],
}, indent=2))
