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
import asyncio
import inspect
import json
import sys
import time
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.checkpoints import (
    assert_unique_checkpoint_keys,
    checkpoint_path_for,
    load_valid_stage_checkpoint,
    sanitize_checkpoint_key,
    write_stage_checkpoint,
)
from edition_pipeline.fingerprints import normalize_repo_path, sha256_file, sha256_json, sha256_text
from edition_pipeline.receipts import atomic_write_json
from edition_pipeline.telemetry import (
    aggregate_telemetry_records,
    build_child_call_record,
    compact_telemetry_summary,
    count_prompt_images,
    extract_markdown_png_paths,
    read_agent_tokens,
    utc_now,
)

from ai_editorial_loop.stage3_adjudication_common import (
    ADJUDICATION_SCHEMA,
    ADJUDICATOR_INSTRUCTIONS,
    BLIND_ADJUDICATION_SCHEMA,
    BLIND_ADJUDICATOR_INSTRUCTIONS,
    aggregate_adjudications,
    build_adjudication_batches,
    build_adjudication_prompt,
    infer_stage3b_mode,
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
MODEL_REVISION = args.get("model_revision")
SEED = str(args.get("seed", "stage3b-default"))
ALLOW_PACKET_FALLBACK = bool(args.get("allow_packet_fallback", False))
STRICT_BUNDLES = bool(args.get("strict_bundles", True))
RESUME = bool(args.get("resume", True))
MAX_PARALLEL_BATCHES = int(args.get("max_parallel_batches", 0))
TELEMETRY_FILENAME = str(args.get("telemetry_filename", "stage3b_telemetry.json"))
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
try:
    BudgetExceeded
except NameError:
    class BudgetExceeded(Exception):
        pass

(STAGE3_DIR / "stage3b_adjudication_receipt.json").unlink(missing_ok=True)
findings_paths = stage3_findings_paths(STAGE3_DIR, FINDINGS_JSON)
findings_hashes = {path: sha256_file(path) for path in findings_paths}
if args.get("mode") is None:
    MODE = infer_stage3b_mode(STAGE3_DIR, findings_paths=findings_paths, explicit_mode=None, root=ROOT)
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
workflow_t0 = time.monotonic()
CHECKPOINT_DIR = STAGE3_DIR / str(args.get("checkpoint_dir") or "checkpoints/stage3b")
CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
FINDINGS_HASH_MAP = {normalize_repo_path(path, ROOT): digest for path, digest in findings_hashes.items()}
RESOLVED_MODE = "blind_comparison" if blind else "anchored"

BATCH_KEYS = [sanitize_checkpoint_key(str(batch["batch_id"])) for batch in batches]
if BATCH_KEYS:
    assert_unique_checkpoint_keys(BATCH_KEYS)

def _collect_batch_image_paths(batch: dict) -> list[str]:
    paths = []
    for item in batch.get("measures") or []:
        for key in ("facs_system_png", "verovio_system_png", "facs_measure_png", "verovio_measure_png"):
            if item.get(key):
                paths.append(str(item[key]))
        for nb in item.get("neighbor_crops") or []:
            if isinstance(nb, dict):
                for key in ("facs_measure_png", "verovio_measure_png"):
                    if nb.get(key):
                        paths.append(str(nb[key]))
            elif nb:
                paths.append(str(nb))
        edges = item.get("adjacent_page_edge")
        if isinstance(edges, dict):
            edges = [edges]
        for edge in edges or []:
            if isinstance(edge, dict):
                for key in ("facs_measure_png", "verovio_measure_png"):
                    if edge.get(key):
                        paths.append(str(edge[key]))
    return paths


def _image_hashes(paths: list[str]) -> dict:
    out = {}
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute():
            path = ROOT / raw
        norm = normalize_repo_path(path, ROOT)
        if path.is_file():
            out[norm] = sha256_file(path)
        else:
            out[norm] = {"missing": norm}
    return out


def validate_stage3b_result(result: dict, batch: dict) -> None:
    if not isinstance(result, dict):
        raise RuntimeError("Stage 3b child result is not an object")
    if result.get("batch_id") != batch.get("batch_id"):
        raise RuntimeError("Stage 3b result batch_id mismatch")
    if result.get("stem") != batch.get("stem"):
        raise RuntimeError("Stage 3b result stem mismatch")
    decisions = result.get("decisions")
    if not isinstance(decisions, list):
        raise RuntimeError("Stage 3b decisions must be a list")
    if any(not isinstance(item, dict) for item in decisions):
        raise RuntimeError("Stage 3b decisions contain a non-object entry")
    expected = [str(m.get("measure_id") or "") for m in (batch.get("measures") or [])]
    got = [str(d.get("measure_id") or "") for d in decisions]
    if sorted(got) != sorted(expected) or len(got) != len(set(got)):
        raise RuntimeError("Stage 3b decisions do not cover the exact expected measure_id set")


async def invoke_child(handle, prompt: str):
    if inspect.isawaitable(handle):
        return await handle
    if callable(handle):
        inner = handle(prompt)
        if inspect.isawaitable(inner):
            return await inner
        return inner
    raise TypeError("child agent handle is neither awaitable nor callable")


fingerprints = []
batch_image_hash_maps = []
for i, batch in enumerate(batches):
    hashes = _image_hashes(_collect_batch_image_paths(batch))
    batch_image_hash_maps.append(hashes)
    fp = {
        "mode": RESOLVED_MODE,
        "model": MODEL,
        "work_context": WORK_CONTEXT,
        "seed": SEED,
        "include_minor": INCLUDE_MINOR,
        "batch_size": BATCH_SIZE,
        "batch_id": batch["batch_id"],
        "stem": batch["stem"],
        "prompt_sha256": sha256_text(prompts[i]),
        "schema_sha256": sha256_json(SCHEMA),
        "batch_spec_sha256": sha256_json(batch),
        "findings_hashes": FINDINGS_HASH_MAP,
        "image_hashes": hashes,
    }
    if MODEL_REVISION is not None:
        fp["model_revision"] = MODEL_REVISION
    fingerprints.append(fp)

REQUIRED_RESULT_KEYS = set(SCHEMA["required"])
results_by_index: dict[int, dict] = {}
telemetry_by_index: dict[int, dict] = {}
pending_indices: list[int] = []
batches_resumed = 0
if RESUME:
    for i, key in enumerate(BATCH_KEYS):
        ckpt, reason = load_valid_stage_checkpoint(
            checkpoint_path_for(CHECKPOINT_DIR, key),
            stage="stage3b",
            key=key,
            expected_fingerprint=fingerprints[i],
            required_result_keys=REQUIRED_RESULT_KEYS,
        )
        if ckpt is not None:
            try:
                validate_stage3b_result(ckpt["result"], batches[i])
            except Exception as exc:
                log(f"Invalidated checkpoint {key}: {exc}")
                pending_indices.append(i)
                continue
            results_by_index[i] = ckpt["result"]
            original = ckpt["telemetry"]
            telemetry_by_index[i] = build_child_call_record(
                stage="stage3b",
                unit_id=key,
                scope_id=key,
                round_label="batch",
                role=original.get("role") or f"Stage 3b Adjudicator ({key})",
                model=original.get("model") or MODEL,
                model_revision=original.get("model_revision"),
                conversation_id=original.get("conversation_id"),
                parent_conversation_id=original.get("parent_conversation_id") or PARENT_CONVERSATION_ID,
                parent_step_index=original.get("parent_step_index") if original.get("parent_step_index") is not None else PARENT_STEP_INDEX,
                tokens={"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False},
                image_count=0,
                image_breakdown={},
                wall_seconds=0.0,
                started_utc=original.get("started_utc"),
                finished_utc=original.get("finished_utc"),
                status="resumed",
                resumed_from_checkpoint=True,
                original_telemetry=original,
            )
            batches_resumed += 1
            log(f"Resumed batch {key} from checkpoint")
        else:
            if reason and reason != "checkpoint file missing":
                log(f"Invalidated checkpoint {key}: {reason}")
            pending_indices.append(i)
else:
    pending_indices = list(range(len(batches)))
    if batches:
        log("resume=False; re-running every batch")

batches_executed = 0


def _batch_images(batch: dict) -> dict:
    image_map = {
        "facs_system": [],
        "verovio_system": [],
        "facs_measure": [],
        "verovio_measure": [],
        "neighbor_crops": [],
    }
    for item in batch.get("measures") or []:
        if item.get("facs_system_png"):
            image_map["facs_system"].append(item["facs_system_png"])
        if item.get("verovio_system_png"):
            image_map["verovio_system"].append(item["verovio_system_png"])
        if item.get("facs_measure_png"):
            image_map["facs_measure"].append(item["facs_measure_png"])
        if item.get("verovio_measure_png"):
            image_map["verovio_measure"].append(item["verovio_measure_png"])
        for nb in item.get("neighbor_crops") or []:
            if isinstance(nb, dict):
                for key in ("facs_measure_png", "verovio_measure_png"):
                    if nb.get(key):
                        image_map["neighbor_crops"].append(nb[key])
            elif nb:
                image_map["neighbor_crops"].append(nb)
        edges = item.get("adjacent_page_edge")
        if isinstance(edges, dict):
            edges = [edges]
        for edge in edges or []:
            if isinstance(edge, dict):
                for key in ("facs_measure_png", "verovio_measure_png"):
                    if edge.get(key):
                        image_map["neighbor_crops"].append(edge[key])
    return count_prompt_images(image_map)


async def adjudicate_batch(index: int) -> dict:
    batch = batches[index]
    handle = None
    started = utc_now()
    t0 = time.monotonic()
    before = None
    try:
        handle = agent(
            prompts[index],
            schema=SCHEMA,
            role=f"Stage 3b Adjudicator ({batch['batch_id']})",
            model=MODEL,
        )
        before = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
        result = await invoke_child(handle, prompts[index])
        validate_stage3b_result(result, batch)
        wall = time.monotonic() - t0
        after = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
        conversation_id = getattr(handle, "conversation_id", None)
        images = _batch_images(batch)
        if after is None:
            tokens = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False}
        elif before is None:
            tokens = after
        else:
            tokens = {
                "input_tokens": max(0, int(after.get("input_tokens") or 0) - int(before.get("input_tokens") or 0)),
                "cache_read_tokens": max(0, int(after.get("cache_read_tokens") or 0) - int(before.get("cache_read_tokens") or 0)),
                "output_tokens": max(0, int(after.get("output_tokens") or 0) - int(before.get("output_tokens") or 0)),
                "total_tokens": max(0, int(after.get("total_tokens") or 0) - int(before.get("total_tokens") or 0)),
                "tokens_recorded": bool(after.get("tokens_recorded")),
            }
        record = build_child_call_record(
            stage="stage3b",
            unit_id=BATCH_KEYS[index],
            scope_id=BATCH_KEYS[index],
            round_label="batch",
            role=f"Stage 3b Adjudicator ({batch['batch_id']})",
            model=MODEL,
            model_revision=MODEL_REVISION,
            conversation_id=conversation_id,
            parent_conversation_id=PARENT_CONVERSATION_ID,
            parent_step_index=PARENT_STEP_INDEX,
            tokens=tokens,
            image_count=images["image_count"],
            image_breakdown=images["image_breakdown"],
            wall_seconds=wall,
            started_utc=started,
            finished_utc=utc_now(),
            status="ok",
            agent_handle=handle,
        )
        write_stage_checkpoint(
            checkpoint_path_for(CHECKPOINT_DIR, BATCH_KEYS[index]),
            stage="stage3b",
            key=BATCH_KEYS[index],
            fingerprint=fingerprints[index],
            result=result,
            telemetry=record,
        )
        telemetry_by_index[index] = record
        return result
    except asyncio.CancelledError:
        raise
    except BudgetExceeded:
        raise
    except Exception as exc:
        wall = time.monotonic() - t0
        after = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
        images = _batch_images(batch)
        if after is None:
            tokens = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False}
        elif before is None:
            tokens = after
        else:
            tokens = {
                "input_tokens": max(0, int(after.get("input_tokens") or 0) - int(before.get("input_tokens") or 0)),
                "cache_read_tokens": max(0, int(after.get("cache_read_tokens") or 0) - int(before.get("cache_read_tokens") or 0)),
                "output_tokens": max(0, int(after.get("output_tokens") or 0) - int(before.get("output_tokens") or 0)),
                "total_tokens": max(0, int(after.get("total_tokens") or 0) - int(before.get("total_tokens") or 0)),
                "tokens_recorded": bool(after.get("tokens_recorded")),
            }
        record = build_child_call_record(
            stage="stage3b",
            unit_id=BATCH_KEYS[index],
            scope_id=BATCH_KEYS[index],
            round_label="batch",
            role=f"Stage 3b Adjudicator ({batch['batch_id']})",
            model=MODEL,
            model_revision=MODEL_REVISION,
            conversation_id=getattr(handle, "conversation_id", None),
            parent_conversation_id=PARENT_CONVERSATION_ID,
            parent_step_index=PARENT_STEP_INDEX,
            tokens=tokens,
            image_count=images["image_count"],
            image_breakdown=images["image_breakdown"],
            wall_seconds=wall,
            started_utc=started,
            finished_utc=utc_now(),
            status="error",
            agent_handle=handle,
        )
        telemetry_by_index[index] = record
        return {"_wave_error": str(exc), "_exc": exc, "_index": index}


