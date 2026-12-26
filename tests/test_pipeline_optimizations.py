"""Tests for the 6 Pre-Part-II pipeline optimizations:

1. Ignore @metcon="false" duration warnings in stage2_apply_and_gate.py
2. Cap octave_displacement / same_staff_unison retries to 1 verify round
3. Safe Round>=2 no-op stop in Stage 2 workflows
4. Whole-work Stage 2 repair workflow & stdlib workflow helpers
5. Isolated Stage 3b zoomed-PNG adjudication batching & patch-plan aggregation
6. Bundled post-Stage-3 finalization in scripts/publish_work.py
"""
from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import publish_work as pw
import stage2_apply_and_gate as s2g
from ai_editorial_loop import stage2_workflow_common as s2c
from ai_editorial_loop import stage3_adjudication_common as s3c

from edition_pipeline.exceptions import ReceiptVerificationError, ReplayMismatchError
from edition_pipeline.fingerprints import sha256_file, sha256_json
from edition_pipeline.receipts import build_stage2_round_receipt, verify_stage2_receipt, verify_stage3b_receipt, write_receipt


def write_stage2_round(root, out_dir, unit, stage0, data, *, label="iter1", passed=True, retries=None):
    """Write a small but fully bound Stage 2 round for workflow and publication tests."""
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"{unit}_{label}"
    files = {"input": stage0, "output": out_dir / f"{prefix}.mei"}
    for role in ("edits", "accepted_ops", "gate", "summary", "bundles"):
        files[role] = out_dir / f"{prefix}_{role}.json"
    for role, value in (("edits", {}), ("accepted_ops", []), ("gate", {"passed": passed}), ("bundles", [])):
        files[role].write_text(json.dumps(value), encoding="utf-8")
    files["output"].write_bytes(data)
    fingerprints = {
        "input_sha256": sha256_file(stage0), "edits_sha256": sha256_file(files["edits"]),
        "accepted_ops_count": 0, "accepted_ops_sha256": sha256_json([]),
        "output_sha256": sha256_file(files["output"]), "gate_report_sha256": sha256_file(files["gate"]),
    }
    summary = {
        **fingerprints, "unit_id": unit, "round_label": label, "out_mei": str(files["output"]),
        "gate_json": str(files["gate"]), "ops_applied": 0, "gate_passed": passed,
        "blocking_error_count": int(not passed), "systems_needing_retry": retries or [],
    }
    files["summary"].write_text(json.dumps(summary), encoding="utf-8")
    receipt = build_stage2_round_receipt(
        root=root, unit_id=unit, round_label=label, artifacts=files,
        status="verified" if passed else "failed", **fingerprints,
    )
    write_receipt(out_dir / f"{prefix}_receipt.json", receipt)
    return files["output"], summary


# ---------------------------------------------------------------------------
# Optimization 1 & 2: @metcon="false" filter & soft-lint 1-verify-round cap
# ---------------------------------------------------------------------------

def test_metcon_false_duration_warnings_ignored_but_normal_and_non_duration_retained(tmp_path: Path) -> None:
    mei = tmp_path / "sample.mei"
    mei.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<mei xmlns="http://www.music-encoding.org/ns/mei">\n'
        '  <music><body><mdiv><score><section>\n'
        '    <measure xml:id="m1" n="1" metcon="false">\n'
        '      <staff n="1"><layer xml:id="m1_s1_l1" n="1"/></staff>\n'
        '    </measure>\n'
        '    <measure xml:id="m2" n="2">\n'
        '      <staff n="1"><layer xml:id="m2_s1_l1" n="1"/></staff>\n'
        '    </measure>\n'
        '  </section></score></mdiv></body></music>\n'
        '</mei>\n',
        encoding="utf-8",
    )
    mids, mns, desc_ids, all_ids = s2g._collect_metcon_false_targets(mei)
    assert mids == {"m1"}
    assert mns == {"1"}
    assert {"m1", "m1_s1_l1"} <= desc_ids
    assert "m2_s1_l1" not in desc_ids

    bundles = [
        {"system": 1, "measures": [{"measure_id": "m1", "measure_n": "1"}]},
        {"system": 2, "measures": [{"measure_id": "m2", "measure_n": "2"}]},
    ]
    gate_report = {
        "blocking_errors": [],
        "warnings": [
            # Suppressed: duration warning on @metcon="false" measure m1
            {
                "stage": "camat_consistency",
                "severity": "warning",
                "check": "layer_duration_underfull",
                "xml_id": "m1_s1_l1",
                "measure_n": "1",
                "staff_n": "1",
                "layer_n": "1",
                "message": "Layer is underfull against the active meter.",
                "context": 'Measure carries @metcon="false"; intentional anacrusis.',
            },
            # Ignored info item (never triggers retry)
            {
                "stage": "camat_consistency",
                "severity": "info",
                "check": "missing_instrdef",
                "xml_id": "sdef1",
                "measure_n": "1",
                "message": "No instrDef",
            },
            # Retained: duration warning on normal measure m2 (no @metcon="false")
            {
                "stage": "camat_consistency",
                "severity": "warning",
                "check": "layer_duration_overfull",
                "xml_id": "m2_s1_l1",
                "measure_n": "2",
                "staff_n": "1",
                "layer_n": "1",
                "message": "Layer is overfull against the active meter.",
                "context": "",
            },
        ],
    }
    gate_by_sys = s2g._map_warnings_to_systems(gate_report, bundles)
    res = s2g.classify_retry_systems(
        num_systems=2,
        gate_by_sys=gate_by_sys,
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=mids,
        metcon_false_mns=mns,
        metcon_false_desc_ids=desc_ids,
        all_mei_ids=all_ids,
    )
    assert res["systems_needing_retry"] == [2]
    assert res["suppressed_retry_warnings"]["metcon_false_duration"] == 1
    assert "1" not in res["retry_reasons"]
    assert any("layer_duration_overfull" in r for r in res["retry_reasons"]["2"])

    # Adversarial control 1: non-duration warning on @metcon="false" m1 is NOT suppressed
    gate_report_non_dur = {
        "blocking_errors": [
            {
                "stage": "camat_consistency",
                "severity": "error",
                "check": "broken_internal_reference",
                "measure_id": "m1",
                "measure_n": "1",
                "message": "Broken tie ref",
            }
        ],
        "warnings": [],
    }
    res2 = s2g.classify_retry_systems(
        num_systems=2,
        gate_by_sys=s2g._map_warnings_to_systems(gate_report_non_dur, bundles),
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=mids,
        metcon_false_mns=mns,
        metcon_false_desc_ids=desc_ids,
        all_mei_ids=all_ids,
    )
    assert res2["systems_needing_retry"] == [1]
    assert res2["blocking_systems"] == [1]

    # Adversarial control 2: an xml_id belonging to normal measure m2 is NOT suppressed even if measure_n collides
    colliding_item = {
        "stage": "camat_consistency",
        "severity": "warning",
        "check": "layer_duration_underfull",
        "xml_id": "m2_s1_l1",
        "measure_n": "1",
        "context": "",
    }
    assert not s2g._is_metcon_false_duration_warning(
        colliding_item,
        metcon_false_mids=mids,
        metcon_false_mns=mns,
        metcon_false_desc_ids=desc_ids,
        all_mei_ids=all_ids,
    )


