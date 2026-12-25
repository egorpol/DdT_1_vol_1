"""Append-only editorial records protected by flock and a SHA-256 chain."""
from __future__ import annotations

import fcntl
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .exceptions import LedgerError, LedgerIntegrityError
from .fingerprints import sha256_json
from .receipts import _sync_directory

LEDGER_FILENAME = "editorial_ledger.jsonl"
SCHEMA_VERSION = 1
_SHA = re.compile(r"[0-9a-f]{64}")
_FIELDS = {
    "schema_version", "seq", "entry_id", "prev_entry_sha256", "entry_sha256",
    "work_key", "unit_id", "target_scope", "stage", "classification", "author",
    "model_revision", "expected_input_sha256", "output_sha256", "ops", "measure_ids",
    "evidence", "validation_result", "supersedes", "recorded_utc",
}


def _validate_entry(entry: dict) -> None:
    if entry.keys() != _FIELDS or type(entry["schema_version"]) is not int or entry["schema_version"] != SCHEMA_VERSION:
        raise ValueError("Invalid ledger entry schema")
    for field in ("entry_id", "work_key", "unit_id", "stage", "classification", "author", "recorded_utc"):
        if not isinstance(entry[field], str) or not entry[field].strip():
            raise ValueError(f"Invalid ledger {field}")
    if entry["target_scope"] not in ("page", "work"):
        raise ValueError("Invalid ledger target_scope")
    if entry["model_revision"] is not None and not isinstance(entry["model_revision"], str):
        raise ValueError("Invalid ledger model_revision")
    for field in ("entry_sha256", "expected_input_sha256", "output_sha256"):
        if not isinstance(entry[field], str) or not _SHA.fullmatch(entry[field]):
            raise ValueError(f"Invalid ledger {field}")
    if not isinstance(entry["ops"], list) or not all(
        isinstance(op, dict) and isinstance(op.get("op"), str) and op["op"] for op in entry["ops"]
    ):
        raise ValueError("Invalid ledger ops")
    for field in ("measure_ids", "supersedes"):
        if not isinstance(entry[field], list) or not all(isinstance(value, str) and value for value in entry[field]):
            raise ValueError(f"Invalid ledger {field}")


def _unique_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate ledger key {key!r}")
        obj[key] = value
    return obj


def _read_stream(stream) -> list[dict]:
    stream.seek(0)
    entries = []
    ids = set()
    head = None
    for seq, line in enumerate(stream, start=1):
        try:
            if not line.endswith(b"\n"):
                raise ValueError("Unterminated ledger line")
            entry = json.loads(line, object_pairs_hook=_unique_pairs)
            _validate_entry(entry)
            if type(entry["seq"]) is not int or entry["seq"] != seq or entry["prev_entry_sha256"] != head:
                raise ValueError("Broken sequence or previous hash")
            if entry["entry_id"] in ids or not set(entry["supersedes"]) <= ids:
                raise ValueError("Duplicate entry id or unknown superseded entry")
            head = sha256_json({key: value for key, value in entry.items() if key != "entry_sha256"})
            if head != entry["entry_sha256"]:
                raise ValueError("Entry hash mismatch")
            ids.add(entry["entry_id"])
            entries.append(entry)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise LedgerIntegrityError(f"Invalid ledger line {seq}: {exc}") from exc
    return entries


def verify_ledger_chain(ledger_path: Path | str, *, expected_head_sha256: str | None = None) -> list[dict]:
    """Read the entire verified chain and optionally require its pinned head."""
    path = Path(ledger_path)
    try:
        stream = path.open("rb")
    except OSError as exc:
        raise LedgerIntegrityError(f"Cannot read ledger {path}: {exc}") from exc
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        entries = _read_stream(stream)
        head = entries[-1]["entry_sha256"] if entries else None
        if expected_head_sha256 is not None and head != expected_head_sha256:
            raise LedgerIntegrityError(f"Ledger head mismatch: expected {expected_head_sha256}, got {head}")
        return entries


def read_ledger(ledger_path: Path | str) -> list[dict]:
    return verify_ledger_chain(ledger_path)


def ledger_head_sha256(ledger_path: Path | str) -> str | None:
    entries = verify_ledger_chain(ledger_path)
    return entries[-1]["entry_sha256"] if entries else None


@contextmanager
def _lock_ledger_directory(path: Path):
    # Serialize writers during initial creation and while an MEI change is staged.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _append_locked(path: Path, fields: dict, *, replace_output=None) -> dict:
    existed = path.exists()
    with path.open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        entries = _read_stream(stream)
        offset = stream.tell()
        entry = {
            "entry_id": str(uuid4()), "model_revision": None, "measure_ids": [],
            "evidence": {}, "validation_result": None, "supersedes": [],
            "recorded_utc": datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            **fields,
            "schema_version": SCHEMA_VERSION,
            "seq": len(entries) + 1,
            "prev_entry_sha256": entries[-1]["entry_sha256"] if entries else None,
        }
        try:
            entry["entry_sha256"] = sha256_json(entry)
            _validate_entry(entry)
            ids = {e["entry_id"] for e in entries}
            if entry["entry_id"] in ids or not set(entry["supersedes"]) <= ids:
                raise ValueError("Duplicate entry id or unknown superseded entry")
            line = (json.dumps(entry, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        except (ValueError, TypeError) as exc:
            if not existed:
                path.unlink()
            raise LedgerError(f"Cannot append ledger entry: {exc}") from exc

        try:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
            if not existed:
                _sync_directory(path.parent)
            if replace_output is not None:
                replace_output()
        except BaseException:
            if existed:
                stream.truncate(offset)
                stream.flush()
                os.fsync(stream.fileno())
            else:
                path.unlink(missing_ok=True)
            raise
    return entry


def append_ledger_entry(ledger_path: Path | str, entry: dict | None = None, **fields) -> dict:
    """Append one record after verifying the existing chain under the write lock."""
    payload = {**(entry or {}), **fields}
    reserved = {"schema_version", "seq", "prev_entry_sha256", "entry_sha256"}
    if reserved.intersection(payload):
        raise LedgerError("Ledger sequence, schema and chain hashes are assigned on append")
    path = Path(ledger_path).resolve()
    with _lock_ledger_directory(path):
        return _append_locked(path, payload)
