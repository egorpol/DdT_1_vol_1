"""Pure-stdlib child-agent telemetry builders, deltas, counters, and rollups."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 1
TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "output_tokens", "total_tokens")
_PNG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+\.png)\)|`([^`]+\.png)`|(/[^\s`\"']+\.png)|([A-Za-z0-9_./-]+\.png)", re.I)
_IMAGE_CATEGORIES = (
    "facs_system",
    "verovio_system",
    "facs_measure",
    "verovio_measure",
    "neighbor_crops",
)
_PACKET_LABELS = (
    ("facs_system", re.compile(r"(?:facs_system_png|BSB Facsimile System PNG)\s*:\s*`?([^`\n]+\.png)`?", re.I)),
    ("verovio_system", re.compile(r"(?:verovio_system_png|Stage-2 Verovio System PNG)\s*:\s*`?([^`\n]+\.png)`?", re.I)),
    ("facs_measure", re.compile(r"(?:facs_measure_png|Zoomed BSB PNG)\s*:\s*`?([^`\n]+\.png)`?", re.I)),
    ("verovio_measure", re.compile(r"(?:verovio_measure_png|Zoomed Stage-2 Verovio PNG)\s*:\s*`?([^`\n]+\.png)`?", re.I)),
    ("neighbor_crops", re.compile(r"(?:neighbor_crops|adjacent_page_edge|Neighbor (?:facsimile|tie) crops)\s*:", re.I)),
)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or value is False:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def zero_token_breakdown() -> dict[str, int]:
    return {key: 0 for key in TOKEN_KEYS}


def token_breakdown(raw: dict[str, Any] | int | None) -> dict[str, int]:
    if isinstance(raw, dict):
        norm = normalize_token_usage(raw)
        return {key: int(norm[key]) for key in TOKEN_KEYS}
    if isinstance(raw, int):
        out = zero_token_breakdown()
        out["total_tokens"] = int(raw)
        return out
    return zero_token_breakdown()


def add_token_breakdowns(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
    return {key: int(left.get(key) or 0) + int(right.get(key) or 0) for key in TOKEN_KEYS}


def token_total(raw: dict[str, Any] | int | None) -> int:
    return int(token_breakdown(raw)["total_tokens"])


def normalize_token_usage(raw: dict | None) -> dict[str, Any]:
    """Normalize token counters and record whether real usage was captured."""
    recorded = isinstance(raw, dict)
    src = raw if recorded else {}
    input_tokens = _as_int(src.get("input_tokens"))
    cache_read_tokens = _as_int(src.get("cache_read_tokens") or src.get("cached_input_tokens"))
    output_tokens = _as_int(src.get("output_tokens"))
    if "total_tokens" in src and src.get("total_tokens") is not None:
        total_tokens = _as_int(src.get("total_tokens"))
    else:
        total_tokens = input_tokens + cache_read_tokens + output_tokens
    return {
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "tokens_recorded": recorded,
    }


def subtract_token_usage(after: dict | None, before: dict | None) -> dict[str, Any]:
    """Exact per-turn delta for cumulative ``tokens_used(agent_handle)`` counters."""
    after_n = normalize_token_usage(after)
    before_n = normalize_token_usage(before if before is not None else {})
    recorded = bool(after_n["tokens_recorded"])
    out: dict[str, Any] = {"tokens_recorded": recorded}
    for key in TOKEN_KEYS:
        out[key] = max(0, int(after_n[key]) - int(before_n[key]))
    if recorded and after_n["total_tokens"] == 0:
        out["total_tokens"] = out["input_tokens"] + out["cache_read_tokens"] + out["output_tokens"]
    return out


def read_agent_tokens(agent_handle: Any, *, tokens_used_fn: Callable | None = None) -> dict[str, Any] | None:
    """Safely read cumulative token usage for a child agent handle."""
    if tokens_used_fn is None or agent_handle is None:
        return None
    try:
        raw = tokens_used_fn(agent_handle)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    return normalize_token_usage(raw)


def _uncertain_retry_delta(after: dict | None) -> dict[str, Any]:
    delta = {**zero_token_breakdown(), "tokens_recorded": False, "delta_uncertain": True}
    if isinstance(after, dict):
        delta["unattributed_cumulative_tokens"] = token_breakdown(after)
    return delta


def retry_token_delta(
    after: dict | None,
    before: dict | None,
    *,
    last_known: dict | None = None,
    retry_round: bool = False,
    baseline_stale: bool = False,
) -> tuple[dict[str, Any], dict | None]:
    """Compute a per-turn delta, falling back to the last known cumulative baseline on retries."""
    if retry_round and (before is None) and (last_known is None or baseline_stale):
        return _uncertain_retry_delta(after), after if after is not None else last_known
    baseline = before
    if before is None and retry_round and last_known is not None and not baseline_stale:
        baseline = last_known
    if before is None and not retry_round:
        baseline = None
    if after is None and retry_round:
        return _uncertain_retry_delta(None), last_known
    delta = subtract_token_usage(after, baseline)
    delta["delta_uncertain"] = False
    next_known = after if after is not None else last_known
    return delta, next_known


def _category_for_path(path: str, hinted: str | None = None) -> str:
    if hinted in _IMAGE_CATEGORIES:
        return hinted
    lowered = path.replace("\\", "/").lower()
    name = Path(lowered).name
    if "neighbor" in lowered:
        return "neighbor_crops"
    if "verovio" in lowered and ("measure" in lowered or "_m" in name or "meas" in name):
        return "verovio_measure"
    if "verovio" in lowered:
        return "verovio_system"
    if "measure" in lowered or "zoom" in lowered:
        return "facs_measure"
    if "system" in lowered or "facs" in lowered:
        return "facs_system"
    return "other"


def _iter_image_entries(image_map_or_paths: Any) -> list[tuple[str, str | None]]:
    entries: list[tuple[str, str | None]] = []
    if image_map_or_paths is None:
        return entries
    if isinstance(image_map_or_paths, (str, Path)):
        entries.append((str(image_map_or_paths), None))
        return entries
    if isinstance(image_map_or_paths, dict):
        crops = image_map_or_paths.get("crops")
        if isinstance(crops, dict):
            for key, value in crops.items():
                if value:
                    entries.append((str(value), str(key).removesuffix("_png") if str(key).endswith("_png") else str(key)))
        for key, value in image_map_or_paths.items():
            if key == "crops":
                continue
            hint = str(key).removesuffix("_png") if str(key).endswith("_png") else str(key)
            if hint not in _IMAGE_CATEGORIES and key in _IMAGE_CATEGORIES:
                hint = str(key)
            if isinstance(value, (str, Path)) and str(value).lower().endswith(".png"):
                entries.append((str(value), hint if hint in _IMAGE_CATEGORIES or "png" in str(key) else None))
            elif isinstance(value, (list, tuple)):
                list_hint = hint if hint in _IMAGE_CATEGORIES else ("neighbor_crops" if "neighbor" in str(key) else None)
                for item in value:
                    if isinstance(item, dict):
                        for nested_key in ("facs_measure_png", "verovio_measure_png", "png", "path"):
                            if item.get(nested_key):
                                nested_hint = "neighbor_crops" if list_hint == "neighbor_crops" else nested_key.removesuffix("_png")
                                entries.append((str(item[nested_key]), nested_hint))
                    elif item:
                        entries.append((str(item), list_hint if list_hint in _IMAGE_CATEGORIES else None))
        measures = image_map_or_paths.get("measures")
        if isinstance(measures, list):
            for measure in measures:
                if not isinstance(measure, dict):
                    continue
                mc = measure.get("crops") if isinstance(measure.get("crops"), dict) else measure
                for nested_key, hint in (
                    ("facs_measure_png", "facs_measure"),
                    ("verovio_measure_png", "verovio_measure"),
                    ("facs_system_png", "facs_system"),
                    ("verovio_system_png", "verovio_system"),
                ):
                    if mc.get(nested_key):
                        entries.append((str(mc[nested_key]), hint))
                neighbors = measure.get("neighbor_crops") or mc.get("neighbor_crops")
                if isinstance(neighbors, list):
                    for nb in neighbors:
                        if isinstance(nb, dict):
                            for nested_key in ("facs_measure_png", "verovio_measure_png"):
                                if nb.get(nested_key):
                                    entries.append((str(nb[nested_key]), "neighbor_crops"))
                        elif nb:
                            entries.append((str(nb), "neighbor_crops"))
        return entries
    if isinstance(image_map_or_paths, (list, tuple, set)):
        for item in image_map_or_paths:
            entries.extend(_iter_image_entries(item))
    return entries


def count_prompt_images(image_map_or_paths: Any) -> dict[str, Any]:
    """Deduplicate image paths and count unique images overall and per category."""
    seen: dict[str, str] = {}
    breakdown: dict[str, int] = {}
    for path, hint in _iter_image_entries(image_map_or_paths):
        if not path:
            continue
        norm = os.path.normpath(str(path))
        if norm in seen:
            continue
        category = _category_for_path(norm, hint)
        seen[norm] = category
        breakdown[category] = breakdown.get(category, 0) + 1
    images = list(seen.keys())
    return {
        "image_count": len(images),
        "image_breakdown": breakdown,
        "images": images,
    }


def extract_markdown_png_paths(text: str) -> list[str]:
    """Extract unique PNG paths from Stage 3a audit packet markdown slices."""
    found: list[str] = []
    seen: set[str] = set()
    if not text:
        return found
    for match in _PNG_RE.finditer(text):
        path = next((group for group in match.groups() if group), None)
        if not path:
            continue
        path = path.strip().strip("\"'")
        if path not in seen:
            seen.add(path)
            found.append(path)
    return found


def extract_packet_image_map(slice_md: str) -> dict[str, list[str]]:
    """Parse explicit packet markdown labels into categorized unique PNG lists."""
    image_map: dict[str, list[str]] = {key: [] for key in _IMAGE_CATEGORIES}
    if not slice_md:
        return image_map
    seen: set[str] = set()
    for category, pattern in _PACKET_LABELS:
        if category == "neighbor_crops":
            continue
        for match in pattern.finditer(slice_md):
            path = match.group(1).strip().strip("\"'")
            if path and path not in seen:
                seen.add(path)
                image_map[category].append(path)
    neighbor_chunks = re.findall(
        r"(?:neighbor_crops|adjacent_page_edge|Neighbor (?:facsimile|tie) crops|Adjacent page[- ]edge)[^\n]*",
        slice_md,
        flags=re.I,
    )
    for chunk in neighbor_chunks:
        for path in extract_markdown_png_paths(chunk):
            if path not in seen:
                seen.add(path)
                image_map["neighbor_crops"].append(path)
        # JSON-ish neighbor dumps may span the rest of the line after the label.
    for match in re.finditer(r"neighbor_crops|adjacent_page_edge", slice_md, flags=re.I):
        window = slice_md[match.start(): match.start() + 2000]
        for path in extract_markdown_png_paths(window):
            if path not in seen:
                seen.add(path)
                image_map["neighbor_crops"].append(path)
    return image_map


def stage2_round_image_map(bundle: dict[str, Any], *, retry: bool = False) -> dict[str, Any]:
    """Build a categorized image map for one Stage 2 system bundle round."""
    crops = dict(bundle.get("crops") or {})
    payload: dict[str, Any] = {
        "facs_system_png": crops.get("facs_system_png"),
        "verovio_system_png": crops.get("verovio_system_png"),
        "measures": [],
    }
    for measure in bundle.get("measures") or []:
        mc = measure.get("crops") or {}
        item = {"facs_measure_png": mc.get("facs_measure_png")}
        if retry and mc.get("verovio_measure_png"):
            item["verovio_measure_png"] = mc.get("verovio_measure_png")
        payload["measures"].append(item)
    return payload


def build_child_call_record(
    *,
    stage: str,
    unit_id: str | None = None,
    scope_id: str | None = None,
    round_label: str | None = None,
    role: str | None = None,
    model: str | None = None,
    model_revision: str | None = None,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    parent_step_index: Any = None,
    tokens: dict[str, Any] | None = None,
    image_count: int | None = None,
    image_breakdown: dict[str, int] | None = None,
    wall_seconds: float | None = None,
    started_utc: str | None = None,
    finished_utc: str | None = None,
    status: str = "ok",
    resumed_from_checkpoint: bool = False,
    original_telemetry: dict[str, Any] | None = None,
    agent_handle: Any = None,
) -> dict[str, Any]:
    if conversation_id is None and agent_handle is not None:
        conversation_id = getattr(agent_handle, "conversation_id", None)
    token_doc = normalize_token_usage(tokens if tokens is not None else None)
    if tokens is None:
        token_doc["tokens_recorded"] = False
    elif isinstance(tokens, dict) and "tokens_recorded" in tokens:
        token_doc = {
            "input_tokens": _as_int(tokens.get("input_tokens")),
            "cache_read_tokens": _as_int(tokens.get("cache_read_tokens") or tokens.get("cached_input_tokens")),
            "output_tokens": _as_int(tokens.get("output_tokens")),
            "total_tokens": _as_int(tokens.get("total_tokens")),
            "tokens_recorded": bool(tokens.get("tokens_recorded")),
        }
        if tokens.get("delta_uncertain"):
            token_doc["delta_uncertain"] = True
        if isinstance(tokens.get("unattributed_cumulative_tokens"), dict):
            token_doc["unattributed_cumulative_tokens"] = token_breakdown(tokens.get("unattributed_cumulative_tokens"))
        if token_doc["total_tokens"] == 0:
            token_doc["total_tokens"] = (
                token_doc["input_tokens"] + token_doc["cache_read_tokens"] + token_doc["output_tokens"]
            )
    record = {
        "stage": stage,
        "unit_id": unit_id,
        "scope_id": scope_id,
        "round_label": round_label,
        "role": role,
        "model": model,
        "model_revision": model_revision,
        "conversation_id": conversation_id,
        "parent_conversation_id": parent_conversation_id,
        "parent_step_index": parent_step_index,
        "tokens": token_doc,
        "image_count": int(image_count or 0),
        "image_breakdown": dict(image_breakdown or {}),
        "wall_seconds": float(wall_seconds or 0.0),
        "started_utc": started_utc,
        "finished_utc": finished_utc,
        "status": status if status in {"ok", "resumed", "error"} else "error",
        "resumed_from_checkpoint": bool(resumed_from_checkpoint),
    }
    if original_telemetry is not None:
        record["original_telemetry"] = original_telemetry
    return record


def resumed_call_wrapper(original: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """Wrap a checkpointed call so fresh spend on resume is zero."""
    payload = {
        "stage": original.get("stage"),
        "unit_id": original.get("unit_id"),
        "scope_id": original.get("scope_id"),
        "round_label": original.get("round_label"),
        "role": original.get("role"),
        "model": original.get("model"),
        "model_revision": original.get("model_revision"),
        "conversation_id": original.get("conversation_id"),
        "parent_conversation_id": original.get("parent_conversation_id"),
        "parent_step_index": original.get("parent_step_index"),
        "tokens": {**zero_token_breakdown(), "tokens_recorded": False},
        "image_count": 0,
        "image_breakdown": {},
        "wall_seconds": 0.0,
        "started_utc": original.get("started_utc"),
        "finished_utc": original.get("finished_utc"),
        "status": "resumed",
        "resumed_from_checkpoint": True,
        "original_telemetry": original,
    }
    payload.update(overrides)
    payload["tokens"] = {**zero_token_breakdown(), "tokens_recorded": False}
    payload["image_count"] = 0
    payload["image_breakdown"] = {}
    payload["wall_seconds"] = 0.0
    payload["status"] = "resumed"
    payload["resumed_from_checkpoint"] = True
    payload["original_telemetry"] = original
    return payload


def _source_call(call: dict[str, Any]) -> dict[str, Any]:
    original = call.get("original_telemetry")
    if isinstance(original, dict) and (call.get("resumed_from_checkpoint") or call.get("status") == "resumed"):
        return original
    return call


def _call_conversation_id(call: dict[str, Any]) -> str | None:
    cid = call.get("conversation_id")
    if isinstance(cid, str) and cid:
        return cid
    original = call.get("original_telemetry")
    if isinstance(original, dict):
        ocid = original.get("conversation_id")
        if isinstance(ocid, str) and ocid:
            return ocid
    return None


def aggregate_telemetry_records(
    calls: list[dict[str, Any]],
    *,
    local_phases: list[dict[str, Any]] | None = None,
    workflow_wall_seconds: float | None = None,
    stage: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fresh_tokens = zero_token_breakdown()
    resumed_tokens = zero_token_breakdown()
    fresh_calls = 0
    resumed_calls = 0
    error_calls = 0
    fresh_images = 0
    resumed_images = 0
    image_breakdown: dict[str, int] = {}
    fresh_child_wall = 0.0
    resumed_child_wall = 0.0
    unrecorded_calls = 0
    models: list[str] = []
    revisions: list[str] = []
    conversation_ids: list[str] = []
    seen_models: set[str] = set()
    seen_revs: set[str] = set()
    seen_cids: set[str] = set()

    def _remember(src: dict[str, Any]) -> None:
        model = src.get("model")
        if isinstance(model, str) and model and model not in seen_models:
            seen_models.add(model)
            models.append(model)
        rev = src.get("model_revision")
        if isinstance(rev, str) and rev and rev not in seen_revs:
            seen_revs.add(rev)
            revisions.append(rev)
        cid = _call_conversation_id(src) or src.get("conversation_id")
        if isinstance(cid, str) and cid and cid not in seen_cids:
            seen_cids.add(cid)
            conversation_ids.append(cid)

    for call in calls:
        resumed = bool(call.get("resumed_from_checkpoint") or call.get("status") == "resumed")
        if call.get("status") == "error":
            error_calls += 1
        src = _source_call(call) if resumed else call
        _remember(src)
        breakdown_src = src.get("image_breakdown") or {}
        for category, count in breakdown_src.items():
            image_breakdown[str(category)] = image_breakdown.get(str(category), 0) + int(count or 0)
        tokens_src = src.get("tokens") if isinstance(src.get("tokens"), dict) else {}
        recorded = tokens_src.get("tokens_recorded")
        uncertain = bool(tokens_src.get("delta_uncertain") or src.get("delta_uncertain"))
        if recorded is False or uncertain:
            unrecorded_calls += 1
        if resumed:
            resumed_calls += 1
            if recorded is not False and not uncertain:
                resumed_tokens = add_token_breakdowns(resumed_tokens, token_breakdown(src.get("tokens")))
            resumed_images += int(src.get("image_count") or 0)
            resumed_child_wall += float(src.get("wall_seconds") or 0.0)
        else:
            fresh_calls += 1
            if recorded is not False and not uncertain:
                fresh_tokens = add_token_breakdowns(fresh_tokens, token_breakdown(call.get("tokens")))
            fresh_images += int(call.get("image_count") or 0)
            fresh_child_wall += float(call.get("wall_seconds") or 0.0)

    effective_tokens = add_token_breakdowns(fresh_tokens, resumed_tokens)
    effective_images = fresh_images + resumed_images
    effective_child_wall = fresh_child_wall + resumed_child_wall
    local_phases = list(local_phases or [])
    local_wall = sum(float(phase.get("wall_seconds") or 0.0) for phase in local_phases)
    doc = {
        "schema_version": SCHEMA_VERSION,
        "stage": stage,
        "fresh_tokens": fresh_tokens,
        "resumed_tokens": resumed_tokens,
        "effective_tokens": effective_tokens,
        "fresh_total_tokens": fresh_tokens["total_tokens"],
        "resumed_total_tokens": resumed_tokens["total_tokens"],
        "effective_total_tokens": effective_tokens["total_tokens"],
        "fresh_calls": fresh_calls,
        "resumed_calls": resumed_calls,
        "total_calls": fresh_calls + resumed_calls,
        "error_calls": error_calls,
        "unrecorded_calls": unrecorded_calls,
        "all_tokens_recorded": unrecorded_calls == 0,
        "fresh_images": fresh_images,
        "resumed_images": resumed_images,
        "effective_images": effective_images,
        "image_count": effective_images,
        "image_breakdown": image_breakdown,
        "fresh_child_wall_seconds_sum": fresh_child_wall,
        "resumed_child_wall_seconds_sum": resumed_child_wall,
        "effective_child_wall_seconds_sum": effective_child_wall,
        "child_wall_seconds_sum": effective_child_wall,
        "local_wall_seconds_sum": local_wall,
        "workflow_wall_seconds": workflow_wall_seconds,
        "models": models,
        "model_revisions": revisions,
        "conversation_ids": conversation_ids,
        "local_phases": local_phases,
        "calls": list(calls),
    }
    if metadata:
        doc["metadata"] = dict(metadata)
    return doc


def compact_telemetry_summary(doc: dict[str, Any] | None) -> dict[str, Any]:
    empty_tokens = zero_token_breakdown()
    if not isinstance(doc, dict):
        return {
            "schema_version": SCHEMA_VERSION,
            "fresh_tokens": dict(empty_tokens),
            "resumed_tokens": dict(empty_tokens),
            "effective_tokens": dict(empty_tokens),
            "fresh_total_tokens": 0,
            "resumed_total_tokens": 0,
            "effective_total_tokens": 0,
            "total_calls": 0,
            "unrecorded_calls": 0,
            "all_tokens_recorded": True,
            "image_count": 0,
            "child_wall_seconds_sum": 0.0,
            "local_wall_seconds_sum": 0.0,
            "models": [],
            "model_revisions": [],
        }
    fresh = token_breakdown(doc.get("fresh_tokens"))
    resumed = token_breakdown(doc.get("resumed_tokens"))
    effective = token_breakdown(doc.get("effective_tokens"))
    if effective["total_tokens"] == 0 and (fresh["total_tokens"] or resumed["total_tokens"]):
        effective = add_token_breakdowns(fresh, resumed)
    return {
        "schema_version": doc.get("schema_version", SCHEMA_VERSION),
        "stage": doc.get("stage"),
        "fresh_tokens": fresh,
        "resumed_tokens": resumed,
        "effective_tokens": effective,
        "fresh_total_tokens": int(doc.get("fresh_total_tokens") or fresh["total_tokens"]),
        "resumed_total_tokens": int(doc.get("resumed_total_tokens") or resumed["total_tokens"]),
        "effective_total_tokens": int(doc.get("effective_total_tokens") or effective["total_tokens"]),
        "fresh_calls": int(doc.get("fresh_calls") or 0),
        "resumed_calls": int(doc.get("resumed_calls") or 0),
        "total_calls": int(doc.get("total_calls") or 0),
        "error_calls": int(doc.get("error_calls") or 0),
        "unrecorded_calls": int(doc.get("unrecorded_calls") or 0),
        "all_tokens_recorded": bool(doc.get("all_tokens_recorded", int(doc.get("unrecorded_calls") or 0) == 0)),
        "image_count": int(doc.get("image_count") or doc.get("effective_images") or 0),
        "fresh_images": int(doc.get("fresh_images") or 0),
        "resumed_images": int(doc.get("resumed_images") or 0),
        "effective_images": int(doc.get("effective_images") or 0),
        "child_wall_seconds_sum": float(doc.get("child_wall_seconds_sum") or 0.0),
        "local_wall_seconds_sum": float(doc.get("local_wall_seconds_sum") or 0.0),
        "workflow_wall_seconds": doc.get("workflow_wall_seconds"),
        "models": list(doc.get("models") or []),
        "model_revisions": list(doc.get("model_revisions") or []),
        "conversation_ids": list(doc.get("conversation_ids") or []),
    }


def _default_cost_runner(conversation_id: str) -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            ["agy-delegate", "cost", "--session", conversation_id, "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _revision_from_cost(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    models = payload.get("models")
    if isinstance(models, list):
        names = [str(item) for item in models if isinstance(item, str) and item]
        if len(names) == 1:
            return names[0]
        if names:
            return ",".join(names)
    by_model = payload.get("by_model")
    if isinstance(by_model, list) and by_model and isinstance(by_model[0], dict):
        model = by_model[0].get("model")
        if isinstance(model, str) and model:
            return model
    for key in ("model_revision", "model", "revision", "model_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    nested = payload.get("session") if isinstance(payload.get("session"), dict) else None
    if nested:
        return _revision_from_cost(nested)
    return None


def _sha256_file(path: Path) -> str:
    from edition_pipeline.fingerprints import sha256_file
    return sha256_file(path)


def _sha256_bytes(data: bytes) -> str:
    from edition_pipeline.fingerprints import sha256_bytes
    return sha256_bytes(data)


def overlay_enriched_revisions(telemetry_path: Path, doc: dict[str, Any]) -> dict[str, Any]:
    sidecar = Path(telemetry_path).with_name(Path(telemetry_path).stem + ".enriched.json")
    if not sidecar.is_file() or sidecar.is_symlink():
        return doc
    overlay = load_telemetry_file(sidecar)
    if not isinstance(overlay, dict):
        return doc
    try:
        live = _sha256_file(Path(telemetry_path))
    except OSError:
        return doc
    if overlay.get("source_telemetry_sha256") != live:
        return doc
    by_cid = overlay.get("model_revisions_by_cid") if isinstance(overlay.get("model_revisions_by_cid"), dict) else {}
    updated = json.loads(json.dumps(doc))
    calls = updated.get("calls")
    if isinstance(calls, list):
        for call in calls:
            if not isinstance(call, dict):
                continue
            cid = _call_conversation_id(call)
            revision = by_cid.get(cid) if cid else None
            if isinstance(revision, str) and revision:
                call["model_revision"] = revision
                original = call.get("original_telemetry")
                if isinstance(original, dict) and not original.get("model_revision"):
                    original["model_revision"] = revision
    revisions = overlay.get("model_revisions")
    if isinstance(revisions, list):
        updated["model_revisions"] = [str(item) for item in revisions if item]
    updated["enrichment_sidecar"] = str(sidecar)
    return updated


def enrich_telemetry_model_revisions(
    telemetry_path: Path,
    *,
    out_path: Path | None = None,
    cost_runner: Callable | None = None,
) -> dict[str, Any]:
    """Write a sidecar overlay of resolved model revisions without mutating receipt-bound telemetry."""
    path = Path(telemetry_path)
    sidecar = Path(out_path) if out_path is not None else path.with_name(path.stem + ".enriched.json")
    if sidecar.is_symlink():
        raise ValueError(f"Enrichment sidecar must not be a symlink: {sidecar}")
    if sidecar.resolve() == path.resolve():
        raise ValueError("Enrichment out_path must not alias the receipt-bound telemetry file")
    raw_bytes = path.read_bytes()
    source_sha256 = _sha256_bytes(raw_bytes)
    data = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Telemetry file is not a JSON object: {path}")
    runner = cost_runner or _default_cost_runner
    updated = 0
    skipped = 0
    unresolved = 0
    by_cid: dict[str, str] = {}
    calls = data.get("calls")
    if not isinstance(calls, list):
        calls = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        existing = call.get("model_revision")
        original = call.get("original_telemetry") if isinstance(call.get("original_telemetry"), dict) else {}
        if not existing:
            existing = original.get("model_revision")
        cid = _call_conversation_id(call)
        if existing:
            skipped += 1
            if cid:
                by_cid[str(cid)] = str(existing)
            continue
        if not cid:
            unresolved += 1
            continue
        try:
            payload = runner(str(cid))
        except Exception:
            payload = None
        revision = _revision_from_cost(payload if isinstance(payload, dict) else None)
        if revision:
            by_cid[str(cid)] = revision
            updated += 1
        else:
            unresolved += 1
    revisions: list[str] = []
    seen: set[str] = set()
    for rev in list(by_cid.values()) + list(data.get("model_revisions") or []):
        if isinstance(rev, str) and rev and rev not in seen:
            seen.add(rev)
            revisions.append(rev)
    overlay = {
        "schema_version": SCHEMA_VERSION,
        "source_telemetry_path": str(path),
        "source_telemetry_sha256": source_sha256,
        "model_revisions_by_cid": by_cid,
        "model_revisions": revisions,
        "updated": updated,
        "unchanged": skipped,
        "unresolved": unresolved,
    }
    _atomic_write_json(sidecar, overlay)
    after = path.read_bytes()
    if after != raw_bytes:
        raise RuntimeError(f"Receipt-bound telemetry mutated during enrichment: {path}")
    return {
        "ok": True,
        "path": str(path),
        "sidecar": str(sidecar),
        "updated": updated,
        "unchanged": skipped,
        "unresolved": unresolved,
        "model_revisions": revisions,
        "telemetry": compact_telemetry_summary(overlay_enriched_revisions(path, data)),
    }


def _atomic_write_json(path: Path, payload: Any) -> None:
    try:
        from edition_pipeline.receipts import atomic_write_json
    except Exception:
        atomic_write_json = None  # type: ignore[assignment]
    if atomic_write_json is not None:
        atomic_write_json(path, payload)
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    data = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def load_telemetry_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def discover_telemetry_files(directory: Path) -> list[Path]:
    directory = Path(directory)
    if not directory.is_dir():
        return []
    names = []
    for path in sorted(directory.rglob("*telemetry*.json")):
        if not path.is_file() or path.is_symlink():
            continue
        name = path.name
        if name.endswith(".enriched.json") or name.endswith("_attempts.json") or "attempts" in name:
            continue
        names.append(path)
    return names


def _is_unit_stage2_telemetry(path: Path) -> bool:
    return path.name.endswith("_stage2_telemetry.json") and path.name != "stage2_work_telemetry.json"


def _work_unit_ids(doc: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    for key in ("unit_ids", "units"):
        raw = meta.get(key)
        if isinstance(raw, list):
            ids.update(str(item) for item in raw if item and not isinstance(item, int))
    if meta.get("unit_id"):
        ids.add(str(meta["unit_id"]))
    for call in doc.get("calls") or []:
        if isinstance(call, dict) and call.get("unit_id"):
            ids.add(str(call["unit_id"]))
            original = call.get("original_telemetry")
            if isinstance(original, dict) and original.get("unit_id"):
                ids.add(str(original["unit_id"]))
    return ids


def _unit_id_from_stage2_file(path: Path, doc: dict[str, Any]) -> str | None:
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    if meta.get("unit_id"):
        return str(meta["unit_id"])
    for call in doc.get("calls") or []:
        if isinstance(call, dict) and call.get("unit_id"):
            return str(call["unit_id"])
    name = path.name
    if name.endswith("_stage2_telemetry.json"):
        return name[: -len("_stage2_telemetry.json")]
    return None


def aggregate_directory_telemetry(directory: Path) -> dict[str, Any]:
    files = discover_telemetry_files(directory)
    docs = []
    for path in files:
        doc = load_telemetry_file(path)
        if doc and doc.get("schema_version") == SCHEMA_VERSION:
            docs.append((path, overlay_enriched_revisions(path, doc)))
    covered_by_dir: dict[Path, set[str]] = {}
    for path, doc in docs:
        if path.name == "stage2_work_telemetry.json":
            covered_by_dir.setdefault(path.parent, set()).update(_work_unit_ids(doc))
    work_docs = {path.parent: doc for path, doc in docs if path.name == "stage2_work_telemetry.json"}
    selected: list[tuple[Path, dict[str, Any]]] = []
    skipped_units: list[tuple[Path, dict[str, Any], str]] = []
    for path, doc in docs:
        if _is_unit_stage2_telemetry(path):
            covered = covered_by_dir.get(path.parent) or set()
            unit_id = _unit_id_from_stage2_file(path, doc)
            if unit_id and unit_id in covered:
                skipped_units.append((path, doc, unit_id))
                continue
        selected.append((path, doc))
    for unit_path, unit_doc, unit_id in skipped_units:
        work_doc = work_docs.get(unit_path.parent)
        if not isinstance(work_doc, dict):
            continue
        overlay = overlay_enriched_revisions(unit_path, unit_doc)
        by_cid = {}
        for call in overlay.get("calls") or []:
            if isinstance(call, dict) and call.get("model_revision") and call.get("conversation_id"):
                by_cid[str(call["conversation_id"])] = str(call["model_revision"])
        sidecar = unit_path.with_name(unit_path.stem + ".enriched.json")
        overlay_file = load_telemetry_file(sidecar) if sidecar.is_file() else None
        if isinstance(overlay_file, dict) and overlay_file.get("source_telemetry_sha256") == _sha256_file(unit_path):
            raw_map = overlay_file.get("model_revisions_by_cid")
            if isinstance(raw_map, dict):
                by_cid.update({str(k): str(v) for k, v in raw_map.items() if v})
        if not by_cid:
            continue
        for call in work_doc.get("calls") or []:
            if not isinstance(call, dict):
                continue
            call_unit = str(call.get("unit_id") or "")
            original = call.get("original_telemetry") if isinstance(call.get("original_telemetry"), dict) else {}
            if call_unit and call_unit != unit_id and str(original.get("unit_id") or "") != unit_id:
                continue
            cid = _call_conversation_id(call)
            revision = by_cid.get(str(cid)) if cid else None
            if revision:
                call["model_revision"] = revision
                if isinstance(original, dict) and original:
                    original["model_revision"] = revision
    if not selected:
        selected = docs
    calls: list[dict[str, Any]] = []
    local_phases: list[dict[str, Any]] = []
    workflow_wall = 0.0
    stages: list[str] = []
    for path, doc in selected:
        stages.append(str(doc.get("stage") or path.stem))
        calls.extend(list(doc.get("calls") or []))
        local_phases.extend(list(doc.get("local_phases") or []))
        if doc.get("workflow_wall_seconds") is not None:
            workflow_wall += float(doc.get("workflow_wall_seconds") or 0.0)
    stage_label = "+".join(dict.fromkeys(stages)) or "unknown"
    rolled = aggregate_telemetry_records(
        calls,
        local_phases=local_phases,
        workflow_wall_seconds=workflow_wall or None,
        stage=stage_label,
        metadata={"source_files": [str(path) for path, _doc in selected]},
    )
    return rolled
