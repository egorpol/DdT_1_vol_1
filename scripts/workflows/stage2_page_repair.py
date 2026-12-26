"""Stage 2 closed-loop parallel vision repair workflow for a single Scheidt Tabulatura Nova page.

Run via Antigravity `run_workflow` with Args:
  {
    "page": 25,
    "stage0_dir": "validation/runs/pilot_a/stage0",
    "out_dir": "validation/runs/pilot_a/stage2",
    "max_rounds": 3,
    "model": "inherit"
  }

Each zone-system runs in parallel as a read-only multimodal vision agent inspecting
both full-system crops and full-resolution per-measure BSB facsimile crops, returning
strictly schema-validated patch ops / compact Voice DSL. A deterministic Python step
validates, merges, reconciles cross-system ties, gates (RELAX NG, Schematron,
LC_NUMERIC=C Verovio, CAMAT consistency, @accid.ges, Scheidt musical_lint), re-renders
Verovio crops, ignores @metcon="false" duration warnings, caps octave_displacement and
same_staff_unison to 1 verify round, and stops retrying systems that return 0 ops on a
verify round without blocking errors.
"""
import json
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
    is_unit_already_converged,
    stage2_context_fingerprints,
    run_apply_and_gate,
    run_post_stage2_position_check,
    select_manifest_units,
)
from edition_pipeline.receipts import atomic_write_json
from edition_pipeline.telemetry import (
    aggregate_telemetry_records,
    build_child_call_record,
    count_prompt_images,
    read_agent_tokens,
    retry_token_delta,
    stage2_round_image_map,
    utc_now,
)

PYTHON = str(ROOT / ".venv" / "bin" / "python")

PAGE = args.get("page")
UNIT = args.get("unit")
STAGE0_DIR = ROOT / args.get("stage0_dir", "validation/runs/pilot_a/stage0")
OUT_DIR = ROOT / args.get("out_dir", "validation/runs/pilot_a/stage2")
MAX_ROUNDS = int(args.get("max_rounds", 3))
MODEL = str(args.get("model", "inherit"))
MODEL_REVISION = args.get("model_revision")
SOFT_LINT_CAP = int(args.get("soft_lint_max_verify_rounds", 0))
RETRY_LOW_CONFIDENCE = bool(args.get("retry_low_confidence", True)) and not bool(args.get("no_retry_low_confidence", False))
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

manifest_path = STAGE0_DIR / "stage0_manifest.json"
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
page_rec = select_manifest_units(
    manifest,
    page=PAGE if (PAGE is not None or UNIT is None) else None,
    unit=UNIT,
    manifest_path=manifest_path,
)[0] if (UNIT or PAGE is not None) else select_manifest_units(
    manifest, page=25, manifest_path=manifest_path
)[0]

PAGE = int(page_rec["bsb_image_number"])
OUT_DIR.mkdir(parents=True, exist_ok=True)
BSB_STEM = page_rec["bsb_stem"]
UNIT_STEM = page_rec.get("unit_id") or BSB_STEM
CURRENT_MEI = Path(page_rec["stage0_mei"])
BUNDLES_PATH = Path(page_rec["bundles_json"])

context = stage2_context_fingerprints(
    CURRENT_MEI, MODEL, root=ROOT, manifest_path=manifest_path, bundles_path=BUNDLES_PATH,
    soft_lint_max_verify_rounds=SOFT_LINT_CAP,
    retry_low_confidence=RETRY_LOW_CONFIDENCE,
)
existing = None
if args.get("resume", True):
    existing = is_unit_already_converged(
        OUT_DIR, UNIT_STEM, root=ROOT, stage0_mei=CURRENT_MEI, model=MODEL, expected_context=context,
        allow_legacy_without_receipt=bool(args.get("allow_legacy_without_receipt", False)),
    )
if existing is not None:
    print(json.dumps(compact_page_outcome(existing, skipped=True), indent=2))