if not batches:
    phase("Stage 3b Zoomed-PNG Adjudication (0 findings)")
    log("Zero Stage 3a findings to adjudicate; writing empty adjudication plan.")
    batch_results = []
else:
    phase(f"Stage 3b Isolated Zoomed-PNG Adjudication ({len(batches)} batch(es), {total_findings} finding(s))")
    log("Batches: " + ", ".join(f"{b['batch_id']} ({len(b['measures'])} bars)" for b in batches))
    wave_size = len(pending_indices) if MAX_PARALLEL_BATCHES <= 0 else max(1, MAX_PARALLEL_BATCHES)
    waves = [pending_indices[i:i + wave_size] for i in range(0, len(pending_indices), wave_size)] if pending_indices else []
    failed_attempts = []
    first_wave_error = None
    for wave in waves:
        wave_results = await parallel(wave, adjudicate_batch)
        for index, result in zip(wave, wave_results):
            if isinstance(result, dict) and "_wave_error" in result:
                failed_attempts.append({
                    "index": index,
                    "key": BATCH_KEYS[index],
                    "error": result["_wave_error"],
                    "telemetry": telemetry_by_index.get(index),
                })
                if first_wave_error is None:
                    first_wave_error = result.get("_exc") or RuntimeError(result["_wave_error"])
            else:
                results_by_index[index] = result
                batches_executed += 1
        if first_wave_error is not None:
            atomic_write_json(STAGE3_DIR / "stage3b_attempts.json", {
                "schema_version": 1,
                "stage": "stage3b",
                "failures": failed_attempts,
            })
            raise first_wave_error
    batch_results = [results_by_index[i] for i in range(len(batches))]

