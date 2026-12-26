"""Apply editorial operations and reproduce Stage 3 from Stage 2 checkpoints."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from xml.parsers.expat import ExpatError

from ai_editorial_loop.locale_guard import ensure_c_locale

from .exceptions import LedgerError, LedgerIntegrityError, ReceiptVerificationError, ReplayMismatchError
from .fingerprints import canonicalize_mei_xml, diff_mei_elements, sha256_bytes
from .ledger import _append_locked, _lock_ledger_directory, verify_ledger_chain
from .receipts import REPO_ROOT, verify_stage2_receipt


def apply_and_record_ledger_ops(
    mei_in: Path,
    ops: list[dict],
    *,
    ledger_path: Path,
    work_key: str,
    unit_id: str,
    target_scope: str,
    stage: str,
    classification: str,
    author: str,
    mei_out: Path | None = None,
    model_revision: str | None = None,
    evidence=None,
    validation_result=None,
    supersedes: list[str] | None = None,
    strip_ppq: bool = True,
    regen_accid_ges: bool = True,
    **patch_options,
) -> dict:
    """Stage an edit and record only the ops applied to the committed MEI."""
    ensure_c_locale()
    from ai_editorial_loop import patch_ops
    from ai_editorial_loop.op_registry import OpValidationError, validate_ops

    try:
        validate_ops(ops, scope=target_scope)
    except OpValidationError as exc:
        raise LedgerError(str(exc)) from exc
    if "enforce_conservation" in patch_options and patch_options["enforce_conservation"] is not True:
        raise LedgerError("Ledger writes require strict conservation")

    mei_in = Path(mei_in)
    target = Path(mei_out or mei_in)
    ledger_path = Path(ledger_path).resolve()
    if ledger_path in {mei_in.resolve(), target.resolve()}:
        raise LedgerError("The ledger and MEI must be separate files")
    holds_path = Path(patch_options.pop("position_holds_path", None) or (target.parent / "position_holds.json"))
    if holds_path.resolve() in {mei_in.resolve(), target.resolve(), ledger_path}:
        raise LedgerError("Position holds require a separate file")

    with _lock_ledger_directory(ledger_path):
        before = mei_in.read_bytes()
        expected_hash = sha256_bytes(before)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".editorial-", dir=target.parent) as tmp:
            staged = Path(tmp) / target.name
            staged_holds = Path(tmp) / "holds.json"
            result = patch_ops.apply_patch_file(
                mei_in, ops, mei_out=staged, strip_ppq=strip_ppq, regen_accid_ges=regen_accid_ges,
                position_holds_path=staged_holds, **patch_options,
            )
            if mei_in.read_bytes() != before:
                raise LedgerError(f"MEI input changed while applying edits: {mei_in}")
            root = ET.fromstring(before)
            by_id, parents, _ = patch_ops._build_indexes(root)

            def measure_id(op):
                return patch_ops._op_target_measure_id(op, by_id, parents)

            def measure_ids_for(op):
                return patch_ops._op_target_measure_ids(op, by_id, parents)

            position = result.get("position_gate") or {}
            held = set(position.get("held_measure_ids", []))
            if position.get("decision") == "hold":
                accepted = []
            else:
                accepted = [op for op in ops if not (measure_ids_for(op) & held)]
            if len(accepted) != result["ops_applied"]:
                raise LedgerError("Accepted ops do not match the patch result")

            if ledger_path.exists():
                chain = verify_ledger_chain(ledger_path)
                previous = next((entry for entry in reversed(chain)
                                 if (entry["work_key"], entry["unit_id"], entry["target_scope"])
                                 == (work_key, unit_id, target_scope)), None)
                if previous is not None and previous["output_sha256"] != expected_hash:
                    raise LedgerIntegrityError(f"MEI input does not match the previous {target_scope} entry for {unit_id}")

            after = staged.read_bytes()
            # A fully held patch uses the original tree and still applies the serializer's
            # normalization. Check that the recorded accepted ops reproduce those bytes.
            if held:
                check = Path(tmp) / "replay.mei"
                patch_ops.apply_patch_file(mei_in, accepted, mei_out=check, strip_ppq=strip_ppq,
                                           regen_accid_ges=regen_accid_ges)
                if check.read_bytes() != after:
                    raise LedgerError("Accepted ops do not reproduce the position-gated patch")

            if target.is_file():
                staged.chmod(stat.S_IMODE(target.stat().st_mode))
            with staged.open("rb") as stream:
                os.fsync(stream.fileno())
            entry = _append_locked(ledger_path, {
                "work_key": work_key, "unit_id": unit_id, "target_scope": target_scope,
                "stage": stage, "classification": classification, "author": author,
                "model_revision": model_revision, "expected_input_sha256": expected_hash,
                "output_sha256": sha256_bytes(after), "ops": accepted,
                "measure_ids": sorted({mid for op in accepted for mid in measure_ids_for(op)}
                                     | {str(entry["measure_id"]) for entry in (result.get("log") or [])
                                        if isinstance(entry, dict) and entry.get("measure_id")}),
                "evidence": {} if evidence is None else evidence,
                "validation_result": {
                    "validation": validation_result,
                    "patch_options": {"strip_ppq": strip_ppq, "regen_accid_ges": regen_accid_ges},
                    "position_decision": position.get("decision"),
                },
                "supersedes": [] if supersedes is None else supersedes,
            }, replace_output=lambda: os.replace(staged, target))

            if staged_holds.is_file():
                from ai_editorial_loop.notehead_geometry import append_position_holds

                records = json.loads(staged_holds.read_bytes())["holds"]
                for record in records:
                    record["mei_out"] = str(target)
                append_position_holds(holds_path, records)
                position["holds_file"] = str(holds_path)
            result.update(output=str(target), ledger_entry=entry)
            return result


@contextmanager
def _scratch_mei():
    """MEI path for legacy libraries that read and rewrite their input through a file API."""
    if hasattr(os, "memfd_create") and Path("/proc/self/fd").is_dir():
        fd = os.memfd_create("edition-replay", os.MFD_CLOEXEC)
        proc_path = Path(f"/proc/self/fd/{fd}")
        try:
            proc_path.write_bytes(b"")
        except OSError:
            os.close(fd)
        else:
            try:
                class MemoryPath(type(Path())):
                    def resolve(self, strict=False):
                        # Consumers reopen this descriptor by name, including during accidental regeneration.
                        return self

                yield MemoryPath(str(proc_path))
            finally:
                os.close(fd)
            return
    with tempfile.TemporaryDirectory(prefix="edition-replay-") as tmp:
        yield Path(tmp) / "replay.mei"


def _patch_bytes(mei: bytes, ops: list[dict], **options) -> bytes:
    ensure_c_locale()
    from ai_editorial_loop.patch_ops import apply_patch_file

    with _scratch_mei() as staged:
        staged.write_bytes(mei)
        apply_patch_file(staged, ops, **options)
        return staged.read_bytes()


def _comparison(expected: bytes, actual: bytes) -> dict:
    if expected == actual:
        # Parse even when hashes agree so malformed MEI cannot pass Tier 2.
        canonicalize_mei_xml(expected)
        return {}
    return {tag: items for tag, items in diff_mei_elements(expected, actual).items() if items}


def replay_unit_from_stage2(
    stage2_mei: Path,
    stage3_mei: Path,
    *,
    work_key: str,
    unit_id: str | None = None,
    ledger_path: Path | None = None,
    expected_ledger_head: str | None = None,
    expected_stage2_sha256: str | None = None,
    _entries: list[dict] | None = None,
) -> dict:
    """Check each page ledger entry byte-for-byte, then compare the Stage 3 XML."""
    unit_id = unit_id or stage3_mei.name.removesuffix("_stage3.mei")
    entries = _entries
    if entries is None:
        if ledger_path is None and expected_ledger_head is not None:
            raise LedgerIntegrityError("An expected ledger head requires a ledger")
        entries = [] if ledger_path is None else verify_ledger_chain(
            ledger_path, expected_head_sha256=expected_ledger_head,
        )
    before = stage2_mei.read_bytes()
    actual = stage3_mei.read_bytes()
    report = {"unit_id": unit_id, "passed": False, "tier1_entries": 0}
    if expected_stage2_sha256 is not None and sha256_bytes(before) != expected_stage2_sha256:
        raise ReplayMismatchError(f"{unit_id}: Stage 2 output changed after receipt verification", report=report)
    for entry in entries:
        if (entry["work_key"], entry["unit_id"], entry["target_scope"]) != (work_key, unit_id, "page"):
            continue
        report["entry_id"] = entry["entry_id"]
        observed = sha256_bytes(before)
        if observed != entry["expected_input_sha256"]:
            report.update(tier="raw_input_sha256", expected_sha256=entry["expected_input_sha256"],
                          observed_sha256=observed)
            raise ReplayMismatchError(f"{unit_id}: ledger input hash mismatch", report=report)
        validation = entry["validation_result"]
        options = (validation.get("patch_options") or {}) if isinstance(validation, dict) else {}
        try:
            before = _patch_bytes(before, entry["ops"], strip_ppq=options.get("strip_ppq", True),
                                  regen_accid_ges=options.get("regen_accid_ges", True))
        except (RuntimeError, ValueError, OSError, ET.ParseError, KeyError) as exc:
            raise ReplayMismatchError(f"{unit_id}: ledger patch failed: {exc}", report=report) from exc
        observed = sha256_bytes(before)
        if observed != entry["output_sha256"]:
            report.update(tier="raw_output_sha256", expected_sha256=entry["output_sha256"], observed_sha256=observed)
            raise ReplayMismatchError(f"{unit_id}: ledger output hash mismatch", report=report)
        report["tier1_entries"] += 1
    try:
        diffs = _comparison(before, actual)
    except (ValueError, ET.ParseError, ExpatError) as exc:
        raise ReplayMismatchError(f"{unit_id}: invalid MEI during replay: {exc}", report=report) from exc
    if diffs:
        report["tier"] = "canonical_xml"
        raise ReplayMismatchError(f"{unit_id}: unrecorded Stage 3 differences", report=report, diffs=diffs)
    report.update(passed=True, tier2="canonical_xml", exact_stage3_bytes=before == actual,
                  stage3_sha256=sha256_bytes(actual))
    return report


def verify_work_stage3_replay(
    input_meis: list[Path],
    *,
    work_key: str,
    stage2_dir: Path | None,
    ledger_path: Path | None = None,
    expected_ledger_head: str | None = None,
    require_stage2_receipts: bool = True,
    root: Path = REPO_ROOT,
) -> dict:
    """Verify every input page against its Stage 2 receipt and scoped ledger."""
    report = {"passed": False, "units": [], "ledger_head_sha256": None}
    if stage2_dir is None or not stage2_dir.is_dir():
        raise ReplayMismatchError("Replay gate requires an existing stage2_dir", report=report)
    if not input_meis:
        raise ReplayMismatchError("Replay gate requires Stage 3 inputs", report=report)
    if ledger_path is None and expected_ledger_head is not None:
        raise LedgerIntegrityError("An expected ledger head requires a ledger")
    entries = [] if ledger_path is None else verify_ledger_chain(ledger_path, expected_head_sha256=expected_ledger_head)
    report["ledger_head_sha256"] = entries[-1]["entry_sha256"] if entries else None
    seen = set()
    for path in input_meis:
        stem = path.name.removesuffix("_stage3.mei")
        if stem == path.name or stem in seen:
            raise ReplayMismatchError(f"Invalid or duplicate Stage 3 unit: {path.name}", report=report)
        seen.add(stem)
        base = stage2_dir / f"{stem}_stage2.mei"
        receipt = stage2_dir / f"{stem}_stage2_receipt.json"
        has_receipt = receipt.exists() or receipt.is_symlink()
        verified_receipt = None
        if require_stage2_receipts or has_receipt:
            try:
                verified_receipt = verify_stage2_receipt(receipt, root=root, unit_id=stem)
            except ReceiptVerificationError as exc:
                raise ReplayMismatchError(f"{stem}: invalid Stage 2 receipt: {exc}", report=report) from exc
        try:
            outcome = replay_unit_from_stage2(
                base, path, work_key=work_key, unit_id=stem, _entries=entries,
                expected_stage2_sha256=verified_receipt["artifacts"]["output"]["sha256"] if verified_receipt else None,
            )
        except ReplayMismatchError as exc:
            report["units"].append(exc.report)
            raise ReplayMismatchError(str(exc), report=report, diffs=exc.diffs) from exc
        except OSError as exc:
            raise ReplayMismatchError(f"{stem}: replay input could not be read: {exc}", report=report) from exc
        outcome["stage2_receipt_verified"] = has_receipt
        report["units"].append(outcome)
    report["passed"] = True
    return report


def inspect_legacy_stage3_unit(
    stage2_dir: Path,
    stage3_dir: Path,
    unit_id: str,
    *,
    fix_rests: bool = True,
) -> dict:
    """Compare legacy plan and standalone ops, then replay both using scratch bytes."""
    ensure_c_locale()

    gaps = []
    result = {"unit_id": unit_id, "legacy_gaps": gaps, "diffs": {}, "attempts": {}}
    plan_path = stage3_dir / "stage3_patch_plan.json"
    ops_path = stage3_dir / f"stage3_ops_{unit_id}.json"
    planned_ops = standalone_ops = None
    try:
        if plan_path.is_file():
            planned_ops = json.loads(plan_path.read_bytes())["ops_by_unit"].get(unit_id, [])
        else:
            gaps.append({"kind": "missing_stage3_patch_plan"})
        if ops_path.is_file():
            raw = json.loads(ops_path.read_bytes())
            standalone_ops = raw if isinstance(raw, list) else raw["ops"]
        if standalone_ops is not None and planned_ops is not None and standalone_ops != planned_ops:
            gaps.append({"kind": "stage3_ops_file_diverges_from_plan", "plan_ops_count": len(planned_ops),
                         "standalone_ops_count": len(standalone_ops)})
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        gaps.append({"kind": "invalid_stage3_ops"})
        return result

    base_path = stage2_dir / f"{unit_id}_stage2.mei"
    target_path = stage3_dir / f"{unit_id}_stage3.mei"
    if not target_path.is_file():
        gaps.append({"kind": "missing_stage3_output"})
    if not (base_path.is_file() and target_path.is_file()):
        return result

    before, target = base_path.read_bytes(), target_path.read_bytes()
    candidates = {"plan": planned_ops} if planned_ops is not None else {"stage2_baseline": []}
    if standalone_ops is not None and standalone_ops != planned_ops:
        candidates["standalone"] = standalone_ops
    for name, ops in candidates.items():
        try:
            patched = _patch_bytes(before, ops, enforce_conservation=False) if ops else before
            diffs = _comparison(patched, target)
            if diffs and fix_rests:
                ensure_c_locale()
                from fix_rest_placements import optimize_rest_placements

                with _scratch_mei() as staged:
                    staged.write_bytes(patched)
                    polished, _ = optimize_rest_placements(staged)
                polished_diffs = _comparison(polished, target)
                if sum(map(len, polished_diffs.values())) <= sum(map(len, diffs.values())):
                    diffs = polished_diffs
            result["attempts"][name] = {"ops_count": len(ops), "matched": not diffs, "diffs": diffs}
        except (OSError, RuntimeError, ValueError, ExpatError, ET.ParseError, KeyError) as exc:
            gaps.append({"kind": "stage3_legacy_replay_failed", "source": name, "error_type": type(exc).__name__})
    if result["attempts"]:
        best = min(result["attempts"].values(), key=lambda attempt: sum(map(len, attempt["diffs"].values())))
        result["diffs"] = best["diffs"]
        if result["diffs"]:
            gaps.append({"kind": "stage3_unrecorded_diff",
                         "diff_counts": {tag: len(changes) for tag, changes in result["diffs"].items()}})
    return result
