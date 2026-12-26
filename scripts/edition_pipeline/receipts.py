"""Write and verify raw-byte stage receipts, with read-only legacy inspection."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from .exceptions import ReceiptError, ReceiptVerificationError
from .fingerprints import normalize_repo_path, sha256_file, sha256_json

REPO_ROOT = Path(__file__).resolve().parents[2]
STATUSES = {"verified", "completed_with_review", "incomplete", "failed"}
COMPLETED = {"verified", "completed_with_review"}
_HEX = re.compile(r"[0-9a-f]{64}")
_CONTEXT_KEYS = {"input_sha256", "prompt_sha256", "schema_sha256", "model", "workflow_version"}
_ROUND_FILES = {"input", "edits", "accepted_ops", "output", "gate", "summary", "bundles"}


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, *, durable: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(data)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
        os.replace(tmp, path)
        if durable:
            _sync_directory(path.parent)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_bytes(path, json_bytes(payload))


def _artifact(path: Path, root: Path) -> dict[str, str]:
    return {"path": normalize_repo_path(path, root), "sha256": sha256_file(root / path)}


def _build(stage: str, *, root: Path, status: str, artifacts: dict, **metadata) -> dict:
    if status not in STATUSES:
        raise ReceiptError(f"Invalid receipt status: {status!r}")
    try:
        body = {
            "schema_version": 1, "stage": stage, "status": status,
            "artifacts": {name: _artifact(Path(path), root) for name, path in artifacts.items()},
            **metadata,
        }
        return {**body, "receipt_sha256": sha256_json(body)}
    except (OSError, ValueError, TypeError) as exc:
        raise ReceiptError(f"Cannot build {stage} receipt: {exc}") from exc


def write_receipt(path: Path, receipt: dict) -> None:
    """Commit a receipt after all of its payloads have been finalized."""
    atomic_write_json(path, receipt)


def _require(condition, message: str) -> None:
    if not condition:
        raise ReceiptVerificationError(message)


def _read_json(path: Path):
    return json.loads(path.read_bytes())


def _verify(path: Path, stage: str, root: Path) -> tuple[dict, dict[str, Path]]:
    try:
        receipt = _read_json(path)
        digest = receipt.pop("receipt_sha256")
        _require(digest == sha256_json(receipt), f"Invalid receipt fingerprint: {path}")
        _require(type(receipt["schema_version"]) is int and receipt["schema_version"] == 1
                 and receipt["stage"] == stage and receipt["status"] in STATUSES,
                 f"Invalid {stage} receipt metadata: {path}")
        files = {}
        for name, artifact in receipt["artifacts"].items():
            value = artifact["path"]
            _require(value == normalize_repo_path(value, root), f"Noncanonical artifact path: {value}")
            live = root / value
            _require(sha256_file(live) == artifact["sha256"], f"Artifact hash mismatch: {value}")
            files[name] = live
        return {**receipt, "receipt_sha256": digest}, files
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ReceiptVerificationError(f"Invalid {stage} receipt {path}: {exc}") from exc


def build_stage0_receipt(*, unit_id: str, artifacts: dict, root: Path = REPO_ROOT, status="verified") -> dict:
    return _build("stage0", root=root, status=status, artifacts=artifacts, unit_id=unit_id)


def verify_stage0_receipt(path: Path, *, root: Path = REPO_ROOT) -> dict:
    receipt, files = _verify(path, "stage0", root)
    _require({"input", "annotations", "output", "manifest", "bundles"} <= files.keys(), "Missing Stage 0 payloads")
    return receipt


def build_stage2_round_receipt(
    *, unit_id: str, round_label: str, artifacts: dict, status: str, root: Path = REPO_ROOT,
    input_sha256: str, edits_sha256: str, accepted_ops_count: int, accepted_ops_sha256: str,
    output_sha256: str, gate_report_sha256: str,
) -> dict:
    return _build(
        "stage2_round", root=root, status=status, artifacts=artifacts, unit_id=unit_id, round_label=round_label,
        input_sha256=input_sha256, edits_sha256=edits_sha256, accepted_ops_count=accepted_ops_count,
        accepted_ops_sha256=accepted_ops_sha256, output_sha256=output_sha256, gate_report_sha256=gate_report_sha256,
    )


def verify_stage2_round_receipt(path: Path, *, root: Path = REPO_ROOT) -> dict:
    receipt, files = _verify(path, "stage2_round", root)
    try:
        _require(_ROUND_FILES <= files.keys(), f"Missing Stage 2 round payloads: {path}")
        summary = _read_json(files["summary"])
        for field in ("unit_id", "round_label", "accepted_ops_count", "accepted_ops_sha256",
                      "input_sha256", "edits_sha256", "output_sha256", "gate_report_sha256"):
            _require(summary[field] == receipt[field], f"Round receipt/summary mismatch for {field}: {path}")
        for field, role in (("input_sha256", "input"), ("edits_sha256", "edits"),
                            ("output_sha256", "output"), ("gate_report_sha256", "gate")):
            _require(receipt[field] == receipt["artifacts"][role]["sha256"], f"Round {role} hash mismatch: {path}")
        ops = _read_json(files["accepted_ops"])
        _require(isinstance(ops, list) and len(ops) == receipt["accepted_ops_count"]
                 and sha256_json(ops) == receipt["accepted_ops_sha256"]
                 and summary["ops_applied"] == len(ops), f"Invalid accepted ops: {path}")
        passed = _read_json(files["gate"])["passed"]
        _require(type(passed) is bool and passed is summary["gate_passed"] and
                 receipt["status"] == ("verified" if passed else "failed"), f"Round gate mismatch: {path}")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ReceiptVerificationError(f"Invalid round payloads for {path}: {exc}") from exc
    return receipt


def build_stage2_receipt(
    *, unit_id: str, artifacts: dict, rounds: list[Path], context: dict, status: str, root: Path = REPO_ROOT,
) -> dict:
    try:
        round_refs = [_artifact(path, root) for path in rounds]
    except OSError as exc:
        raise ReceiptError(f"Missing Stage 2 round receipt: {exc}") from exc
    return _build("stage2", root=root, status=status, artifacts=artifacts, unit_id=unit_id,
                  rounds=round_refs, **context)


def verify_stage2_receipt(
    path: Path,
    *,
    root: Path = REPO_ROOT,
    unit_id: str | None = None,
    expected_input_sha256: str | None = None,
    expected_prompt_sha256: str | None = None,
    expected_schema_sha256: str | None = None,
    expected_model: str | None = None,
    expected_workflow_version: str | None = None,
    expected_options_sha256: str | None = None,
    expected_stage0_mei: Path | None = None,
    require_completed: bool = True,
) -> dict:
    """Verify live payloads and every round in order. Raise on absent or inconsistent evidence."""
    path = Path(path)
    receipt, files = _verify(path, "stage2", root)
    try:
        stem = receipt["unit_id"]
        _require(isinstance(stem, str) and stem and Path(stem).name == stem and
                 path.name == f"{stem}_stage2_receipt.json" and (unit_id is None or unit_id == stem),
                 f"Wrong Stage 2 unit: {path}")
        _require(_CONTEXT_KEYS <= receipt.keys(), f"Missing Stage 2 context: {path}")
        for field, expected in {
            "input_sha256": expected_input_sha256, "prompt_sha256": expected_prompt_sha256,
            "schema_sha256": expected_schema_sha256, "model": expected_model,
            "workflow_version": expected_workflow_version, "options_sha256": expected_options_sha256,
        }.items():
            _require(expected is None or receipt.get(field) == expected, f"Stage 2 context mismatch for {field}: {path}")
        for field in ("input_sha256", "prompt_sha256", "schema_sha256"):
            _require(_HEX.fullmatch(receipt[field]), f"Invalid {field}: {path}")
        _require(all(isinstance(receipt[field], str) and receipt[field] for field in ("model", "workflow_version")),
                 f"Invalid Stage 2 workflow metadata: {path}")
        completed = receipt["status"] in COMPLETED
        _require(completed or not require_completed, f"Stage 2 unit is {receipt['status']}: {path}")
        _require({"input", "output", "report"} <= files.keys(), f"Missing Stage 2 payloads: {path}")
        _require(expected_stage0_mei is None or files["input"].resolve() == (root / expected_stage0_mei).resolve(),
                 f"Stage 0 input path mismatch: {path}")
        _require(receipt["input_sha256"] == receipt["artifacts"]["input"]["sha256"], f"Stage 0 input changed: {path}")
        suffix = "stage2" if completed else "stage2_incomplete"
        _require(files["output"].absolute() == (path.parent / f"{stem}_{suffix}.mei").absolute() and
                 files["report"].absolute() == (path.parent / f"{stem}_stage2_report.json").absolute(),
                 f"Stage 2 receipt points to the wrong output or report: {path}")
        report = _read_json(files["report"])
        reason = {"verified": "clean", "completed_with_review": "noop_stop",
                  "incomplete": "max_rounds", "failed": "page_blocking_error"}[receipt["status"]]
        _require(report["unit_id"] == stem and report["completed"] is completed and
                 report["stopped_reason"] == reason and report["converged"] is (reason == "clean") and
                 normalize_repo_path(report["final_mei"], root) == receipt["artifacts"]["output"]["path"],
                 f"Stage 2 report status or output mismatch: {path}")

        rounds = receipt["rounds"]
        _require(isinstance(rounds, list) and len(rounds) == report["rounds_executed"] == len(report["history"]),
                 f"Inconsistent Stage 2 round count: {path}")
        _require(rounds or not completed, f"Completed Stage 2 unit has no rounds: {path}")
        previous_output = receipt["input_sha256"]
        last_gate = None
        for index, (ref, summary) in enumerate(zip(rounds, report["history"]), start=1):
            label = f"iter{index}"
            round_path = path.parent / f"{stem}_{label}_receipt.json"
            _require(ref == _artifact(round_path.absolute(), root), f"Stage 2 round receipt changed: {round_path}")
            round_receipt = verify_stage2_round_receipt(round_path, root=root)
            _require(round_receipt["unit_id"] == stem and round_receipt["round_label"] == label and
                     round_receipt["input_sha256"] == previous_output, f"Broken Stage 2 round chain: {round_path}")
            artifacts = round_receipt["artifacts"]
            _require(_read_json(root / artifacts["summary"]["path"]) == summary, f"Stage 2 history changed: {round_path}")
            previous_output = round_receipt["output_sha256"]
            last_gate = artifacts["gate"]
        _require(receipt["artifacts"]["output"]["sha256"] == previous_output,
                 f"Stage 2 output differs from final round: {path}")
        if rounds:
            _require(report["final_summary"] == report["history"][-1] and last_gate == receipt["artifacts"].get("gate"),
                     f"Stage 2 final gate or summary mismatch: {path}")
        if completed:
            _require(report["final_summary"]["gate_passed"] is True, f"Stage 2 final gate failed: {path}")
        return receipt
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        raise ReceiptVerificationError(f"Invalid Stage 2 unit receipt {path}: {exc}") from exc


def build_stage3a_receipt(*, artifacts: dict, context: dict, root: Path = REPO_ROOT) -> dict:
    return _build("stage3a", root=root, status="verified", artifacts=artifacts, **context)


def verify_stage3a_receipt(path: Path, *, root: Path = REPO_ROOT) -> dict:
    receipt, files = _verify(path, "stage3a", root)
    if receipt.get("mode") == "blind":
        _require("readings" in files, "Missing Stage 3a blind readings")
    else:
        _require("findings" in files, "Missing Stage 3a findings")
    return receipt


def build_stage3b_receipt(*, artifacts: dict, context: dict, root: Path = REPO_ROOT) -> dict:
    return _build("stage3b", root=root, status="verified", artifacts=artifacts, **context)


def verify_stage3b_receipt(path: Path, *, root: Path = REPO_ROOT) -> dict:
    receipt, files = _verify(path, "stage3b", root)
    _require({"adjudications", "patch_plan"} <= files.keys(), "Missing Stage 3b payloads")
    return receipt


def build_finalization_receipt(
    *,
    root: Path,
    work_key: str,
    work_id: str,
    status: str,
    artifacts: dict,
    input_stage3_hashes: dict,
    spec_sha256: str,
    cross_page_ties_sha256: str | None = None,
    ledger_head_sha256: str | None = None,
    gate_summary: dict | None = None,
    rest_summary: dict | None = None,
    position_summary: dict | None = None,
    promoted_files: list | None = None,
    metadata: dict | None = None,
) -> dict:
    extra = dict(metadata or {})
    extra.update({
        "work_key": work_key,
        "work_id": work_id,
        "input_stage3_hashes": input_stage3_hashes,
        "spec_sha256": spec_sha256,
        "cross_page_ties_sha256": cross_page_ties_sha256,
        "ledger_head_sha256": ledger_head_sha256,
        "gate_summary": gate_summary,
        "rest_summary": rest_summary,
        "position_summary": position_summary,
        "promoted_files": list(promoted_files or []),
    })
    return _build("finalize", root=root, status=status, artifacts=artifacts, **extra)


def _directory_inventory(path: Path) -> list[dict[str, str]]:
    rows = []
    for child in sorted(path.rglob("*")):
        if child.is_symlink() or not child.is_file():
            continue
        rows.append({
            "path": child.relative_to(path).as_posix(),
            "sha256": sha256_file(child),
        })
    return rows


def verify_finalization_receipt(receipt_path: Path, *, root: Path = REPO_ROOT) -> dict:
    receipt, files = _verify(Path(receipt_path), "finalize", Path(root))
    _require(receipt.get("stage") == "finalize", f"Receipt stage is not finalize: {receipt_path}")
    _require(bool(files), f"Finalization receipt has no artifacts: {receipt_path}")
    directories = receipt.get("directory_artifacts") or {}
    _require(isinstance(directories, dict), f"Finalization receipt directory_artifacts must be an object: {receipt_path}")
    for name, artifact in directories.items():
        _require(isinstance(artifact, dict) and artifact.get("path"), f"Invalid directory artifact {name}")
        value = artifact["path"]
        _require(value == normalize_repo_path(value, root), f"Noncanonical directory artifact path: {value}")
        live = root / value
        _require(live.is_dir() and not live.is_symlink(), f"Missing directory artifact: {value}")
        expected = artifact.get("files")
        _require(isinstance(expected, list), f"Directory artifact {name} is missing a file inventory")
        actual = _directory_inventory(live)
        _require(actual == expected, f"Directory artifact inventory mismatch: {value}")
    return receipt


def inspect_legacy_stage2_unit(stage2_dir: Path, unit_id: str, *, root: Path = REPO_ROOT) -> dict:
    """Describe missing or inconsistent legacy records without accepting them as receipts."""
    gaps: list[dict] = []
    rounds = []
    result = {"unit_id": unit_id, "legacy_gaps": gaps, "rounds": rounds, "completed": False}
    stem = stage2_dir / unit_id
    receipt = stem.with_name(stem.name + "_stage2_receipt.json")
    report_path = stem.with_name(stem.name + "_stage2_report.json")
    output = stem.with_name(stem.name + "_stage2.mei")
    if receipt.exists():
        try:
            verify_stage2_receipt(receipt, root=root, unit_id=unit_id)
        except ReceiptVerificationError:
            gaps.append({"kind": "invalid_stage2_receipt"})
    else:
        gaps.append({"kind": "missing_stage2_receipt"})
    if not output.is_file():
        gaps.append({"kind": "missing_stage2_output"})
    if not report_path.is_file():
        gaps.append({"kind": "missing_stage2_report"})
        return result

    try:
        report = _read_json(report_path)
        history = report["history"]
        if not isinstance(history, list) or not history or report.get("rounds_executed", len(history)) != len(history):
            raise ValueError("Invalid history")
        final = report["final_summary"]
        if final != history[-1]:
            gaps.append({"kind": "stage2_final_summary_history_mismatch"})
        recorded_unit_id = report.get("unit_id") or report.get("bsb_stem")
        if recorded_unit_id != unit_id:
            gaps.append({"kind": "stage2_report_unit_mismatch"})
        result["completed"] = (
            final.get("gate_passed") is True
            and (report.get("converged") is True or report.get("completed") is True
                 or report.get("stopped_reason") == "noop_stop")
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        gaps.append({"kind": "invalid_stage2_report"})
        return result

    for index, historical in enumerate(history, start=1):
        label = f"iter{index}"
        base = stage2_dir / f"{unit_id}_{label}"
        files = {role: base.with_name(f"{base.name}_{role}.json") for role in ("summary", "edits", "gate")}
        files["output"] = base.with_suffix(".mei")
        rounds.append({"label": label, "artifacts": {role: path for role, path in files.items() if path.is_file()}})
        for role, path in files.items():
            if not path.is_file():
                gaps.append({"kind": f"missing_stage2_round_{role}", "round": label})
        try:
            if files["summary"].is_file():
                summary = _read_json(files["summary"])
                if summary["ops_applied"] != historical["ops_applied"]:
                    gaps.append({"kind": "stage2_summary_history_mismatch", "round": label,
                                 "summary_ops_applied": summary["ops_applied"],
                                 "history_ops_applied": historical["ops_applied"]})
                elif summary != historical:
                    gaps.append({"kind": "stage2_round_summary_history_mismatch", "round": label})
                rounds[-1]["ops_applied"] = summary["ops_applied"]
                for field, role in (("edits_sha256", "edits"), ("output_sha256", "output"),
                                    ("gate_report_sha256", "gate")):
                    if field in summary and files[role].is_file() and sha256_file(files[role]) != summary[field]:
                        gaps.append({"kind": "stage2_round_hash_mismatch", "round": label, "artifact": role})
                if files["gate"].is_file() and summary.get("gate_passed") != _read_json(files["gate"])["passed"]:
                    gaps.append({"kind": "stage2_round_gate_mismatch", "round": label})
            if files["edits"].is_file():
                edits = _read_json(files["edits"])
                rounds[-1]["proposed_ops_count"] = sum(
                    len(measure.get("ops", [])) for system in edits.values()
                    for measure in (system or {}).get("measures", [])
                )
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            gaps.append({"kind": "invalid_stage2_round_payload", "round": label})

    last_output = rounds[-1]["artifacts"].get("output")
    if output.is_file() and last_output and sha256_file(output) != sha256_file(last_output):
        gaps.append({"kind": "stage2_post_round_unrecorded_diff", "round": rounds[-1]["label"]})
    return result
