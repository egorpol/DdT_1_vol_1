#!/usr/bin/env python3
"""Transactional per-system patch applicator, deterministic gate, and re-bundler for Stage 2/3 rounds.

Validates each system's patch batch independently (so one bad op/DSL never blocks
sibling systems), merges all valid ops in system order so cross-system ties reconcile
in a single pass, runs the full deterministic gate + LC_NUMERIC=C Verovio render,
rebuilds updated system bundles, and reports which systems require another round.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

os.environ.setdefault("MPLCONFIGDIR", "/tmp/mplconfig")

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from edition_pipeline.fingerprints import sha256_file, sha256_json
from edition_pipeline.receipts import atomic_write_json, build_stage2_round_receipt, write_receipt

from ai_editorial_loop.aligner import MERGED_DURATION_RATIO, iter_metered_measures, measure_duration
from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.dsl import DSLSyntaxError, MEI, XML_ID, mei_measure_to_dsl
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.locale_guard import ensure_c_locale
from ai_editorial_loop.op_registry import OpValidationError, validate_ops
from ai_editorial_loop.patch_ops import PatchError, apply_patch_file, apply_patch_ops


def _scan_residual_artifacts(
    mei_path: Path,
    zone_systems: list[list[dict[str, Any]]],
    *,
    stage0_mei: Path | None = None,
    rewritten_ids: set[str] | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Group residual notation artifacts and incomplete merged-bar repairs by system."""
    root = ET.parse(mei_path).getroot()
    sec = root.find(f".//{MEI}section")
    if sec is None:
        return {}

    metered = list(iter_metered_measures(root, sec))
    measures_by_id = {m.get(XML_ID): (m, meter) for m, meter in metered}
    zones = [(sys_idx, z) for sys_idx, system in enumerate(zone_systems, start=1) for z in system]
    zone_by_id = {z["measure_id"]: (sys_idx, z) for sys_idx, z in zones if z.get("measure_id")}
    has_merged_pairs = any(z.get("omr_merged_source") for _, z in zones)
    baseline = (
        {m.get(XML_ID): m for m in ET.parse(stage0_mei).iter(f"{MEI}measure")}
        if has_merged_pairs and stage0_mei is not None and stage0_mei.is_file() else {}
    )

    issues: dict[int, list[dict[str, Any]]] = {}
    for idx, (m, meter) in enumerate(metered):
        mid = m.get(XML_ID, "")
        mn = m.get("n", "")
        sys_idx, zone = zone_by_id.get(mid, zones[idx] if idx < len(zones) else (1, {}))
        spaces = [el.get(XML_ID, "") for el in m.iter() if el.tag in (f"{MEI}space", f"{MEI}mSpace")]
        artics = [el.get(XML_ID, "") for el in m.iter(f"{MEI}artic")]
        if spaces:
            issues.setdefault(sys_idx, []).append({
                "measure_id": mid,
                "measure_n": mn,
                "kind": "residual_space",
                "ids": spaces,
                "message": f"m.{mn} still contains {len(spaces)} <space>/<mSpace> element(s): {spaces}",
            })
        if artics:
            issues.setdefault(sys_idx, []).append({
                "measure_id": mid,
                "measure_n": mn,
                "kind": "residual_artic",
                "ids": artics,
                "message": f"m.{mn} still contains {len(artics)} <artic> element(s): {artics}",
            })
        if m.get("type") == "omr-placeholder":
            issues.setdefault(sys_idx, []).append({
                "measure_id": mid, "measure_n": mn, "kind": "unresolved_placeholder",
                "message": f"m.{mn} still needs a transcription from its facsimile crop",
            })
        pair_id = zone.get("paired_measure_id")
        if not pair_id or pair_id not in measures_by_id or measure_duration(m, meter) < MERGED_DURATION_RATIO * meter:
            continue
        paired, _ = measures_by_id[pair_id]
        if zone.get("omr_merged_source"):
            paired_rewritten = paired.get("type") != "omr-placeholder"
        else:
            original = baseline.get(pair_id)
            paired_rewritten = pair_id in (rewritten_ids or ()) or (
                original is not None and mei_measure_to_dsl(paired) != mei_measure_to_dsl(original)
            )
        if paired_rewritten:
            issues.setdefault(sys_idx, []).append({
                "measure_id": mid, "measure_n": mn, "kind": "merged_pair_imbalance",
                "paired_measure_id": pair_id,
                "message": f"m.{mn} still spans at least 1.65 bars after its paired m.{paired.get('n')} was rewritten",
            })
    return issues