def test_real_data_courante_00076_metcon_false_suppresses_all_wasted_retries() -> None:
    """Replay real Part I Courante 00076 iter1 gate report: all 12 @metcon='false' warnings suppress."""
    gate_path = ROOT / "validation/runs/part1_08_courante/stage2/bsb00023110_00076_iter1_gate.json"
    mei_path = ROOT / "validation/runs/part1_08_courante/stage2/bsb00023110_00076_iter1.mei"
    bundles_path = ROOT / "validation/runs/part1_08_courante/stage2/bsb00023110_00076_iter1_bundles.json"
    if not (gate_path.is_file() and mei_path.is_file() and bundles_path.is_file()):
        pytest.skip("Part I Courante stage2 run artifacts not present")

    gate_report = json.loads(gate_path.read_text(encoding="utf-8"))
    bundles = json.loads(bundles_path.read_text(encoding="utf-8"))
    mids, mns, desc_ids, all_ids = s2g._collect_metcon_false_targets(mei_path)
    gate_by_sys = s2g._map_warnings_to_systems(gate_report, bundles)
    res = s2g.classify_retry_systems(
        num_systems=len(bundles),
        gate_by_sys=gate_by_sys,
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=mids,
        metcon_false_mns=mns,
        metcon_false_desc_ids=desc_ids,
        all_mei_ids=all_ids,
    )
    assert res["suppressed_retry_warnings"]["metcon_false_duration"] == 12
    assert res["systems_needing_retry"] == []


def test_soft_lint_capped_to_one_verify_round_with_new_finding_control() -> None:
    bundles = [
        {"system": 1, "measures": [{"measure_id": "m1", "measure_n": "1"}, {"measure_id": "m2", "measure_n": "2"}]},
        {"system": 2, "measures": [{"measure_id": "m3", "measure_n": "3"}]},
    ]
    r1_gate = {
        "blocking_errors": [],
        "warnings": [
            {
                "stage": "musical_lint",
                "severity": "warning",
                "check": "octave_displacement",
                "measure_n": "1",
                "staff_n": "2",
                "message": "F3 -> E2 -> G3",
            },
            {
                "stage": "musical_lint",
                "severity": "warning",
                "check": "same_staff_unison",
                "measure_n": "3",
                "staff_n": "2",
                "message": "Unison G3",
            },
        ],
    }

    # Round 1: both systems get prompted for their 1 verify round.
    r1 = s2g.classify_retry_systems(
        num_systems=2,
        gate_by_sys=s2g._map_warnings_to_systems(r1_gate, bundles),
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=set(),
        metcon_false_mns=set(),
        metcon_false_desc_ids=set(),
        soft_lint_verify_counts={},
        soft_lint_max_verify_rounds=1,
    )
    assert r1["systems_needing_retry"] == [1, 2]
    assert set(r1["prompted_soft_lint_keys"]) == {
        "1|octave_displacement|1|2",
        "2|same_staff_unison|3|2",
    }

    # Round 2: suppose ONLY system 1 actually ran (system 2 was not executed) AND system 1 still has
    # m.1 octave_displacement PLUS a brand-new octave_displacement on m.2 AND final_barline_inside_work.
    r2_counts = s2g.compute_soft_lint_verify_counts(r1, executed_systems={1})
    assert r2_counts == {"1|octave_displacement|1|2": 1}

    r2_gate = {
        "blocking_errors": [],
        "warnings": [
            *r1_gate["warnings"],
            {
                "stage": "musical_lint",
                "severity": "warning",
                "check": "octave_displacement",
                "measure_n": "2",
                "staff_n": "2",
                "message": "newly introduced leap",
            },
            {
                "stage": "musical_lint",
                "severity": "warning",
                "check": "final_barline_inside_work",
                "measure_n": "1",
                "staff_n": "",
                "message": "right='end' before end",
            },
        ],
    }
    r2 = s2g.classify_retry_systems(
        num_systems=2,
        gate_by_sys=s2g._map_warnings_to_systems(r2_gate, bundles),
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=set(),
        metcon_false_mns=set(),
        metcon_false_desc_ids=set(),
        soft_lint_verify_counts=r2_counts,
        soft_lint_max_verify_rounds=1,
    )
    # m.1 octave_displacement was capped; m.2 octave_displacement + final_barline_inside_work remain;
    # system 2 was NOT executed in Round 2 so its same_staff_unison was NOT prematurely capped.
    assert r2["suppressed_retry_warnings"]["soft_lint_capped"] == 1
    assert r2["systems_needing_retry"] == [1, 2]
    assert not any("octave_displacement m.1 " in msg for msg in r2["retry_reasons"]["1"])
    assert any("octave_displacement m.2 " in msg for msg in r2["retry_reasons"]["1"])
    assert any("final_barline_inside_work" in msg for msg in r2["retry_reasons"]["1"])

    # Round 3: both systems ran in Round 2 (m.2 and m.3); if only those soft lints remain, both cap cleanly.
    r3_counts = s2g.compute_soft_lint_verify_counts(r2, executed_systems={1, 2})
    r3 = s2g.classify_retry_systems(
        num_systems=2,
        gate_by_sys=s2g._map_warnings_to_systems(r1_gate, bundles),
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=set(),
        metcon_false_mns=set(),
        metcon_false_desc_ids=set(),
        soft_lint_verify_counts=r3_counts,
        soft_lint_max_verify_rounds=1,
    )
    assert r3["systems_needing_retry"] == []
    assert r3["suppressed_retry_warnings"]["soft_lint_capped"] == 2


