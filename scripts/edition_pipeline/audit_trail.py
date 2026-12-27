"""Export deterministic provenance and verify its tracked evidence without local runs."""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Callable

from .edition_config import load_edition_config
from .exceptions import LedgerError, ReceiptVerificationError
from .fingerprints import normalize_repo_path, sha256_file, sha256_json
from .ledger import LEDGER_FILENAME, verify_ledger_chain
from .receipts import (
    REPO_ROOT, atomic_write_json, inspect_legacy_stage2_unit, json_bytes,
    verify_stage0_receipt, verify_stage2_receipt, verify_stage3a_receipt, verify_stage3b_receipt,
)

WORKS_PATH = Path(load_edition_config().paths.works_manifest)
A2_PATH = Path("validation/remediation/band1_a2_ops.json")
PROVENANCE_DIR = Path("validation/provenance")
RUNS_DIR = Path("validation/runs")
_CANON_PREFIX = "part1_14_canon_"
_HEX = re.compile(r"[0-9a-f]{64}")
_KEY = re.compile(r"[a-z0-9_]+")


def _json(path: Path):
    return json.loads(path.read_bytes())


def _optional_json(path: Path, default):
    return _json(path) if path.is_file() else default


def _safe_key(key: str) -> str:
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ReceiptVerificationError(f"Invalid work or unit key: {key!r}")
    return key


def _run_dir(work_key: str, root: Path) -> Path:
    if work_key == "part1_01_wir_glaeuben_all":
        return root / RUNS_DIR / "pilot_a"
    if work_key.startswith(_CANON_PREFIX):
        return root / RUNS_DIR / "part1_14_canones_aliquot"
    return root / RUNS_DIR / work_key


def _reference(path: Path, root: Path, *, digest: str | None = None) -> dict:
    name = normalize_repo_path(path, root)
    if PurePosixPath(name).is_absolute():
        raise ReceiptVerificationError(f"Provenance artifact is outside the repo: {path}")
    storage = "local_only" if PurePosixPath(name).is_relative_to(RUNS_DIR.as_posix()) else "tracked"
    return {"path": name, "sha256": digest or sha256_file(path), "storage": storage}


def _rebase_legacy_path(value: str, root: Path, *prefixes: str) -> Path | None:
    """Map old absolute per-run paths onto the current checkout without accessing their originals."""
    parts = PurePosixPath(value).parts
    for prefix in prefixes:
        needle = PurePosixPath(prefix).parts
        for index in range(len(parts) - len(needle) + 1):
            if parts[index:index + len(needle)] == needle and ".." not in parts[index:]:
                return root.joinpath(*parts[index:])
    return None


def _record_file(store: dict, role: str, path: Path | None, root: Path) -> None:
    if path is not None and path.is_file():
        store[role] = _reference(path, root)


def _compact_diffs(diffs: dict) -> dict:
    """Keep element identifiers and changed fields, omitting raw XML content."""
    return {
        tag: [{key: diff[key] for key in ("kind", "xml_id", "measure_id", "path", "annotation_id") if key in diff}
              | ({"fields": sorted(diff["changes"])} if "changes" in diff else {})
              for diff in items]
        for tag, items in diffs.items()
    }


def _stage3_ops(stage3: Path, unit_id: str, plan: dict) -> dict:
    out = {}
    if "ops_by_unit" in plan:
        out["planned"] = plan["ops_by_unit"].get(unit_id, [])
    standalone = _optional_json(stage3 / f"stage3_ops_{unit_id}.json", None)
    if standalone is not None:
        ops = standalone if isinstance(standalone, list) else standalone["ops"]
        if ops != out.get("planned"):
            out["standalone"] = ops
    return out


def _review(work: dict, root: Path) -> dict | None:
    review = work.get("review")
    if not isinstance(review, dict):
        return None
    record = {key: review[key] for key in ("reviewer", "date", "reviewed_utc", "method", "status", "checks")
              if key in review}
    if review.get("input_sha256"):
        record["input"] = _reference(root / work["file"], root, digest=review["input_sha256"])
    return record


def resolve_recorded_stage3_findings_path(
    stage3: Path,
    root: Path,
    verified_stage3a: dict | None,
) -> Path:
    """Return the findings file Stage 3b is required to consume for this Stage 3a receipt."""
    findings_path = stage3 / "stage3_audit_findings.json"
    comparison_path = stage3 / "stage3_comparison_findings.json"
    if verified_stage3a is not None:
        artifacts = verified_stage3a.get("artifacts") or {}
        findings_art = artifacts.get("findings") if isinstance(artifacts.get("findings"), dict) else None
        if findings_art and findings_art.get("path"):
            return root / str(findings_art["path"])
        if verified_stage3a.get("mode") == "blind" and comparison_path.is_file():
            return comparison_path
    return findings_path