else:
    # Create persistent per-system agents so retries keep full memory of inspecting the BSB scans.
    bundles = json.loads(BUNDLES_PATH.read_text(encoding="utf-8"))
    sys_agents = {
        b["system"]: agent(
            STANDING_INSTRUCTIONS,
            schema=SYSTEM_REPAIR_SCHEMA,
            role=f"Sys {b['system']} Vision Editor ({UNIT_STEM})",
            model=MODEL,
        )
        for b in bundles
    }

    history = []
    active_systems = [b["system"] for b in bundles]
    current_mei = CURRENT_MEI
    current_bundles = {b["system"]: b for b in bundles}
    last_summary = None
    prior_summary_path = None
    noop_stopped_systems = set()
    child_calls = []
    local_phases = []
    last_known_tokens = {}
    last_known_stale = {}
    workflow_t0 = time.monotonic()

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
                unit_id=UNIT_STEM,
                scope_id=str(system_no),
                round_label=round_label,
                role=f"Sys {system_no} Vision Editor ({UNIT_STEM})",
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
            phase(f"Stage 2 Round {round_num} ({len(active_systems)} system(s))")
            log(f"Launching parallel vision repair for systems: {active_systems}")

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
                page_num=PAGE,
                unit_stem=UNIT_STEM,
                unit_arg=str(UNIT) if UNIT else None,
                stage0_dir=STAGE0_DIR,
                out_dir=OUT_DIR,
                base_mei=current_mei,
                edits_by_sys=edits_by_sys,
                round_label=round_label,
                prior_summary_path=prior_summary_path,
                soft_lint_max_verify_rounds=SOFT_LINT_CAP,
                retry_low_confidence=RETRY_LOW_CONFIDENCE,
            )
            local_phases.append({"name": "run_apply_and_gate", "round_label": round_label, "wall_seconds": time.monotonic() - gate_t0})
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
                f"Round {round_num} gate: passed={summary['gate_passed']} "
                f"blocking={summary['blocking_error_count']} "
                f"camat_warn={summary['camat_warning_count']} "
                f"lint_warn={summary['musical_lint_warning_count']} "
                f"suppressed={summary.get('suppressed_retry_warnings')} "
                f"patch_errs={len(summary['patch_errors'])} "
                f"retry_systems={next_active} noop_stopped={newly_noop}"
            )

            current_mei = Path(summary["out_mei"])
            updated_bundles = json.loads(Path(summary["bundles_json"]).read_text(encoding="utf-8"))
            current_bundles = {b["system"]: b for b in updated_bundles}
            active_systems = next_active
            if not active_systems:
                if summary["gate_passed"]:
                    reason_tag = "via no-op stop" if noop_stopped_systems else "cleanly"
                    log(f"Converged {reason_tag} after Round {round_num}!")
                else:
                    log(f"Stopping after Round {round_num}: page-level blocking error(s) with no per-system retries.")
                break

        pos_t0 = time.monotonic()
        position_check = run_post_stage2_position_check(
            root=ROOT,
            python_bin=PYTHON,
            stage0_dir=STAGE0_DIR,
            out_dir=OUT_DIR,
            bsb_stem=BSB_STEM,
            unit_stem=UNIT_STEM,
            mei_path=current_mei,
        )
        local_phases.append({"name": "run_post_stage2_position_check", "wall_seconds": time.monotonic() - pos_t0})
        if position_check is not None:
            if position_check.get("error"):
                log(f"Post-Stage-2 position check warning (advisory, continuing): {position_check['error']}")
            else:
                log(
                    f"Post-Stage-2 position check (advisory, no retry): "
                    f"{position_check['flagged_measure_count']}/{position_check.get('total_measures', 0)} bar(s) flagged"
                )

        final_report = finalize_page_stage2(
            OUT_DIR,
            bsb_stem=BSB_STEM,
            unit_stem=UNIT_STEM,
            page_num=PAGE,
            current_mei=current_mei,
            history=history,
            last_summary=last_summary,
            active_systems=active_systems,
            noop_stopped_systems=noop_stopped_systems,
            stage0_mei=CURRENT_MEI, model=MODEL, root=ROOT, expected_context=context,
            position_check=position_check,
            telemetry=aggregate_telemetry_records(
                child_calls,
                local_phases=local_phases,
                workflow_wall_seconds=time.monotonic() - workflow_t0,
                stage="stage2",
                metadata={"unit_id": UNIT_STEM, "model": MODEL, "model_revision": MODEL_REVISION},
            ),
        )
        print(json.dumps(compact_page_outcome(final_report), indent=2))
    except Exception:
        atomic_write_json(
            OUT_DIR / f"{UNIT_STEM}_stage2_attempts.json",
            aggregate_telemetry_records(
                child_calls,
                local_phases=local_phases,
                workflow_wall_seconds=time.monotonic() - workflow_t0,
                stage="stage2",
                metadata={"unit_id": UNIT_STEM, "model": MODEL, "model_revision": MODEL_REVISION, "status": "error"},
            ),
        )
        raise