# ---------------------------------------------------------------------------
# Optimization 3 & 4: Stage 2 no-op stop & whole-work workflow helpers
# ---------------------------------------------------------------------------

def test_compute_next_round_systems_noop_stop_and_safety_guards() -> None:
    prior_summary = {
        "retry_reasons": {
            "1": ["musical_lint/final_barline_inside_work m.12 st. l.: right='end'"],
            "2": ["camat_consistency/layer_duration_underfull m.4 st.1 l.1: underfull"],
            "3": ["relaxng/relaxng: bad attr"],
            "4": ["PATCH_ERROR: bad token"],
            "5": ["musical_lint/octave_displacement m.2 st.2 l.: leap"],
        }
    }
    summary = {
        "systems_needing_retry": [1, 2, 3, 4, 5],
        "ops_per_system": {"1": 0, "2": 2, "3": 0, "4": 0, "5": 0},
        "blocking_systems": [3],
        "patch_errors": {"4": "DSLSyntaxError: bad token"},
        "retry_reasons": {
            "1": ["musical_lint/final_barline_inside_work m.12 st. l.: right='end'"],
            "2": ["camat_consistency/layer_duration_underfull m.4 st.1 l.1: underfull"],
            "3": ["relaxng/relaxng: bad attr"],
            "4": ["PATCH_ERROR: bad token"],
            # System 5 has a BRAND-NEW warning not present in prior_summary -> MUST NOT no-op-stop!
            "5": [
                "musical_lint/octave_displacement m.2 st.2 l.: leap",
                "camat_consistency/layer_duration_overfull m.3 st.1 l.1: newly introduced",
            ],
        },
        "gate_passed": False,
    }
    # Round 1: NEVER no-op-stops even when ops == 0.
    nxt1, stopped1 = s2c.compute_next_round_systems(
        summary, round_num=1, attempted_systems=[1, 2, 3, 4, 5], prior_summary=prior_summary
    )
    assert nxt1 == [1, 2, 3, 4, 5]
    assert stopped1 == []

    # Round 2: System 1 (0 ops, warning-only, exact same reason as prior round) stops;
    # System 2 (2 ops), System 3 (blocking), System 4 (patch error), and System 5 (new reason) MUST continue!
    nxt2, stopped2 = s2c.compute_next_round_systems(
        summary, round_num=2, attempted_systems=[1, 2, 3, 4, 5], prior_summary=prior_summary
    )
    assert stopped2 == [1]
    assert nxt2 == [2, 3, 4, 5]