def export_work_provenance(
    work: dict,
    *,
    root: Path = REPO_ROOT,
    band1_a2: dict | None = None,
    inspect_stage3: Callable | None = None,
    verify_replay: Callable | None = None,
) -> dict:
    """Build one work's record, retaining the stage evidence that actually exists."""
    work_key = _safe_key(work["key"])
    run = _run_dir(work_key, root)
    shared = work_key.startswith(_CANON_PREFIX)
    stage0, stage2, stage3 = (run / stage for stage in ("stage0", "stage2", "stage3"))
    stage0_manifest = stage0 / "stage0_manifest.json"
    page_records = _optional_json(stage0_manifest, {}).get("pages", [])
    if shared:
        page_records = [page for page in page_records if page.get("unit_id") == work_key]

    gaps = []
    work_refs = {"published_mei": _reference(root / work["file"], root)}
    if not page_records:
        gaps.append({"kind": "missing_stage0_unit_manifest"})
    if not shared:
        _record_file(work_refs, "stage0_manifest", stage0_manifest, root)

    plan_path = stage3 / "stage3_patch_plan.json"
    adjudications_path = stage3 / "stage3_adjudications.json"
    findings_path = stage3 / "stage3_audit_findings.json"
    comparison_path = stage3 / "stage3_comparison_findings.json"
    blind_readings_path = stage3 / "stage3_blind_readings.json"
    plan = _optional_json(plan_path, {})
    adjudications = _optional_json(adjudications_path, [])
    stage_receipts_verified = True
    verified_stage3a = None
    for stage, filename, verifier in (
        ("stage3a", "stage3a_audit_receipt.json", verify_stage3a_receipt),
        ("stage3b", "stage3b_adjudication_receipt.json", verify_stage3b_receipt),
    ):
        receipt = stage3 / filename
        if not receipt.is_file():
            gaps.append({"kind": f"missing_{stage}_receipt"})
            stage_receipts_verified = False
        else:
            try:
                verified = verifier(receipt, root=root)
                if stage == "stage3a":
                    verified_stage3a = verified
                if not shared:
                    _record_file(work_refs, f"{stage}_receipt", receipt, root)
            except ReceiptVerificationError:
                gaps.append({"kind": f"invalid_{stage}_receipt"})
                stage_receipts_verified = False
    findings_path = resolve_recorded_stage3_findings_path(stage3, root, verified_stage3a)
    findings = _optional_json(findings_path, [])
    if verified_stage3a is None and not findings and comparison_path.is_file():
        findings = _optional_json(comparison_path, [])
    if isinstance(findings, dict):
        findings = findings.get("slices", [])
    if not shared:
        for role, path in (("stage3_patch_plan", plan_path), ("stage3_adjudications", adjudications_path),
                           ("stage3_findings", findings_path),
                           ("stage3_blind_readings", blind_readings_path),
                           ("stage3_comparison_findings", comparison_path)):
            _record_file(work_refs, role, path, root)

    ledger_candidates = [path for path in (stage3 / LEDGER_FILENAME, run / LEDGER_FILENAME) if path.is_file()]
    entries, ledger_head, ledger_path = [], None, None
    if not ledger_candidates:
        gaps.append({"kind": "missing_editorial_ledger"})
    elif len(ledger_candidates) > 1:
        gaps.append({"kind": "ambiguous_editorial_ledger"})
    else:
        ledger_path = ledger_candidates[0]
        try:
            entries = verify_ledger_chain(ledger_path)
        except LedgerError:
            gaps.append({"kind": "invalid_editorial_ledger"})
            ledger_path = None
        else:
            if entries:
                ledger_head = entries[-1]["entry_sha256"]
            if not shared:
                _record_file(work_refs, "ledger", ledger_path, root)

    units = []
    for page in page_records:
        unit_id = _safe_key(page.get("unit_id") or page["bsb_stem"])
        unit_gaps = []
        refs = {}
        for role in ("stage0_mei", "raw_mei", "annotations_xml", "bundles_json"):
            if page.get(role):
                path = _rebase_legacy_path(page[role], root, RUNS_DIR.as_posix(), load_edition_config(root).paths.corpus_dir)
                _record_file(refs, f"stage0_{role}" if not role.startswith("stage0_") else role, path, root)
        receipt0 = stage0 / "receipts" / f"{unit_id}_stage0_receipt.json"
        if receipt0.is_file():
            try:
                verified = verify_stage0_receipt(receipt0, root=root)
                if verified["unit_id"] != unit_id:
                    raise ReceiptVerificationError(f"Unexpected Stage 0 receipt unit: {unit_id}")
                _record_file(refs, "stage0_receipt", receipt0, root)
            except ReceiptVerificationError:
                unit_gaps.append({"kind": "invalid_stage0_receipt"})
        else:
            unit_gaps.append({"kind": "missing_stage0_receipt"})

        inspected = inspect_legacy_stage2_unit(stage2, unit_id, root=root)
        unit_gaps.extend(inspected["legacy_gaps"])
        base = stage2 / f"{unit_id}_stage2.mei"
        target = stage3 / f"{unit_id}_stage3.mei"
        receipt2 = stage2 / f"{unit_id}_stage2_receipt.json"
        for role, path in (
            ("stage2_mei", base), ("stage2_report", stage2 / f"{unit_id}_stage2_report.json"),
            ("stage2_receipt", receipt2), ("stage3_mei", target),
            ("stage3_ops", stage3 / f"stage3_ops_{unit_id}.json"),
        ):
            _record_file(refs, role, path, root)
        rounds = [{**{key: value for key, value in item.items() if key != "artifacts"},
                   "artifacts": {role: _reference(path, root) for role, path in item["artifacts"].items()}}
                  for item in inspected["rounds"]]
        for item in rounds:
            label = item["label"]
            for role in ("receipt", "accepted_ops"):
                _record_file(item["artifacts"], role, stage2 / f"{unit_id}_{label}_{role}.json", root)
        ops = _stage3_ops(stage3, unit_id, plan)
        decisions = [
            {key: decision[key] for key in ("measure_id", "measure_n", "system", "verdict", "confidence")
             if key in decision}
            for batch in adjudications if batch.get("stem") == unit_id
            for decision in batch.get("decisions", [])
        ]
        findings_counts = Counter(
            item.get("severity", "unspecified")
            for section in findings if (section.get("unit_id") or section.get("bsb_stem")) == unit_id
            for item in section.get("findings", [])
        )
        unit = {
            "unit_id": unit_id, "bsb_stem": page["bsb_stem"], "bsb_image_number": page["bsb_image_number"],
            "artifacts": refs, "stage2_rounds": rounds, "stage3_ops": ops,
            "stage3_adjudications": decisions, "stage3_findings_by_severity": dict(findings_counts),
            "legacy_gaps": unit_gaps,
        }
        if verify_replay and receipt2.is_file() and stage_receipts_verified and ledger_path is not None:
            try:
                verify_stage2_receipt(receipt2, root=root, unit_id=unit_id)
                outcome = verify_replay(
                    [target], work_key=work_key, stage2_dir=stage2, ledger_path=ledger_path,
                    expected_ledger_head=ledger_head, root=root,
                )
                if outcome["ledger_head_sha256"] != ledger_head:
                    raise LedgerError("Ledger changed during provenance export")
                unit["stage3_replay"] = {"mode": "ledger", "passed": outcome["passed"]}
            except (ReceiptVerificationError, LedgerError, RuntimeError):
                unit_gaps.append({"kind": "stage3_ledger_replay_failed"})
        elif inspect_stage3 is not None:
            outcome = inspect_stage3(stage2, stage3, unit_id)
            unit_gaps.extend(outcome["legacy_gaps"])
            unit["stage3_replay"] = {
                "mode": "legacy", "attempts": {
                    name: {**attempt, "diffs": _compact_diffs(attempt["diffs"])}
                    for name, attempt in outcome["attempts"].items()
                },
                "diffs": _compact_diffs(outcome["diffs"]),
            }
        else:
            unit_gaps.append({"kind": "stage3_replay_not_checked"})
            if "standalone" in ops and "planned" in ops:
                unit_gaps.append({"kind": "stage3_ops_file_diverges_from_plan",
                                  "plan_ops_count": len(ops["planned"]),
                                  "standalone_ops_count": len(ops["standalone"])})
        units.append(unit)

    scoped_entries = [
        {key: entry[key] for key in ("seq", "entry_id", "unit_id", "target_scope", "stage", "classification",
                                    "author", "model_revision", "ops", "measure_ids", "supersedes", "recorded_utc")}
        for entry in entries if entry["work_key"] == work_key
        and (entry["target_scope"] == "work" or any(unit["unit_id"] == entry["unit_id"] for unit in units))
    ]
    a2 = None
    if band1_a2 is not None:
        a2 = {"source": _reference(root / A2_PATH, root), "target_scope": "work",
              "op_count": len(band1_a2["ops"]), "ops": band1_a2["ops"],
              "decisions": {
                  key: {field: decision[field] for field in ("status", "accidentals_verified", "optical_override",
                                                               "decided_utc") if field in decision}
                  for key, decision in band1_a2.get("decisions_applied", {}).items()
              }}
    tier = "legacy_with_recorded_gaps"
    if units and not gaps and all(
        not unit["legacy_gaps"] and unit.get("stage3_replay") == {"mode": "ledger", "passed": True}
        for unit in units
    ):
        tier = "verified_replayable"
    return {
        "schema_version": 1, "work_key": work_key, "catalogue": work["catalogue"],
        "editorial_status": work["editorial_status"], "review": _review(work, root), "artifacts": work_refs,
        "unit_count": len(units), "units": units, "legacy_gaps": gaps, "provenance_tier": tier,
        "band1_a2": a2, "ledger_head_sha256": ledger_head, "ledger_entries": scoped_entries,
    }