if any(sha256_file(path) != digest for path, digest in findings_hashes.items()):
    raise RuntimeError("Stage 3a findings changed during adjudication")
for i, batch in enumerate(batches):
    if _image_hashes(_collect_batch_image_paths(batch)) != batch_image_hash_maps[i]:
        raise RuntimeError(f"Stage 3b image hashes changed during adjudication for {BATCH_KEYS[i]}")

telemetry_path = STAGE3_DIR / TELEMETRY_FILENAME
telemetry_holder: dict = {}

def finalize_telemetry(elapsed: float) -> Path:
    tel = aggregate_telemetry_records(
        [telemetry_by_index[i] for i in range(len(batches))],
        local_phases=[{"name": "aggregate_adjudications", "wall_seconds": elapsed}],
        workflow_wall_seconds=time.monotonic() - workflow_t0,
        stage="stage3b",
        metadata={"mode": RESOLVED_MODE, "model": MODEL, "model_revision": MODEL_REVISION},
    )
    atomic_write_json(telemetry_path, tel)
    telemetry_holder["doc"] = tel
    return telemetry_path

rollup = aggregate_adjudications(
    batch_results,
    batches=batches,
    total_input_findings=total_findings if batches else 0,
    stage3_dir=STAGE3_DIR,
    out_filename=OUT_FILENAME,
    root=ROOT,
    findings_paths=findings_paths,
    model=MODEL,
    prompt_sha256=prompt_sha256,
    audited_stems=AUDITED_STEMS,
    telemetry_path=telemetry_path,
    finalize_telemetry=finalize_telemetry,
    mode=MODE or RESOLVED_MODE,
    expected_findings_hashes={str(path): digest for path, digest in findings_hashes.items()},
    expected_image_hashes={
        str(path): digest
        for image_map in batch_image_hash_maps
        for path, digest in image_map.items()
    },
)
telemetry_doc = telemetry_holder.get("doc") or json.loads(telemetry_path.read_text(encoding="utf-8"))
rollup["batches_resumed"] = batches_resumed
rollup["batches_executed"] = batches_executed
rollup["telemetry_json"] = str(telemetry_path)
rollup["telemetry"] = compact_telemetry_summary(telemetry_doc)
if batches:
    log(
        f"Adjudication complete: {rollup['measure_groups_adjudicated']} measure(s) -> "
        f"{rollup['counts_by_verdict']} | escalations={len(rollup['escalations'])}"
    )
print(json.dumps(rollup, indent=2, ensure_ascii=False))