METCON_FALSE_IGNORED_CHECKS = frozenset({"layer_duration_underfull", "layer_duration_overfull"})
SOFT_LINT_VERIFY_ONCE_CHECKS = frozenset({"octave_displacement", "same_staff_unison"})


def _collect_metcon_false_targets(mei_path: Path) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return (metcon_false_mids, metcon_false_mns, metcon_false_desc_ids, all_xml_ids)."""
    root = ET.parse(mei_path).getroot()
    mids: set[str] = set()
    mns: set[str] = set()
    desc_ids: set[str] = set()
    all_ids: set[str] = set()
    for el in root.iter():
        xid = el.get(XML_ID, "")
        if xid:
            all_ids.add(xid)
    for m in root.iter(f"{MEI}measure"):
        if (m.get("metcon") or "").strip().lower() != "false":
            continue
        mid = m.get(XML_ID, "")
        mn = m.get("n", "")
        if mid:
            mids.add(mid)
            desc_ids.add(mid)
        if mn:
            mns.add(mn)
        for el in m.iter():
            xid = el.get(XML_ID, "")
            if xid:
                desc_ids.add(xid)
    return mids, mns, desc_ids, all_ids


def _is_metcon_false_duration_warning(
    item: dict[str, Any],
    *,
    metcon_false_mids: set[str],
    metcon_false_mns: set[str],
    metcon_false_desc_ids: set[str],
    all_mei_ids: set[str] | None = None,
) -> bool:
    """Return True if a CAMAT duration warning targets an intentional @metcon='false' measure."""
    if item.get("stage") != "camat_consistency":
        return False
    if item.get("severity") == "error":
        return False
    if item.get("check") not in METCON_FALSE_IGNORED_CHECKS:
        return False
    mid = str(item.get("measure_id") or "")
    xid = str(item.get("xml_id") or "")
    mn = str(item.get("measure_n") or "")
    if mid:
        if mid in metcon_false_mids:
            return True
        if all_mei_ids and mid in all_mei_ids:
            return False
    if xid:
        if xid in metcon_false_desc_ids:
            return True
        if all_mei_ids and xid in all_mei_ids:
            return False
    if mn and mn in metcon_false_mns:
        return True
    ctx = str(item.get("context") or "")
    return '@metcon="false"' in ctx or "@metcon='false'" in ctx


_AGENT_QUEUE_REASONS = {"medium_confidence", "low_confidence", "agent_doubt"}
_MALFORMED_OPS_ERROR = "Malformed measure ops: every entry must be a dict with a non-empty string 'op'"


def measure_ops_or_error(measure: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Return validated ops, or ``(None, error)`` when the measure payload is malformed."""
    raw_ops = measure.get("ops", [])
    if raw_ops is None:
        raw_ops = []
    if not isinstance(raw_ops, list):
        return None, _MALFORMED_OPS_ERROR
    for op in raw_ops:
        if not isinstance(op, dict) or not isinstance(op.get("op"), str) or not str(op.get("op")).strip():
            return None, _MALFORMED_OPS_ERROR
    try:
        validate_ops(raw_ops, stage="stage2")
    except OpValidationError as exc:
        return None, f"{_MALFORMED_OPS_ERROR}: {exc}"
    return list(raw_ops), None