def _counts(works: list[dict]) -> dict:
    gap_counts = Counter()
    for work in works:
        gap_counts.update(gap["kind"] for gap in work["legacy_gaps"])
        for unit in work["units"]:
            gap_counts.update(gap["kind"] for gap in unit["legacy_gaps"])
    a2 = [work["band1_a2"] for work in works if work["band1_a2"] is not None]
    return {
        "work_count": len(works), "unit_count": sum(work["unit_count"] for work in works),
        "corrected_work_count": sum(work["editorial_status"] == "corrected" for work in works),
        "band1_a2_work_count": len(a2), "band1_a2_ops_count": sum(item["op_count"] for item in a2),
        "legacy_gap_counts": dict(gap_counts),
    }


def _index_row(record: dict, path: Path) -> dict:
    return {"work_key": record["work_key"], "file": path.name, "sha256": sha256_file(path),
            "storage": "tracked", "unit_count": record["unit_count"], "editorial_status": record["editorial_status"],
            "provenance_tier": record["provenance_tier"], "ledger_head_sha256": record["ledger_head_sha256"]}


def export_corpus_provenance(
    *, root: Path = REPO_ROOT, out_dir: Path | None = None,
    inspect_stage3: Callable | None = None, verify_replay: Callable | None = None,
) -> dict:
    """Export all manifest works, committing the index after every work record."""
    out_dir = Path(out_dir) if out_dir is not None else root / PROVENANCE_DIR
    if out_dir.resolve().is_relative_to((root / RUNS_DIR).resolve()):
        raise ReceiptVerificationError("Provenance output must be outside validation/runs")
    if not (root / RUNS_DIR).is_dir():
        raise ReceiptVerificationError("Local validation/runs is required for export. Use offline verification for tracked records.")
    manifest = _json(root / load_edition_config(root).paths.works_manifest)
    a2 = {work["work_key"]: work for work in _optional_json(root / A2_PATH, {"works": []})["works"]}
    records = [
        export_work_provenance(work, root=root, band1_a2=a2.get(work["key"]),
                               inspect_stage3=inspect_stage3, verify_replay=verify_replay)
        for work in sorted(manifest["works"], key=lambda work: work["key"])
    ]
    rows = []
    for record in records:
        _verify_refs(record, root)
    for record in records:
        path = out_dir / f"{record['work_key']}.json"
        data = json_bytes(record)
        if not path.is_file() or path.read_bytes() != data:
            atomic_write_json(path, record)
        rows.append(_index_row(record, path))
    artifacts = {"works_manifest": _reference(root / load_edition_config(root).paths.works_manifest, root)}
    _record_file(artifacts, "band1_a2", root / A2_PATH, root)
    index = {"schema_version": 1, **_counts(records), "artifacts": artifacts, "works": rows}
    index_path = out_dir / "index.json"
    if not index_path.is_file() or index_path.read_bytes() != json_bytes(index):
        atomic_write_json(index_path, index)
    return index