def test_stage2_manifest_selection_resume_and_finalize(tmp_path: Path) -> None:
    manifest = {
        "pages": [
            {"bsb_image_number": 98, "bsb_stem": "bsb00023110_00098", "unit_id": "canon_01", "stage2_ready": True},
            {"bsb_image_number": 98, "bsb_stem": "bsb00023110_00098", "unit_id": "canon_02", "stage2_ready": True},
            {"bsb_image_number": 109, "bsb_stem": "bsb00023110_00109", "stage2_ready": True},
            {"bsb_image_number": 110, "bsb_stem": "bsb00023110_00110", "stage2_ready": True, "unit_id": "u_110"},
            {"bsb_image_number": 111, "bsb_stem": "bsb00023110_00111", "alignment_needs_review": True, "stage2_ready": False},
        ]
    }
    # Multi-unit page: pages=[98] selects ALL sibling units; duplicate page numbers dedupe cleanly.
    sel_multi = s2c.select_manifest_units(manifest, pages=[98, 109, 109])
    assert [r.get("unit_id") or r["bsb_stem"] for r in sel_multi] == ["canon_01", "canon_02", "bsb00023110_00109"]
    # Single-page selector rejects ambiguous multi-unit page when unit is omitted.
    with pytest.raises(RuntimeError, match="has 2 units"):
        s2c.select_manifest_units(manifest, page=98)

    sel = s2c.select_manifest_units(manifest, pages=[109, 110])
    assert [r["bsb_image_number"] for r in sel] == [109, 110]
    assert [r["bsb_stem"] for r in s2c.select_manifest_units(manifest, units=["u_110", "u_110"])] == ["bsb00023110_00110"]
    with pytest.raises(RuntimeError, match="needs alignment review"):
        s2c.select_manifest_units(manifest, pages=[111])

    out_dir = tmp_path / "stage2"
    unit = "bsb00023110_00109"
    stage0 = tmp_path / "stage0.mei"
    data = b"<mei/>\r\n"
    stage0.write_bytes(data)
    iter1, summary1 = write_stage2_round(tmp_path, out_dir, unit, stage0, data, retries=[2])
    iter2, summary2 = write_stage2_round(tmp_path, out_dir, unit, iter1, data, label="iter2", retries=[2])
    kwargs = {"bsb_stem": unit, "unit_stem": unit, "page_num": 109,
              "stage0_mei": stage0, "model": "recorded", "root": tmp_path}
    resume = {"root": tmp_path, "stage0_mei": stage0, "model": "recorded"}
    receipt_path = out_dir / f"{unit}_stage2_receipt.json"
    canonical = out_dir / f"{unit}_stage2.mei"
    incomplete = out_dir / f"{unit}_stage2_incomplete.mei"

    rep = s2c.finalize_page_stage2(
        out_dir, **kwargs, current_mei=iter2, history=[summary1, summary2],
        last_summary=summary2, active_systems=[], noop_stopped_systems={2},
    )
    assert rep["converged"] is False
    assert rep["completed"] is True
    assert rep["stopped_reason"] == "noop_stop"
    assert rep["noop_stopped_systems"] == [2]
    assert verify_stage2_receipt(receipt_path, root=tmp_path)["status"] == "completed_with_review"
    assert canonical.read_bytes() == data
    assert s2c.is_unit_already_converged(out_dir, unit, **resume) is not None

    rep_incomplete = s2c.finalize_page_stage2(
        out_dir, **kwargs, current_mei=iter2, history=[summary1, summary2],
        last_summary=summary2, active_systems=[2], noop_stopped_systems=set(),
    )
    assert rep_incomplete["completed"] is False
    assert rep_incomplete["stopped_reason"] == "max_rounds"
    assert Path(rep_incomplete["final_mei"]) == incomplete
    assert incomplete.read_bytes() == data
    assert not canonical.exists()
    assert verify_stage2_receipt(receipt_path, root=tmp_path, require_completed=False)["status"] == "incomplete"
    assert s2c.is_unit_already_converged(out_dir, unit, **resume) is None

    iter1, summary1 = write_stage2_round(tmp_path, out_dir, unit, stage0, data)
    rep_clean = s2c.finalize_page_stage2(
        out_dir, **kwargs, current_mei=iter1, history=[summary1],
        last_summary=summary1, active_systems=[], noop_stopped_systems=set(),
    )
    assert rep_clean["converged"] and rep_clean["completed"]
    assert rep_clean["stopped_reason"] == "clean"
    assert not incomplete.exists()

    iter1, summary1 = write_stage2_round(tmp_path, out_dir, unit, stage0, data, passed=False)
    rep_block = s2c.finalize_page_stage2(
        out_dir, **kwargs, current_mei=iter1, history=[summary1],
        last_summary=summary1, active_systems=[], noop_stopped_systems=set(),
    )
    assert rep_block["completed"] is False
    assert rep_block["stopped_reason"] == "page_blocking_error"
    assert not canonical.exists()
    assert verify_stage2_receipt(receipt_path, root=tmp_path, require_completed=False)["status"] == "failed"
    with pytest.raises(ReceiptVerificationError, match="failed"):
        verify_stage2_receipt(receipt_path, root=tmp_path)

    legacy = dict(rep_clean)
    legacy.pop("unit_id")
    compact = s2c.compact_page_outcome(legacy, skipped=True)
    assert compact["unit_id"] == unit
    assert compact["skipped"] is True