def build_review_queue(
    *,
    prior_items: list[dict[str, Any]] | None,
    executed_systems: set[int],
    system_edits_raw: dict[str, Any],
    gate_by_sys: dict[int, list[dict[str, Any]]],
    bundles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Carry forward unexecuted agent items and rebuild every current soft-lint queue row."""
    mn_to_mid: dict[str, str] = {}
    sys_mn_to_mid: dict[tuple[int, str], str] = {}
    for bundle in bundles:
        sys_no_b = int(bundle.get("system") or 0)
        for meas in bundle.get("measures") or []:
            mid_b = str(meas.get("measure_id") or "")
            mn_b = str(meas.get("measure_n") or "")
            if mn_b and mid_b:
                mn_to_mid.setdefault(mn_b, mid_b)
                sys_mn_to_mid[(sys_no_b, mn_b)] = mid_b

    def _resolve_queue_measure_id(sys_no: int, item: dict[str, Any]) -> str:
        mid = str(item.get("measure_id") or "")
        if mid:
            return mid
        mn = str(item.get("measure_n") or "")
        return sys_mn_to_mid.get((sys_no, mn)) or mn_to_mid.get(mn) or ""

    review_queue: list[dict[str, Any]] = []
    for item in prior_items or []:
        if (
            isinstance(item, dict)
            and item.get("reason") in _AGENT_QUEUE_REASONS
            and int(item.get("system") or 0) not in executed_systems
        ):
            review_queue.append(item)
    for sys_key in sorted(system_edits_raw.keys(), key=lambda k: int(k) if str(k).isdigit() else 0):
        if not str(sys_key).isdigit():
            continue
        sys_no = int(sys_key)
        payload = system_edits_raw[sys_key] or {}
        for m in payload.get("measures", []):
            conf = m.get("confidence")
            doubts = [str(d) for d in (m.get("doubts") or []) if str(d).strip()]
            base_item = {
                "system": sys_no,
                "measure_id": m.get("measure_id"),
                "measure_n": m.get("measure_n"),
                "confidence": conf,
            }
            if conf == "medium":
                review_queue.append({**base_item, "reason": "medium_confidence"})
            if conf == "low":
                review_queue.append({**base_item, "reason": "low_confidence"})
            if doubts:
                review_queue.append({**base_item, "reason": "agent_doubt", "doubts": doubts})
    for sys_no, items in gate_by_sys.items():
        if sys_no < 1:
            continue
        for item in items:
            if (
                item.get("stage") == "musical_lint"
                and item.get("severity") != "error"
                and item.get("check") in SOFT_LINT_VERIFY_ONCE_CHECKS
            ):
                review_queue.append({
                    "system": sys_no,
                    "measure_id": _resolve_queue_measure_id(sys_no, item),
                    "measure_n": item.get("measure_n") or "",
                    "reason": "soft_lint",
                    "check": item.get("check"),
                    "staff_n": item.get("staff_n"),
                    "message": item.get("message"),
                })
    return review_queue


def _soft_lint_key(sys_no: int, item: dict[str, Any]) -> str:
    """Stable per-(system, check, measure_n, staff_n) key for soft musical_lint verify caps."""
    return "|".join((
        str(sys_no),
        str(item.get("check") or ""),
        str(item.get("measure_n") or ""),
        str(item.get("staff_n") or ""),
    ))


def compute_soft_lint_verify_counts(
    prior_summary: dict[str, Any] | None,
    executed_systems: set[int],
) -> dict[str, int]:
    """Advance per-warning verify counts for soft lint items whose system actually ran this round."""
    if not prior_summary:
        return {}
    counts: dict[str, int] = {
        str(k): int(v) for k, v in (prior_summary.get("soft_lint_verify_counts") or {}).items()
    }
    for key in prior_summary.get("prompted_soft_lint_keys") or ():
        parts = str(key).split("|", 1)
        if parts and parts[0].isdigit() and int(parts[0]) in executed_systems:
            counts[str(key)] = counts.get(str(key), 0) + 1
    return counts


def _map_warnings_to_systems(
    gate_report: dict[str, Any],
    bundles: list[dict[str, Any]],
) -> dict[int, list[dict[str, Any]]]:
    """Map CAMAT consistency, musical_lint, and blocking errors back to 1-based system numbers."""
    mn_to_sys: dict[str, int] = {}
    mid_to_sys: dict[str, int] = {}
    for b in bundles:
        sys_no = int(b["system"])
        for m in b["measures"]:
            mn_to_sys[str(m["measure_n"])] = sys_no
            mid_to_sys[str(m["measure_id"])] = sys_no

    by_sys: dict[int, list[dict[str, Any]]] = {}
    all_items = list(gate_report.get("blocking_errors", [])) + [
        w
        for w in gate_report.get("warnings", [])
        if w.get("stage") in ("camat_consistency", "musical_lint", "accid_ges")
        and w.get("severity") != "info"
    ]
    for item in all_items:
        mn = str(item.get("measure_n") or "")
        mid = str(item.get("measure_id") or "")
        xid = str(item.get("xml_id") or "")
        sys_no = mid_to_sys.get(mid) or mid_to_sys.get(xid) or mn_to_sys.get(mn) or 0
        by_sys.setdefault(sys_no, []).append({
            "severity": item.get("severity"),
            "stage": item.get("stage"),
            "check": item.get("check"),
            "measure_id": mid,
            "xml_id": xid,
            "measure_n": mn,
            "staff_n": item.get("staff_n", ""),
            "layer_n": item.get("layer_n", ""),
            "context": item.get("context", ""),
            "message": item.get("message", ""),
        })
    return by_sys


def classify_retry_systems(
    *,
    num_systems: int,
    gate_by_sys: dict[int, list[dict[str, Any]]],
    residual_artifacts: dict[int, list[dict[str, Any]]],
    patch_errors: dict[int, str],
    low_conf_systems: set[int],
    metcon_false_mids: set[str],
    metcon_false_mns: set[str],
    metcon_false_desc_ids: set[str],
    all_mei_ids: set[str] | None = None,
    soft_lint_verify_counts: dict[str, int] | None = None,
    soft_lint_max_verify_rounds: int = 0,
    retry_low_confidence: bool = True,
) -> dict[str, Any]:
    """Classify per-system retry reasons with @metcon='false' filtering and soft-lint verify caps.

    ``medium`` confidence and non-empty ``doubts`` never trigger a Stage 2 retry.
    Low-confidence retries remain enabled by default via ``retry_low_confidence``.
    """
    verify_counts = dict(soft_lint_verify_counts or {})
    retry_reasons: dict[str, list[str]] = {}
    blocking_systems: set[int] = set()
    prompted_soft_lint_keys: set[str] = set()
    suppressed = {
        "metcon_false_duration": 0,
        "soft_lint_capped": 0,
    }

    for sys_no in range(1, num_systems + 1):
        reasons: list[str] = []
        if sys_no in patch_errors:
            blocking_systems.add(sys_no)
            reasons.append(f"PATCH_ERROR: {patch_errors[sys_no]}")
        for item in gate_by_sys.get(sys_no, []):
            if item.get("severity") == "error":
                blocking_systems.add(sys_no)
            if _is_metcon_false_duration_warning(
                item,
                metcon_false_mids=metcon_false_mids,
                metcon_false_mns=metcon_false_mns,
                metcon_false_desc_ids=metcon_false_desc_ids,
                all_mei_ids=all_mei_ids,
            ):
                suppressed["metcon_false_duration"] += 1
                continue
            if (
                item.get("stage") == "musical_lint"
                and item.get("severity") != "error"
                and item.get("check") in SOFT_LINT_VERIFY_ONCE_CHECKS
            ):
                skey = _soft_lint_key(sys_no, item)
                if soft_lint_max_verify_rounds >= 0 and verify_counts.get(skey, 0) >= soft_lint_max_verify_rounds:
                    suppressed["soft_lint_capped"] += 1
                    continue
                prompted_soft_lint_keys.add(skey)
            reasons.append(
                f"{item['stage']}/{item['check']} m.{item['measure_n']} "
                f"st.{item['staff_n']} l.{item['layer_n']}: {item['message']}"
            )
        for art in residual_artifacts.get(sys_no, []):
            if art.get("kind") == "unresolved_placeholder":
                blocking_systems.add(sys_no)
            reasons.append(f"{art['kind']}: {art['message']}")
        if retry_low_confidence and sys_no in low_conf_systems:
            reasons.append("agent_low_confidence: at least one measure marked confidence=low")
        if reasons:
            retry_reasons[str(sys_no)] = reasons

    return {
        "retry_reasons": retry_reasons,
        "systems_needing_retry": sorted(int(k) for k in retry_reasons.keys()),
        "blocking_systems": sorted(blocking_systems),
        "suppressed_retry_warnings": suppressed,
        "prompted_soft_lint_keys": sorted(prompted_soft_lint_keys),
        "soft_lint_verify_counts": dict(sorted(verify_counts.items())),
    }


def main() -> int:
    ensure_c_locale()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--page", type=int, default=None, help="BSB image number (e.g. 25)")
    ap.add_argument("--unit", default=None, help="Optional unit_id / stem key in stage0_manifest.json (overrides --page lookup)")
    ap.add_argument("--stage0-dir", required=True, help="Stage 0 directory with stage0_manifest.json")
    ap.add_argument("--base-mei", required=True, help="Input MEI before applying this round's edits")
    ap.add_argument("--system-edits-json", required=True, help="JSON mapping system number -> agent result dict")
    ap.add_argument("--out-mei", required=True, help="Output MEI path")
    ap.add_argument("--out-dir", required=True, help="Directory for renders, gate JSON, bundles, and summary")
    ap.add_argument("--round-label", default="iter1", help="Label for output artifacts (e.g. iter1, iter2)")
    ap.add_argument(
        "--prior-summary",
        default=None,
        help="Optional previous-round *_summary.json used to cap soft musical_lint retries to 1 verify round",
    )
    ap.add_argument(
        "--soft-lint-max-verify-rounds",
        type=int,
        default=0,
        help="Max verify rounds for octave_displacement/same_staff_unison warnings (default: 0 routes them to the review queue; <0 disables cap)",
    )
    ap.add_argument(
        "--no-retry-low-confidence",
        action="store_true",
        help="Do not retry systems solely because a measure was marked confidence=low (still recorded in the review queue)",
    )
    args = ap.parse_args()

    stage0_dir = Path(args.stage0_dir).resolve()
    manifest = json.loads((stage0_dir / "stage0_manifest.json").read_text(encoding="utf-8"))
    if args.unit:
        page_rec = next(
            (p for p in manifest["pages"] if p.get("unit_id") == args.unit or p.get("bsb_stem") == args.unit),
            None,
        )
        if page_rec is None:
            raise SystemExit(f"Unit {args.unit!r} not found in {stage0_dir / 'stage0_manifest.json'}")
    elif args.page is not None:
        page_rec = next((p for p in manifest["pages"] if int(p["bsb_image_number"]) == args.page), None)
        if page_rec is None:
            raise SystemExit(f"Page {args.page} not found in {stage0_dir / 'stage0_manifest.json'}")
    else:
        raise SystemExit("Either --page or --unit must be provided")

    if page_rec.get("alignment_needs_review") is True or page_rec.get("stage2_ready") is False:
        review = page_rec.get("alignment_review_json") or "the Stage 0 alignment diagnostics"
        raise SystemExit(f"Unit {args.unit or args.page} needs alignment review ({review}). Rerun Stage 0 with --alignment-override.")

    bsb_stem = page_rec["bsb_stem"]
    unit_stem = page_rec.get("unit_id") or bsb_stem
    printed_page = int(page_rec["printed_page"])
    zone_systems = page_rec["zone_systems"]
    facs_crops = page_rec.get("facs_crops")
    staff_roles = page_rec.get("staff_roles")
    system_offset = int(page_rec.get("system_offset", 0))

    base_mei = Path(args.base_mei).absolute()
    out_mei = Path(args.out_mei).absolute()
    out_dir = Path(args.out_dir).absolute()
    out_dir.mkdir(parents=True, exist_ok=True)
    render_dir = out_dir / f"crops_{args.round_label}"

    if base_mei.resolve() == out_mei.resolve():
        ap.error("Stage 2 round requires separate input and output MEIs")
    receipt_path = out_dir / f"{unit_stem}_{args.round_label}_receipt.json"
    receipt_path.unlink(missing_ok=True)
    (out_dir / f"{unit_stem}_stage2_receipt.json").unlink(missing_ok=True)
    edits_path = Path(args.system_edits_json).absolute()
    input_sha256 = sha256_file(base_mei)
    edits_sha256 = sha256_file(edits_path)
    system_edits_raw = json.loads(edits_path.read_bytes())
    base_root = ET.fromstring(base_mei.read_text(encoding="utf-8").encode("utf-8"))

    # Step 1: Per-measure patch isolation with rolling XML state. One bad bar must
    # not discard valid sibling edits in the same system.
    patch_errors: dict[int, str] = {}
    measure_patch_errors: list[dict[str, Any]] = []
    valid_ops: list[dict[str, Any]] = []
    valid_measure_batches: list[tuple[int, str, list[dict[str, Any]]]] = []
    ops_per_system: dict[int, int] = {}
    low_conf_systems: set[int] = set()
    working_root = copy.deepcopy(base_root)

    for sys_key in sorted(system_edits_raw.keys(), key=lambda k: int(k)):
        sys_no = int(sys_key)
        payload = system_edits_raw[sys_key] or {}
        sys_ops_count = 0
        sys_fail_msgs: list[str] = []
        for m in payload.get("measures", []):
            if m.get("confidence") == "low":
                low_conf_systems.add(sys_no)
            m_ops, malformed_err = measure_ops_or_error(m)
            if malformed_err:
                measure_patch_errors.append({
                    "system": sys_no,
                    "measure_id": m.get("measure_id"),
                    "measure_n": m.get("measure_n"),
                    "error": malformed_err,
                })
                sys_fail_msgs.append(f"m.{m.get('measure_n')}: {malformed_err}")
                continue
            m_ops = list(m_ops or [])
            sys_ops_count += len(m_ops)
            if not m_ops:
                continue
            trial = copy.deepcopy(working_root)
            try:
                trial, _applied = apply_patch_ops(trial, m_ops, enforce_conservation="stage2")
            except (PatchError, DSLSyntaxError, ValueError, KeyError) as exc:
                err = f"{type(exc).__name__}: {exc}"
                measure_patch_errors.append({
                    "system": sys_no,
                    "measure_id": m.get("measure_id"),
                    "measure_n": m.get("measure_n"),
                    "error": err,
                })
                sys_fail_msgs.append(f"m.{m.get('measure_n')}: {err}")
                continue
            working_root = trial
            valid_ops.extend(m_ops)
            valid_measure_batches.append((sys_no, str(m.get("measure_id") or ""), m_ops))
        ops_per_system[sys_no] = sys_ops_count
        if sys_fail_msgs:
            patch_errors[sys_no] = "; ".join(sys_fail_msgs)

    # Combined apply on the original base so cross-measure tie reconciliation cannot crash later.
    if valid_ops:
        try:
            apply_patch_ops(copy.deepcopy(base_root), valid_ops, enforce_conservation="stage2")
        except (PatchError, DSLSyntaxError, ValueError, KeyError):
            rebuilt_ops: list[dict[str, Any]] = []
            rebuilt_batches: list[tuple[int, str, list[dict[str, Any]]]] = []
            for sys_no, mid, m_ops in valid_measure_batches:
                try:
                    apply_patch_ops(copy.deepcopy(base_root), rebuilt_ops + m_ops, enforce_conservation="stage2")
                except (PatchError, DSLSyntaxError, ValueError, KeyError) as exc:
                    err = f"{type(exc).__name__}: {exc}"
                    measure_patch_errors.append({
                        "system": sys_no,
                        "measure_id": mid,
                        "error": f"combined_apply: {err}",
                    })
                    prev = patch_errors.get(sys_no, "")
                    patch_errors[sys_no] = f"{prev}; m.{mid}: combined_apply: {err}".strip("; ")
                    continue
                rebuilt_ops.extend(m_ops)
                rebuilt_batches.append((sys_no, mid, m_ops))
            valid_ops = rebuilt_ops
            valid_measure_batches = rebuilt_batches

    # Step 2: Apply all valid ops in one batch so cross-system ties reconcile automatically.
    apply_summary = apply_patch_file(
        base_mei,
        valid_ops,
        mei_out=out_mei,
        strip_ppq=True,
        regen_accid_ges=True,
        enforce_conservation="stage2",
    )

    # Step 3: Run deterministic gate + render updated Verovio PNG system/measure crops.
    gate_report = run_deterministic_gate(
        out_mei,
        schematron_cache_dir=out_dir / ".schematron_cache",
        staff_roles=staff_roles,
        page_mode=True,
        expected_pages=1,
        expected_systems=len(zone_systems),
        render_dir=render_dir,
        render_prefix=f"{unit_stem}_{args.round_label}",
        fix_accid_ges=False,
    )
    gate_path = out_dir / f"{unit_stem}_{args.round_label}_gate.json"
    gate_path.write_text(json.dumps(gate_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Step 4: Rebuild per-system bundles with fresh Verovio crops and fresh gate diagnostics.
    verovio_crops = gate_report.get("verovio")
    bundles = build_page_system_bundles(
        out_mei,
        printed_page=printed_page,
        bsb_stem=bsb_stem,
        zone_systems=zone_systems,
        facs_crops=facs_crops,
        verovio_crops=verovio_crops,
        gate_report=gate_report,
        system_offset=system_offset,
    )
    bundles_path = out_dir / f"{unit_stem}_{args.round_label}_bundles.json"
    bundles_path.write_text(json.dumps(bundles, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Step 5: Compute per-system retry reasons (ignoring @metcon='false' duration warnings
    # and capping soft musical_lint checks to 1 verify round).
    residual_artifacts = _scan_residual_artifacts(
        out_mei,
        zone_systems,
        stage0_mei=Path(page_rec["stage0_mei"]) if page_rec.get("stage0_mei") else None,
        rewritten_ids={
            op["measure_id"] for op in valid_ops
            if op["op"] in ("replace_measure_dsl", "replace_layer_dsl", "replace_with_mrest")
        },
    )
    gate_by_sys = _map_warnings_to_systems(gate_report, bundles)
    metcon_false_mids, metcon_false_mns, metcon_false_desc_ids, all_mei_ids = _collect_metcon_false_targets(out_mei)
    prior_summary = (
        json.loads(Path(args.prior_summary).read_text(encoding="utf-8"))
        if args.prior_summary and Path(args.prior_summary).is_file()
        else None
    )
    executed_systems = {int(k) for k in system_edits_raw.keys() if str(k).isdigit()}
    soft_lint_verify_counts = compute_soft_lint_verify_counts(prior_summary, executed_systems)

    retry_info = classify_retry_systems(
        num_systems=len(zone_systems),
        gate_by_sys=gate_by_sys,
        residual_artifacts=residual_artifacts,
        patch_errors=patch_errors,
        low_conf_systems=low_conf_systems,
        metcon_false_mids=metcon_false_mids,
        metcon_false_mns=metcon_false_mns,
        metcon_false_desc_ids=metcon_false_desc_ids,
        all_mei_ids=all_mei_ids,
        soft_lint_verify_counts=soft_lint_verify_counts,
        soft_lint_max_verify_rounds=args.soft_lint_max_verify_rounds,
        retry_low_confidence=not args.no_retry_low_confidence,
    )
    retry_reasons = retry_info["retry_reasons"]

    prior_items: list[dict[str, Any]] = []
    if prior_summary and prior_summary.get("review_queue_json"):
        prior_q_path = Path(prior_summary["review_queue_json"])
        if prior_q_path.is_file():
            try:
                loaded = json.loads(prior_q_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = []
            if isinstance(loaded, list):
                prior_items = [item for item in loaded if isinstance(item, dict)]
    review_queue = build_review_queue(
        prior_items=prior_items,
        executed_systems=executed_systems,
        system_edits_raw=system_edits_raw,
        gate_by_sys=gate_by_sys,
        bundles=bundles,
    )
    review_queue_path = out_dir / f"{unit_stem}_{args.round_label}_review_queue.json"
    atomic_write_json(review_queue_path, review_queue)

    # Also catch page-level blocking errors (sys_no == 0).
    page_blocking = [
        f"{item['stage']}/{item['check']}: {item['message']}"
        for item in gate_by_sys.get(0, [])
        if item.get("severity") == "error"
    ]

    camat_warnings = [w for w in gate_report.get("warnings", []) if w.get("stage") == "camat_consistency"]
    lint_warnings = [w for w in gate_report.get("warnings", []) if w.get("stage") == "musical_lint"]

    accepted_ops_path = out_dir / f"{unit_stem}_{args.round_label}_accepted_ops.json"
    atomic_write_json(accepted_ops_path, valid_ops)
    if input_sha256 != sha256_file(base_mei) or edits_sha256 != sha256_file(edits_path):
        raise RuntimeError(f"Stage 2 round inputs changed: {unit_stem} {args.round_label}")
    fingerprints = {
        "input_sha256": input_sha256,
        "edits_sha256": edits_sha256,
        "accepted_ops_count": len(valid_ops),
        "accepted_ops_sha256": sha256_json(valid_ops),
        "output_sha256": sha256_file(out_mei),
        "gate_report_sha256": sha256_file(gate_path),
    }
    summary = {
        **fingerprints,
        "bsb_stem": bsb_stem,
        "unit_id": unit_stem,
        "round_label": args.round_label,
        "out_mei": str(out_mei),
        "gate_json": str(gate_path),
        "bundles_json": str(bundles_path),
        "ops_applied": apply_summary["ops_applied"],
        "ops_per_system": {str(k): v for k, v in ops_per_system.items()},
        "patch_errors": {str(k): v for k, v in patch_errors.items()},
        "measure_patch_errors": measure_patch_errors,
        "review_queue_json": str(review_queue_path),
        "review_queue_count": len(review_queue),
        "accid_ges": apply_summary["accid_ges"],
        "gate_passed": gate_report["passed"],
        "blocking_error_count": gate_report["blocking_error_count"],
        "camat_warning_count": len(camat_warnings),
        "musical_lint_warning_count": len(lint_warnings),
        "residual_space_systems": [
            s for s, items in residual_artifacts.items() if any(i["kind"] == "residual_space" for i in items)
        ],
        "residual_artic_systems": [
            s for s, items in residual_artifacts.items() if any(i["kind"] == "residual_artic" for i in items)
        ],
        "page_blocking_errors": page_blocking,
        "blocking_systems": retry_info["blocking_systems"],
        "suppressed_retry_warnings": retry_info["suppressed_retry_warnings"],
        "prompted_soft_lint_keys": retry_info["prompted_soft_lint_keys"],
        "soft_lint_verify_counts": retry_info["soft_lint_verify_counts"],
        "systems_needing_retry": retry_info["systems_needing_retry"],
        "retry_reasons": retry_reasons,
    }
    summary_path = out_dir / f"{unit_stem}_{args.round_label}_summary.json"
    atomic_write_json(summary_path, summary)
    receipt = build_stage2_round_receipt(
        unit_id=unit_stem, round_label=args.round_label, root=SCRIPTS_DIR.parent,
        status="verified" if gate_report["passed"] else "failed",
        artifacts={"input": base_mei, "edits": edits_path, "accepted_ops": accepted_ops_path,
                   "output": out_mei, "gate": gate_path, "summary": summary_path, "bundles": bundles_path,
                   "review_queue": review_queue_path},
        **fingerprints,
    )
    write_receipt(receipt_path, receipt)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