def _verify_refs(node, root: Path) -> None:
    if isinstance(node, dict):
        if "dsl_with_ids" in node:
            raise ReceiptVerificationError("Verbose DSL bundle in provenance")
        if {"path", "sha256", "storage"} <= node.keys():
            name = PurePosixPath(node["path"])
            if name.is_absolute() or ".." in name.parts or "\\" in node["path"] or not _HEX.fullmatch(node["sha256"]):
                raise ReceiptVerificationError(f"Invalid provenance reference: {node}")
            if name.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"}:
                raise ReceiptVerificationError(f"Image reference in provenance: {name}")
            if name.is_relative_to(RUNS_DIR.as_posix()):
                if node["storage"] != "local_only":
                    raise ReceiptVerificationError(f"Incorrect storage classification: {name}")
                return
            if node["storage"] != "tracked" or sha256_file(root / name) != node["sha256"]:
                raise ReceiptVerificationError(f"Tracked provenance hash mismatch: {name}")
            return
        for value in node.values():
            _verify_refs(value, root)
    elif isinstance(node, list):
        for value in node:
            _verify_refs(value, root)
    elif isinstance(node, str) and (
        re.search(r"""(?:^|[\s`'"])(?:/(?:home|tmp|Users|var|etc|opt|mnt|private)/|file://|[A-Za-z]:[\/])""", node)
        or str(root) + "/" in node
    ):
        raise ReceiptVerificationError("Absolute host path in provenance")