def test_workflow_scripts_parse_and_common_modules_are_pure_stdlib() -> None:
    """Verify all workflow scripts compile with top-level await and common helpers import under system python3."""
    for wf in (
        ROOT / "scripts/workflows/stage2_page_repair.py",
        ROOT / "scripts/workflows/stage2_work_repair.py",
        ROOT / "scripts/workflows/stage3_visual_audit.py",
        ROOT / "scripts/workflows/stage3_adjudicate_findings.py",
    ):
        src = wf.read_text(encoding="utf-8")
        compile(src, str(wf), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)

    sys_py = shutil.which("python3")
    if sys_py:
        proc = subprocess.run(
            [
                sys_py,
                "-S", "-c",
                "import sys; sys.path.insert(0, 'scripts'); "
                "import edition_pipeline, edition_pipeline.exceptions, edition_pipeline.fingerprints; "
                "import edition_pipeline.receipts, edition_pipeline.ledger, edition_pipeline.audit_trail; "
                "assert 'edition_pipeline.replay' not in sys.modules; "
                "import ai_editorial_loop.stage2_workflow_common as a; "
                "import ai_editorial_loop.stage3_adjudication_common as b; "
                "print('STDLIB_OK', bool(a.SYSTEM_REPAIR_SCHEMA), bool(b.ADJUDICATION_SCHEMA))",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "STDLIB_OK True True" in proc.stdout


# ---------------------------------------------------------------------------
# Optimization 5: Isolated Stage 3b zoomed-PNG adjudication
# ---------------------------------------------------------------------------

def test_stage3_adjudication_real_data_grouping_neighbors_and_aggregation(tmp_path: Path) -> None:
    s3_dir = ROOT / "validation/runs/part1_13_ich_ruf_zu_dir/stage3"
    s2_dir = ROOT / "validation/runs/part1_13_ich_ruf_zu_dir/stage2"
    if not (s3_dir / "stage3_audit_findings.json").is_file():
        pytest.skip("Part I No. 13 Stage 3 artifacts not present")

    slices = s3c.load_stage3_findings(s3_dir)
    bundle_idx = s3c.load_stage2_bundle_index(s2_dir, s3_dir)
    batches, total_findings = s3c.build_adjudication_batches(slices, bundle_idx, batch_size=8)
    assert total_findings >= 3
    assert batches

    # Verify bsb00023110_00095 m.26 (pitch + tie) merged into ONE measure-group with prev/next tie neighbors.
    m26 = next(
        m for b in batches for m in b["measures"]
        if b["stem"] == "bsb00023110_00095" and m["measure_n"] == "26"
    )
    assert len(m26["findings"]) == 2
    assert m26["facs_measure_png"]
    assert m26["verovio_measure_png"]
    assert m26["dsl_with_ids"]
    rel_ns = {nb["relation"]: nb["measure_n"] for nb in m26["neighbor_crops"]}
    assert rel_ns == {"prev": "25", "next": "27"}

    # Fallback packet parser works even with stage2_dir=None when explicitly enabled.
    pkt_idx = s3c.load_stage2_bundle_index(None, s3_dir, allow_packet_fallback=True)
    assert "bsb00023110_00095" in pkt_idx
    assert "26" in pkt_idx["bsb00023110_00095"]["by_mn"]
    assert s3c.load_stage2_bundle_index(None, s3_dir) == {}

    # Verify batch chunking and aggregation safety (false_positive ops dropped; escalations preserved).
    small_batches, _ = s3c.build_adjudication_batches(slices, bundle_idx, batch_size=1)
    assert len(small_batches) >= 2

    special = {
        m26["measure_id"]: {
            "measure_id": m26["measure_id"],
            "measure_n": "26",
            "system": 3,
            "verdict": "confirmed",
            "confidence": "high",
            "evidence": "Zoomed BSB m.26 clearly shows c5:4 tied across system break.",
            "layer_duration_check": "S1 L1 = 4.0q, L2 = mRest",
            "ops": [{"op": "set_pitch", "note_id": "n1", "pname": "c", "oct": 5}],
        },
        "kpq00lr": {
            "measure_id": "kpq00lr",
            "measure_n": "27",
            "system": 4,
            "verdict": "false_positive",
            "confidence": "high",
            "evidence": "Printed score already matches.",
            "layer_duration_check": "unchanged",
            # Planted stray op on false_positive MUST be ignored by aggregator!
            "ops": [{"op": "set_pitch", "note_id": "should_ignore", "pname": "d", "oct": 5}],
        },
    }
    mock_results = []
    remaining_special = dict(special)
    review_measure_n = None
    for batch in batches:
        decisions = []
        for item in batch["measures"]:
            mid = item["measure_id"]
            if mid in remaining_special:
                decisions.append(remaining_special.pop(mid))
            elif review_measure_n is None:
                review_measure_n = item["measure_n"]
                decisions.append({
                    "measure_id": mid,
                    "measure_n": item["measure_n"],
                    "system": item["system"],
                    "verdict": "needs_coordinator_review",
                    "confidence": "low",
                    "evidence": "Ink smudge over accidental on beat 3.",
                    "layer_duration_check": "unchanged",
                    "ops": [],
                })
            else:
                decisions.append({
                    "measure_id": mid,
                    "measure_n": item["measure_n"],
                    "system": item["system"],
                    "verdict": "false_positive",
                    "confidence": "high",
                    "evidence": "No change.",
                    "layer_duration_check": "unchanged",
                    "ops": [],
                })
        mock_results.append({
            "batch_id": batch["batch_id"],
            "stem": batch["stem"],
            "batch_notes": "Checked all zoomed crops.",
            "decisions": decisions,
        })
    assert not remaining_special
    if review_measure_n is None:
        # Real fixture grouped only the two special bars; escalate the false-positive control instead.
        for res in mock_results:
            for dec in res["decisions"]:
                if dec["measure_id"] == "kpq00lr":
                    dec["verdict"] = "needs_coordinator_review"
                    dec["confidence"] = "low"
                    dec["ops"] = []
                    review_measure_n = dec["measure_n"]
    out_s3 = tmp_path / "stage3_out"
    rollup = s3c.aggregate_adjudications(
        mock_results,
        batches=batches,
        total_input_findings=total_findings,
        stage3_dir=out_s3,
    )
    receipt = verify_stage3b_receipt(out_s3 / "stage3b_adjudication_receipt.json")
    assert receipt["artifacts"]["patch_plan"]["sha256"] == sha256_file(Path(rollup["patch_plan_json"]))
    n_measures = sum(len(b["measures"]) for b in batches)
    assert rollup["counts_by_verdict"]["confirmed"] == 1
    assert rollup["counts_by_verdict"]["needs_coordinator_review"] == 1
    assert rollup["counts_by_verdict"]["false_positive"] == n_measures - 2
    assert rollup["confirmed_ops_by_unit"] == {"bsb00023110_00095": 1}
    assert len(rollup["escalations"]) == 1
    assert rollup["escalations"][0]["measure_n"] == review_measure_n

    ops_file = Path(rollup["per_unit_ops_files"]["bsb00023110_00095"])
    ops_payload = json.loads(ops_file.read_text(encoding="utf-8"))
    assert len(ops_payload["ops"]) == 1
    assert ops_payload["ops"][0]["note_id"] == "n1"


# ---------------------------------------------------------------------------
# Optimization 6: Bundled post-Stage-3 finalization in scripts/publish_work.py
# ---------------------------------------------------------------------------

def test_publish_work_validation_and_manifest_upserts(tmp_path: Path) -> None:
    # Reject invalid viewer work_id (site/viewer.js ^[a-z0-9_]+$).
    with pytest.raises(ValueError, match="Invalid work_id"):
        pw._validate_spec(
            {
                "work_key": "part2_01_fuga",
                "work_id": "part2-01",
                "label": "Part II, No. 1",
                "title": "Fuga Contraria",
                "catalogue": "SSWV 127",
                "pages": [109],
                "stage3_dir": str(tmp_path),
            },
            skip_assemble=False,
        )

    # Upsert editorial-works.json preserves existing human review & corrected status.
    ed_path = tmp_path / "editorial-works.json"
    ed_path.write_text(
        json.dumps({
            "format_version": 1,
            "works": [
                {
                    "key": "part1_01_wir_glaeuben_all",
                    "file": "01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all_corr.mei",
                    "final_file": "01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all.mei",
                    "catalogue": "SSWV 102",
                    "consulted_sources": ["src.ddt1892"],
                    "printed_page_range": {"from": "5", "to": "10"},
                    "primary_canvas_prefix": pw.DEFAULT_CANVAS_PREFIX,
                    "staff_roles": {"1": "organ_upper", "2": "organ_lower"},
                    "editorial_status": "corrected",
                    "review": {"reviewer": "Egor Polyakov", "date": "2026-12-14"},
                    "annotation_reviews": {"kb_01": "accepted"},
                }
            ],
        }),
        encoding="utf-8",
    )
    act_upd = pw.upsert_work_manifest(
        ed_path,
        work_key="part1_01_wir_glaeuben_all",
        rel_file="01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all_corr.mei",
        rel_final_file="01_scheidt_tabulatura_nova_final/part1_01_wir_glaeuben_all.mei",
        catalogue="SSWV 102",
        printed_from="5",
        printed_to="10",
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
        consulted_sources=["src.ddt1892"],
        primary_canvas_prefix=pw.DEFAULT_CANVAS_PREFIX,
    )
    assert act_upd == "update"
    saved = json.loads(ed_path.read_text(encoding="utf-8"))["works"][0]
    assert "final_file" not in saved
    assert saved["editorial_status"] == "corrected"
    assert saved["review"]["reviewer"] == "Egor Polyakov"
    assert saved["annotation_reviews"] == {"kb_01": "accepted"}

    # JSON site-catalog upsert is the live publication path.
    catalog = tmp_path / "site-works.json"
    catalog.write_text(json.dumps({"format_version": 1, "works": []}), encoding="utf-8")
    act_json = pw.upsert_build_site_works(
        catalog,
        work_key="part2_98_test_fuga",
        work_id="part2_98",
        label="Part II, No. 98",
        composer="Samuel Scheidt",
        title="98. Test Fuga",
        catalogue="SSWV 998",
        printed_from="89",
        printed_to="94",
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
    )
    assert act_json == "insert"
    saved_catalog = json.loads(catalog.read_text(encoding="utf-8"))
    assert saved_catalog["works"][0]["id"] == "part2_98"
    with pytest.raises(ValueError, match="already used"):
        pw.upsert_build_site_works(
            catalog,
            work_key="part2_97_other",
            work_id="part2_98",
            label="Part II, No. 97",
            composer="Samuel Scheidt",
            title="Other",
            catalogue="SSWV 997",
            printed_from="95",
            printed_to="96",
            staff_roles={"1": "organ_upper", "2": "organ_lower"},
        )

    # Legacy AST helper remains available for synthetic WORKS = [...] Python files.
    bs_copy = tmp_path / "build_site.py"
    bs_copy.write_text(
        "DEFAULT_KEYBOARD_PARTS = []\n"
        "def _open_score_parts(roles):\n"
        "    return roles\n"
        "WORKS = [\n"
        "    {\n"
        '        "key": "part1_01_wir_glaeuben_all",\n'
        '        "id": "part1_01",\n'
        '        "label": "Part I, No. 1",\n'
        '        "composer": "Samuel Scheidt",\n'
        '        "title": "Cantio Sacra",\n'
        '        "catalogue": "SSWV 102",\n'
        '        "pages": {"from": "5", "to": "10"},\n'
        '        "parts": DEFAULT_KEYBOARD_PARTS,\n'
        "    },\n"
        "]\n",
        encoding="utf-8",
    )
    act_ins = pw.upsert_build_site_works(
        bs_copy,
        work_key="part2_98_test_fuga",
        work_id="part2_98",
        label="Part II, No. 98",
        composer="Samuel Scheidt",
        title="98. Test Fuga",
        catalogue="SSWV 998",
        printed_from="89",
        printed_to="94",
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
    )
    assert act_ins == "insert"

    # Duplicate work_id on a different key is rejected loudly.
    with pytest.raises(ValueError, match="already used"):
        pw.upsert_build_site_works(
            bs_copy,
            work_key="part2_97_other",
            work_id="part2_98",
            label="Part II, No. 97",
            composer="Samuel Scheidt",
            title="Other",
            catalogue="SSWV 997",
            printed_from="95",
            printed_to="96",
            staff_roles={"1": "organ_upper", "2": "organ_lower"},
        )

    # Open-score 3-staff pedaliter entry formats with _open_score_parts([...]) and imports cleanly.
    act_open = pw.upsert_build_site_works(
        bs_copy,
        work_key="part3_99_pedaliter",
        work_id="part3_99",
        label="Part III, No. 99",
        composer="Samuel Scheidt",
        title="Modus ludendi pleno Organo pedaliter (Test)",
        catalogue="SSWV 999",
        printed_from="222",
        printed_to="223",
        staff_roles={"1": "organ_upper", "2": "organ_lower", "3": "organ_pedal"},
    )
    assert act_open == "insert"
    assert '_open_score_parts(["organ_upper", "organ_lower", "organ_pedal"])' in bs_copy.read_text(encoding="utf-8")

    # Update-path duplicate work_id colliding with a LATER entry in WORKS MUST raise ValueError!
    with pytest.raises(ValueError, match="already used"):
        pw.upsert_build_site_works(
            bs_copy,
            work_key="part2_98_test_fuga",
            work_id="part3_99",
            label="Part II, No. 98",
            composer="Samuel Scheidt",
            title="98. Test Fuga",
            catalogue="SSWV 998",
            printed_from="89",
            printed_to="94",
            staff_roles={"1": "organ_upper", "2": "organ_lower"},
        )

    # Single-line empty `WORKS = []` inserts cleanly too.
    empty_bs = tmp_path / "empty_build_site.py"
    empty_bs.write_text("DEFAULT_KEYBOARD_PARTS = []\nWORKS = []\n", encoding="utf-8")
    assert (
        pw.upsert_build_site_works(
            empty_bs,
            work_key="w1",
            work_id="w1",
            label="W1",
            composer="Samuel Scheidt",
            title="Test",
            catalogue="SSWV 1",
            printed_from="1",
            printed_to="1",
            staff_roles={"1": "organ_upper", "2": "organ_lower"},
        )
        == "insert"
    )
    ast.parse(empty_bs.read_text(encoding="utf-8"))

    ns: dict = {}
    exec(bs_copy.read_text(encoding="utf-8"), ns)
    by_key = {w["key"]: w for w in ns["WORKS"]}
    assert by_key["part2_98_test_fuga"]["id"] == "part2_98"
    assert "organ_pedal" in str(by_key["part3_99_pedaliter"]["parts"])


def test_publish_work_end_to_end_real_stage3_page_in_tmp_root(tmp_path: Path) -> None:
    """End-to-end integration test of publish_work on real Courante 00076 Stage 3 MEI inside tmp_path."""
    real_s3_mei = ROOT / "validation/runs/part1_08_courante/stage3/bsb00023110_00076_stage3.mei"
    if not real_s3_mei.is_file():
        pytest.skip("Real Part I Courante Stage 3 MEI not present")

    # Stage a minimal isolated repo root in tmp_path.
    fake_root = tmp_path / "repo"
    (fake_root / "scripts").mkdir(parents=True)
    (fake_root / "validation").mkdir(parents=True)
    (fake_root / "site").mkdir(parents=True)
    (fake_root / "01_scheidt_tabulatura_nova_final").mkdir(parents=True)
    s3_dir = fake_root / "stage3"
    s3_dir.mkdir(parents=True)

    s3_mei = s3_dir / "bsb00023110_00076_stage3.mei"
    raw_stage3 = real_s3_mei.read_bytes()
    s3_mei.write_bytes(raw_stage3)
    shutil.copyfile(ROOT / "scripts/build_site.py", fake_root / "scripts/build_site.py")
    for site_file in ("index.html", "viewer.css", "viewer.js", "player.js", "sound-choice.js", "tempo-map.js"):
        shutil.copyfile(ROOT / "site" / site_file, fake_root / "site" / site_file)

    empty_manifest = {"format_version": 1, "review_only": True, "works": []}
    (fake_root / "validation/editorial-works.json").write_text(json.dumps(empty_manifest, indent=2), encoding="utf-8")
    (fake_root / "validation/works.json").write_text(json.dumps(empty_manifest, indent=2), encoding="utf-8")

    spec = {
        "work_key": "part2_99_courante_smoke",
        "work_id": "part2_99",
        "label": "Part II, No. 99",
        "title": "Courante (Smoke Test)",
        "catalogue": "SSWV 999",
        "pages": [76],
        "stage3_dir": str(s3_dir),
        "staff_roles": {"1": "organ_upper", "2": "organ_lower"},
    }

    missing = pw.publish_work(spec, root=fake_root, dry_run=True)
    assert missing["steps"]["replay_gate"]["passed"] is False
    assert "stage2_dir" in missing["steps"]["replay_gate"]["error"]

    stage0 = fake_root / "stage0.mei"
    stage0.write_bytes(raw_stage3)
    s2_dir = fake_root / "stage2"
    unit = "bsb00023110_00076"
    round_output, summary = write_stage2_round(fake_root, s2_dir, unit, stage0, raw_stage3)
    s2c.finalize_page_stage2(
        s2_dir, bsb_stem=unit, unit_stem=unit, page_num=76, stage0_mei=stage0, model="test",
        root=fake_root, current_mei=round_output, history=[summary], last_summary=summary,
        active_systems=[], noop_stopped_systems=set(),
    )
    s3_mei.write_bytes(raw_stage3.replace(b"<mei ", b'<mei extra="unrecorded" ', 1))
    with pytest.raises(ReplayMismatchError, match="unrecorded"):
        pw.publish_work(spec, root=fake_root, skip_reports=True, skip_site=True)
    assert b'extra="unrecorded"' in s3_mei.read_bytes()
    s3_mei.write_bytes(raw_stage3)

    # 1. Dry-run writes nothing.
    dry = pw.publish_work(spec, root=fake_root, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["steps"]["replay_gate"]["passed"] is True
    receipt = s2_dir / f"{unit}_stage2_receipt.json"
    receipt_data = receipt.read_bytes()
    receipt.unlink()
    assert not pw.publish_work(spec, root=fake_root, dry_run=True)["steps"]["replay_gate"]["passed"]
    assert pw.publish_work(
        spec, root=fake_root, dry_run=True, require_stage2_receipts=False,
    )["steps"]["replay_gate"]["passed"]
    receipt.write_bytes(receipt_data)
    assert dry["steps"]["manifests"]["build_site"] == "insert"
    assert not (fake_root / "01_scheidt_tabulatura_nova_final/part2_99_courante_smoke_corr.mei").exists()

    # 2. Full publish (skip_reports=True to keep test fast; exercises rest polish, assembly,
    #    0 exact SVG rest collisions, full work-mode gate, all 3 manifests, and build_site!).
    out = pw.publish_work(
        spec,
        root=fake_root,
        skip_reports=True,
        site_out=tmp_path / "_site_out",
    )
    assert out["steps"]["page_rest_fix"][0]["exact_svg_collisions"] == 0
    assert out["steps"]["assemble"]["total_measures"] > 0
    assert out["steps"]["work_rest_fix"]["exact_svg_collisions"] == 0
    assert out["steps"]["work_gate"]["passed"] is True
    assert out["steps"]["work_gate"]["blocking_error_count"] == 0
    assert out["steps"]["manifests"] == {
        "editorial_works": "insert",
        "works": "insert",
        "build_site": "insert",
    }
    assert out["steps"]["build_site"]["works_with_mei"] == 1
    assert (tmp_path / "_site_out/mei/part2_99_courante_smoke_corr.mei").is_file()

    first_work = Path(out["output_mei"]).read_bytes()
    assert s3_mei.read_bytes() == raw_stage3

    # 3. Second run is strictly idempotent ("update" across all 3 manifests).
    out2 = pw.publish_work(
        spec,
        root=fake_root,
        skip_reports=True,
        skip_site=True,
    )
    assert out2["steps"]["replay_gate"]["passed"] is True
    assert s3_mei.read_bytes() == raw_stage3
    assert Path(out2["output_mei"]).read_bytes() == first_work
    assert out2["steps"]["manifests"] == {
        "editorial_works": "update",
        "works": "update",
        "build_site": "update",
    }

    # 4. --skip-assemble republishes an existing assembled MEI cleanly without stage2_dir/stage3_dir.
    repub_spec = {k: v for k, v in spec.items() if k != "stage3_dir"}
    repub_dry = pw.publish_work(repub_spec, root=fake_root, dry_run=True, skip_assemble=True)
    assert repub_dry["steps"]["replay_gate"]["passed"] is True
    assert repub_dry["steps"]["replay_gate"]["skipped"] is True
    repub = pw.publish_work(
        repub_spec,
        root=fake_root,
        skip_assemble=True,
        skip_work_rest_fix=True,
        skip_gate=True,
        skip_reports=True,
        skip_site=True,
    )
    assert repub["steps"]["replay_gate"]["passed"] is True
    assert repub["steps"]["replay_gate"]["skipped"] is True
    assert repub["steps"]["manifests"] == {
        "editorial_works": "update",
        "works": "update",
        "build_site": "update",
    }


def test_count_exact_svg_rest_collisions_handles_rest_render_info_without_layer_n(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression test: RestRenderInfo has no layer_n attribute; collision reporting must not raise AttributeError."""
    import fix_rest_placements as frp

    rinfo = frp.RestRenderInfo(
        elem_id="r1",
        measure_id="m1",
        staff_n="2",
        bbox=(10.0, 10.0, 30.0, 30.0),
        tx=20.0,
        ty=20.0,
        glyph_code="E4E5",
        raw_sym_box=(-10.0, -10.0, 10.0, 10.0),
        sx=1.0,
        sy=1.0,
    )
    ink = frp.InkItem(
        bbox=(25.0, 15.0, 35.0, 40.0),
        owner_id="n1",
        kind="stem",
        staff_n="1",
        layer_n="2",
    )
    mr = frp.MeasureRenderInfo(
        measure_id="m1",
        staves={},
        rests={"r1": rinfo},
        event_xs={},
        ink=[ink],
    )
    monkeypatch.setattr(frp, "_render_and_extract", lambda _b: {"m1": mr})
    colls = pw.count_exact_svg_rest_collisions(b"<mei/>")
    assert colls == [{
        "measure_id": "m1",
        "rest_id": "r1",
        "staff_n": "2",
        "layer_n": None,
        "collider_kind": "stem",
        "collider_owner": "n1",
    }]


def test_upsert_work_manifest_syncs_scope_counts(tmp_path: Path) -> None:
    manifest = tmp_path / "editorial-works.json"
    manifest.write_text(
        json.dumps({
            "format_version": 1,
            "scope": "Preview (1 numbered work / 1 SSWV work: Part I No. 14).",
            "works": [
                {
                    "key": "part1_14_canon_01",
                    "file": "01_scheidt_tabulatura_nova_final/part1_14_canon_01_corr.mei",
                    "catalogue": "SSWV 115",
                    "consulted_sources": ["src.ddt1892"],
                    "printed_page_range": {"from": "78", "to": "78"},
                    "primary_canvas_prefix": pw.DEFAULT_CANVAS_PREFIX,
                    "staff_roles": {"1": "cantus", "2": "altus", "3": "tenor"},
                    "editorial_status": "corrected",
                    "review": None,
                    "annotation_reviews": {},
                }
            ],
        }),
        encoding="utf-8",
    )
    pw.upsert_work_manifest(
        manifest,
        work_key="part1_14_canon_02",
        rel_file="01_scheidt_tabulatura_nova_final/part1_14_canon_02_corr.mei",
        rel_final_file="01_scheidt_tabulatura_nova_final/part1_14_canon_02.mei",
        catalogue="SSWV 116",
        printed_from="78",
        printed_to="78",
        staff_roles={"1": "cantus", "2": "altus", "3": "tenor"},
        consulted_sources=["src.ddt1892"],
        primary_canvas_prefix=pw.DEFAULT_CANVAS_PREFIX,
    )
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert "1 numbered work / 2 SSWV works" in data["scope"]
    assert "final_file" not in data["works"][1]

    pw.upsert_work_manifest(
        manifest,
        work_key="part2_01_fuga_contraria",
        rel_file="01_scheidt_tabulatura_nova_final/part2_01_fuga_contraria_corr.mei",
        catalogue="SSWV 127",
        printed_from="89",
        printed_to="94",
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
        consulted_sources=["src.ddt1892"],
        primary_canvas_prefix=pw.DEFAULT_CANVAS_PREFIX,
    )
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert "2 numbered works / 3 SSWV works" in data["scope"]
