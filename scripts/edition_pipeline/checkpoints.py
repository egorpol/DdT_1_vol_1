"""Pure-stdlib durable Stage 3a/3b checkpoints with fail-closed resume validation."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from edition_pipeline.fingerprints import sha256_json
from edition_pipeline.receipts import atomic_write_json

SCHEMA_VERSION = 1
_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def sanitize_checkpoint_key(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("Checkpoint key must be a string")
    key = raw.strip()
    if not key:
        raise ValueError("Checkpoint key must be non-empty")
    if "/" in key or "\\" in key or ".." in key or key in {".", ".."}:
        raise ValueError(f"Checkpoint key contains path traversal: {raw!r}")
    if not _KEY_RE.fullmatch(key):
        raise ValueError(f"Checkpoint key contains unsafe characters: {raw!r}")
    return key


def assert_unique_checkpoint_keys(keys: list[str]) -> None:
    seen: dict[str, str] = {}
    for raw in keys:
        key = sanitize_checkpoint_key(raw)
        if key in seen:
            raise ValueError(f"Checkpoint key collision: {seen[key]!r} and {raw!r} -> {key!r}")
        seen[key] = raw


def _reject_nonfinite(value: str) -> None:
    raise ValueError(f"non-finite JSON constant {value}")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _contains_nonfinite(value: Any) -> bool:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return True
    if isinstance(value, dict):
        return any(_contains_nonfinite(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_nonfinite(item) for item in value)
    return False


def _checkpoint_body(
    *,
    stage: str,
    key: str,
    fingerprint: dict[str, Any],
    result: dict[str, Any],
    telemetry: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "stage": stage,
        "key": key,
        "fingerprint": fingerprint,
        "result": result,
        "telemetry": telemetry,
    }


def write_stage_checkpoint(
    path: Path,
    *,
    stage: str,
    key: str,
    fingerprint: dict[str, Any],
    result: dict[str, Any],
    telemetry: dict[str, Any],
) -> dict[str, Any]:
    key = sanitize_checkpoint_key(key)
    if not isinstance(fingerprint, dict) or not isinstance(result, dict) or not isinstance(telemetry, dict):
        raise ValueError("Checkpoint fingerprint, result, and telemetry must be objects")
    body = _checkpoint_body(
        stage=stage, key=key, fingerprint=fingerprint, result=result, telemetry=telemetry,
    )
    doc = {**body, "checkpoint_sha256": sha256_json(body)}
    atomic_write_json(Path(path), doc)
    return doc


def load_valid_stage_checkpoint(
    path: Path,
    *,
    stage: str,
    key: str,
    expected_fingerprint: dict[str, Any],
    required_result_keys: set[str] | frozenset[str],
) -> tuple[dict[str, Any] | None, str | None]:
    path = Path(path)
    try:
        key = sanitize_checkpoint_key(key)
    except ValueError as exc:
        return None, str(exc)
    if path.is_symlink():
        return None, "checkpoint path is a symlink"
    if not path.is_file():
        return None, "checkpoint file missing"
    try:
        raw = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=_reject_nonfinite,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (OSError, ValueError, TypeError):
        return None, "checkpoint is not valid JSON"
    if not isinstance(raw, dict):
        return None, "checkpoint JSON is not an object"
    if _contains_nonfinite(raw):
        return None, "checkpoint contains non-finite numbers"
    digest = raw.get("checkpoint_sha256")
    body = {k: v for k, v in raw.items() if k != "checkpoint_sha256"}
    try:
        expected_digest = sha256_json(body)
    except (ValueError, TypeError):
        return None, "checkpoint body not canonical JSON"
    if not isinstance(digest, str) or digest != expected_digest:
        return None, "checkpoint_sha256 mismatch"
    if raw.get("schema_version") != SCHEMA_VERSION:
        return None, "schema_version mismatch"
    if raw.get("stage") != stage:
        return None, "stage mismatch"
    if raw.get("key") != key:
        return None, "key mismatch"
    fingerprint = raw.get("fingerprint")
    if fingerprint != expected_fingerprint:
        return None, "fingerprint drift"
    result = raw.get("result")
    if not isinstance(result, dict):
        return None, "result is not an object"
    missing = [name for name in required_result_keys if name not in result]
    if missing:
        return None, f"result missing keys: {missing}"
    telemetry = raw.get("telemetry")
    if not isinstance(telemetry, dict):
        return None, "telemetry is not an object"
    return raw, None


def checkpoint_path_for(checkpoint_dir: Path, key: str) -> Path:
    return Path(checkpoint_dir) / f"{sanitize_checkpoint_key(key)}.json"


def slice_checkpoint_key(stem: str, systems: list[int]) -> str:
    systems = [int(s) for s in systems]
    if not systems:
        raise ValueError("slice systems must be non-empty")
    contiguous = systems == list(range(systems[0], systems[-1] + 1))
    if contiguous:
        raw = f"{stem}_s{systems[0]}-{systems[-1]}"
    else:
        raw = f"{stem}_s{'_'.join(str(s) for s in systems)}"
    return sanitize_checkpoint_key(raw)