def verify_tracked_provenance_offline(*, root: Path = REPO_ROOT, out_dir: Path | None = None) -> dict:
    """Verify index coverage, work file hashes and tracked references without opening local evidence."""
    root = root.absolute()
    out_dir = Path(out_dir) if out_dir is not None else root / PROVENANCE_DIR
    try:
        index = _json(out_dir / "index.json")
        if index["schema_version"] != 1:
            raise ReceiptVerificationError("Unsupported provenance index")
        _verify_refs(index["artifacts"], root)
        manifest = {work["key"]: work for work in _json(root / load_edition_config(root).paths.works_manifest)["works"]}
        a2 = {work["work_key"]: work for work in _optional_json(root / A2_PATH, {"works": []})["works"]}
        keys = [row["work_key"] for row in index["works"]]
        if keys != sorted(manifest):
            raise ReceiptVerificationError("Provenance work coverage differs from validation/works.json")
        expected_files = {"index.json", *(f"{key}.json" for key in keys)}
        if {path.name for path in out_dir.glob("*.json")} != expected_files:
            raise ReceiptVerificationError("Unexpected or missing provenance files")
        records = []
        for row in index["works"]:
            key = _safe_key(row["work_key"])
            path = out_dir / f"{key}.json"
            if row["sha256"] != sha256_file(path):
                raise ReceiptVerificationError(f"Provenance work hash mismatch: {key}")
            record = _json(path)
            if path.read_bytes() != json_bytes(record) or row != _index_row(record, path):
                raise ReceiptVerificationError(f"Invalid provenance index entry: {key}")
            source = manifest[key]
            if (record["work_key"] != key or record["schema_version"] != 1
                or record["editorial_status"] != source["editorial_status"] or record["review"] != _review(source, root)
                or record["artifacts"]["published_mei"]["path"] != source["file"]
                or record["unit_count"] != len(record["units"])):
                raise ReceiptVerificationError(f"Provenance work metadata mismatch: {key}")
            head = record["ledger_head_sha256"]
            if head is not None and not _HEX.fullmatch(head):
                raise ReceiptVerificationError(f"Invalid ledger head: {key}")
            if key.startswith(_CANON_PREFIX) and any(unit["unit_id"] != key for unit in record["units"]):
                raise ReceiptVerificationError(f"Work contains another canon's provenance: {key}")
            recorded_ops = record["band1_a2"]
            if (recorded_ops is None) != (key not in a2) or (recorded_ops is not None and (
                recorded_ops["ops"] != a2[key]["ops"] or recorded_ops["op_count"] != len(a2[key]["ops"])
            )):
                raise ReceiptVerificationError(f"Band 1 A2 provenance mismatch: {key}")
            _verify_refs(record, root)
            records.append(record)
        counts = _counts(records)
        if any(index[key] != value for key, value in counts.items()) or (out_dir / "index.json").read_bytes() != json_bytes(index):
            raise ReceiptVerificationError("Provenance index totals or serialization mismatch")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ReceiptVerificationError(f"Invalid tracked provenance: {exc}") from exc
    return {"passed": True, **counts}
