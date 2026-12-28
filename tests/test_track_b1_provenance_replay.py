"""Regression coverage for immutable receipts, editorial replay and Band 1 provenance."""
from __future__ import annotations

import json
import multiprocessing
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop import stage2_workflow_common as workflow
from ai_editorial_loop.locale_guard import ensure_c_locale
from edition_pipeline.audit_trail import verify_tracked_provenance_offline
from edition_pipeline.exceptions import LedgerIntegrityError, ReceiptVerificationError, ReplayMismatchError
from edition_pipeline.fingerprints import canonicalize_mei_xml, diff_mei_elements, extract_xml_model_pis, sha256_file, sha256_json
from edition_pipeline.ledger import append_ledger_entry, ledger_head_sha256, verify_ledger_chain
from edition_pipeline.receipts import (
    build_stage3a_receipt, inspect_legacy_stage2_unit, verify_stage2_receipt, verify_stage3a_receipt, write_receipt,
)
from edition_pipeline.replay import apply_and_record_ledger_ops, inspect_legacy_stage3_unit, replay_unit_from_stage2
from test_pipeline_optimizations import write_stage2_round

RUNS = ROOT / "validation/runs"
requires_runs = pytest.mark.skipif(not RUNS.is_dir(), reason="Band 1 run artifacts are local")
UNIT = "bsb00023110_00100"
WORK = "test_work"
MODEL = "test revision"
PI_RNG = '<?xml-model  href="mei.rng"   schematypens="http://relaxng.org/ns/structure/1.0" ?>'
PI_SCH = '<?xml-model href="mei.rng" schematypens="http://purl.oclc.org/dsdl/schematron"?>'
MEI = f"""<?xml version="1.0" encoding="UTF-8"?>
{PI_RNG}
{PI_SCH}
<mei xmlns="http://www.music-encoding.org/ns/mei">
  <!-- edition -->
  <music><body><mdiv><score><section><measure xml:id="m1" n="1">
    <staff n="1"><layer n="1"><note xml:id="n1" pname="c" oct="4" dur="4"/></layer></staff>
    <annot xml:id="a1">Read <rend>both</rend>  notes.</annot>
    <dir xml:id="d1"><rend>Play</rend> <rend>softly</rend></dir>
  </measure></section></score></mdiv></body></music>
</mei>
"""
OP = {"op": "set_pitch", "note_id": "n1", "pname": "d", "oct": 4}


def _completed(root: Path):
    stage0 = root / "stage0.mei"
    stage0.write_text(MEI, encoding="utf-8")
    stage2 = root / "stage2"
    output, summary = write_stage2_round(root, stage2, UNIT, stage0, stage0.read_bytes())
    context = workflow.stage2_context_fingerprints(stage0, MODEL, root=root)
    workflow.finalize_page_stage2(
        stage2, bsb_stem=UNIT, unit_stem=UNIT, page_num=100, current_mei=output,
        history=[summary], last_summary=summary, active_systems=[], noop_stopped_systems=set(),
        stage0_mei=stage0, model=MODEL, root=root, expected_context=context,
    )
    return stage0, stage2, context


def test_stage3a_receipt_commits_findings_and_input_packet(tmp_path):
    packet = tmp_path / "stage3_audit_packet_00100.md"
    packet.write_text("Audit packet", encoding="utf-8")
    findings = tmp_path / "stage3_audit_findings.json"
    findings.write_text("[]\n", encoding="utf-8")
    receipt = tmp_path / "stage3a_audit_receipt.json"
    context = {"model": MODEL, "schema_sha256": sha256_json({}), "prompt_sha256": sha256_json(["Audit packet"])}
    write_receipt(receipt, build_stage3a_receipt(
        root=tmp_path, artifacts={"findings": findings, "packet": packet}, context=context,
    ))
    assert verify_stage3a_receipt(receipt, root=tmp_path)["artifacts"]["packet"]["path"] == packet.name
    packet.write_text("Changed packet", encoding="utf-8")
    with pytest.raises(ReceiptVerificationError, match="Artifact hash mismatch"):
        verify_stage3a_receipt(receipt, root=tmp_path)


@pytest.mark.parametrize("suffix", [
    "stage2.mei", "stage2_report.json", "iter1_gate.json", "iter1_summary.json", "iter1_edits.json",
    "iter1_accepted_ops.json", "iter1.mei", "iter1_bundles.json", "iter1_receipt.json",
])
def test_stage2_live_payload_changes_fail_resume(tmp_path, suffix):
    stage0, stage2, context = _completed(tmp_path)
    kwargs = {"root": tmp_path, "stage0_mei": stage0, "model": MODEL, "expected_context": context}
    assert workflow.is_unit_already_converged(stage2, UNIT, **kwargs)
    with (stage2 / f"{UNIT}_{suffix}").open("ab") as stream:
        stream.write(b" ")
    assert workflow.is_unit_already_converged(stage2, UNIT, allow_legacy_without_receipt=True, **kwargs) is None


@pytest.mark.parametrize("field", ["prompt_sha256", "schema_sha256", "input_sha256", "model"])
def test_stage2_context_changes_fail_resume(tmp_path, field):
    stage0, stage2, context = _completed(tmp_path)
    path = stage2 / f"{UNIT}_stage2_receipt.json"
    changed = json.loads(path.read_bytes())
    changed[field] = "different model" if field == "model" else "0" * 64
    changed.pop("receipt_sha256")
    changed["receipt_sha256"] = sha256_json(changed)
    path.write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ReceiptVerificationError, match=field):
        verify_stage2_receipt(path, root=tmp_path, **{f"expected_{field}": context[field]})
    assert workflow.is_unit_already_converged(
        stage2, UNIT, root=tmp_path, stage0_mei=stage0, model=MODEL, expected_context=context,
    ) is None


def test_resume_legacy_opt_in_checks_history_and_round_bytes(tmp_path):
    stage0, stage2, context = _completed(tmp_path)
    (stage2 / f"{UNIT}_stage2_receipt.json").unlink()
    assert workflow.is_unit_already_converged(stage2, UNIT, root=tmp_path) is None
    assert workflow.is_unit_already_converged(stage2, UNIT, root=tmp_path, allow_legacy_without_receipt=True)
    stage0.write_text(MEI + "\n", encoding="utf-8")
    # Legacy can only attest to the inputs for which it has fingerprints.
    (stage2 / f"{UNIT}_stage2.mei").write_text(MEI + "\n", encoding="utf-8")
    assert workflow.is_unit_already_converged(stage2, UNIT, root=tmp_path, allow_legacy_without_receipt=True) is None


def _entry(index: int, *, scope="page") -> dict:
    return {"entry_id": f"entry-{index}", "work_key": WORK, "unit_id": UNIT, "target_scope": scope,
            "stage": "stage3", "classification": "pitch", "author": "editor",
            "expected_input_sha256": "1" * 64, "output_sha256": "2" * 64, "ops": [OP]}


def _append_in_child(path, index):
    append_ledger_entry(path, _entry(index))


def test_ledger_concurrent_append_tampering_and_truncation(tmp_path):
    path = tmp_path / "editorial_ledger.jsonl"
    ctx = multiprocessing.get_context("spawn")
    children = [ctx.Process(target=_append_in_child, args=(path, index)) for index in range(10)]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=10)
        assert child.exitcode == 0
    head = ledger_head_sha256(path)
    entries = verify_ledger_chain(path, expected_head_sha256=head)
    assert [entry["seq"] for entry in entries] == list(range(1, 11))
    assert {entry["entry_id"] for entry in entries} == {f"entry-{i}" for i in range(10)}
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-1]))
    with pytest.raises(LedgerIntegrityError, match="head mismatch"):
        verify_ledger_chain(path, expected_head_sha256=head)
    path.write_bytes(b"".join(lines)[:-1])
    with pytest.raises(LedgerIntegrityError, match="Unterminated"):
        verify_ledger_chain(path)
    path.write_bytes(lines[0].replace(b'"editor"', b'"author"') + b"".join(lines[1:]))
    with pytest.raises(LedgerIntegrityError, match="Entry hash mismatch"):
        verify_ledger_chain(path)


def test_failed_patch_keeps_mei_and_ledger_unchanged(tmp_path):
    ensure_c_locale()
    from ai_editorial_loop.patch_ops import PatchError

    source = tmp_path / f"{UNIT}_stage2.mei"
    source.write_text(MEI, encoding="utf-8")
    path = tmp_path / "editorial_ledger.jsonl"
    args = {"ledger_path": path, "work_key": WORK, "unit_id": UNIT, "target_scope": "page",
            "stage": "stage3", "classification": "pitch", "author": "editor"}
    bad_ops = [OP, {"op": "set_pitch", "note_id": "absent", "pname": "d", "oct": 4}]
    with pytest.raises(PatchError):
        apply_and_record_ledger_ops(source, bad_ops, **args)
    assert not path.exists()
    append_ledger_entry(path, _entry(0, scope="work"))
    before = path.read_bytes()
    with pytest.raises(PatchError):
        apply_and_record_ledger_ops(source, bad_ops, **args)
    assert source.read_bytes() == MEI.encode()
    assert path.read_bytes() == before


def test_ledger_replay_checks_each_byte_checkpoint_and_ignores_work_entries(tmp_path):
    stage2 = tmp_path / f"{UNIT}_stage2.mei"
    stage3 = tmp_path / f"{UNIT}_stage3.mei"
    stage2.write_bytes(MEI.encode())
    path = tmp_path / "editorial_ledger.jsonl"
    append_ledger_entry(path, _entry(0, scope="work"))
    args = {"ledger_path": path, "work_key": WORK, "unit_id": UNIT, "target_scope": "page",
            "stage": "stage3", "classification": "pitch", "author": "editor", "regen_accid_ges": False}
    applied = apply_and_record_ledger_ops(stage2, [OP], mei_out=stage3, **args)["ledger_entry"]
    assert applied["expected_input_sha256"] == sha256_file(stage2)
    assert applied["output_sha256"] == sha256_file(stage3)
    assert applied["measure_ids"] == ["m1"]
    # A second, in-place entry must replay from the first output.
    apply_and_record_ledger_ops(stage3, [{**OP, "pname": "e"}], **args)
    expected_head = ledger_head_sha256(path)
    replay_args = {"work_key": WORK, "ledger_path": path, "expected_ledger_head": expected_head}
    result = replay_unit_from_stage2(stage2, stage3, **replay_args)
    assert result["tier1_entries"] == 2 and result["exact_stage3_bytes"]
    stage3.write_bytes(stage3.read_bytes() + b"\n")
    assert not replay_unit_from_stage2(stage2, stage3, **replay_args)["exact_stage3_bytes"]
    stage2.write_bytes(stage2.read_bytes() + b"\n")
    with pytest.raises(ReplayMismatchError) as err:
        replay_unit_from_stage2(stage2, stage3, **replay_args)
    assert err.value.report["tier"] == "raw_input_sha256"
    stage2.write_bytes(MEI.encode())
    stage3.write_bytes(stage3.read_bytes().replace(b'pname="e"', b'pname="f"'))
    with pytest.raises(ReplayMismatchError) as err:
        replay_unit_from_stage2(stage2, stage3, **replay_args)
    assert err.value.report["tier"] == "canonical_xml"
    assert err.value.diffs["note"][0]["xml_id"] == "n1"

    false_ledger = tmp_path / "incorrect-output.jsonl"
    append_ledger_entry(false_ledger, {**_entry(1), "expected_input_sha256": sha256_file(stage2)})
    with pytest.raises(ReplayMismatchError) as err:
        replay_unit_from_stage2(stage2, stage3, work_key=WORK, ledger_path=false_ledger)
    assert err.value.report["tier"] == "raw_output_sha256"


def test_canonical_comparison_retains_pis_comments_and_mixed_content_whitespace():
    assert extract_xml_model_pis(MEI) == [PI_RNG, PI_SCH]
    assert canonicalize_mei_xml(MEI) == canonicalize_mei_xml(MEI.replace('    <staff', '  <staff'))
    reordered = MEI.replace(PI_RNG + "\n" + PI_SCH, PI_SCH + "\n" + PI_RNG)
    for changed in (reordered, MEI.replace(PI_SCH, ""), MEI.replace(PI_RNG, PI_RNG.replace("  ", " "))):
        assert diff_mei_elements(MEI, changed)["other"][0]["kind"] == "xml-model"
    changed = (MEI.replace("  notes.", " notes.").replace("</rend> <rend>", "</rend><rend>")
               .replace('pname="c"', 'pname="a"').replace("<!-- edition -->", "<!-- changed -->"))
    diffs = diff_mei_elements(MEI, changed)
    assert diffs["annot"][0]["annotation_id"] == "a1"
    assert "tail" in diffs["annot"][0]["changes"]
    assert {diff["measure_id"] for diff in diffs["other"]} == {"m1", None}
    assert sum("tail" in diff.get("changes", {}) for diff in diffs["other"]) == 1
    assert diffs["note"][0]["changes"]["attributes"]["actual"]["pname"] == "a"


@pytest.mark.parametrize(("run", "unit", "gap"), [
    ("part1_10_ach_du_feiner_reiter", "bsb00023110_00081", "stage2_summary_history_mismatch"),
    ("part3_06_magnificat_5_toni", "bsb00023110_00196", "stage2_summary_history_mismatch"),
    ("part1_14_canones_aliquot", "part1_14_canon_11", "stage2_post_round_unrecorded_diff"),
    ("part1_14_canones_aliquot", "part1_14_canon_12", "stage2_post_round_unrecorded_diff"),
])
@requires_runs
def test_band1_stage2_legacy_regressions(run, unit, gap):
    stage2 = RUNS / run / "stage2"
    report = inspect_legacy_stage2_unit(stage2, unit)
    assert gap in {item["kind"] for item in report["legacy_gaps"]}
    assert workflow.is_unit_already_converged(stage2, unit, allow_legacy_without_receipt=True) is None


@pytest.mark.parametrize(("run", "page", "tag", "ids"), [
    ("part2_11_allemande_also_gehts", 163, "note", None),
    ("part3_02_magnificat_1_toni", 183, "note", {"b3ejg1h_s2_l2_n1"}),
    ("part3_19_modus_ludendi_pleno_organo_pedaliter", 242, "annot", {"annot_p242_m1_subtitle"}),
])
@requires_runs
def test_band1_stage3_legacy_regressions(run, page, tag, ids):
    base = RUNS / run
    unit = f"bsb00023110_{page:05d}"
    result = inspect_legacy_stage3_unit(base / "stage2", base / "stage3", unit)
    diffs = result["diffs"][tag]
    actual_ids = {diff["xml_id"] for diff in diffs}
    if ids is None:
        m31 = [diff for diff in diffs if diff["measure_id"] == "rg2twkr"]
        assert len(m31) == 9
        assert all(diff["xml_id"].startswith("rg2twkr_") for diff in m31)
        assert actual_ids - {diff["xml_id"] for diff in m31} == {"q1xlcfoh_s1_l1_n4", "q1xlcfoh_s1_l1_n12"}
    else:
        assert actual_ids == ids
    if page == 242:
        assert "stage3_ops_file_diverges_from_plan" in {gap["kind"] for gap in result["legacy_gaps"]}
        assert result["attempts"]["standalone"]["ops_count"] == 2


@requires_runs
def test_band1_positive_control(tmp_path):
    base = RUNS / "part3_06_magnificat_5_toni"
    unit = "bsb00023110_00195"
    result = inspect_legacy_stage3_unit(base / "stage2", base / "stage3", unit)
    assert result["attempts"]["plan"]["ops_count"] == 2
    assert result["attempts"]["plan"]["matched"] and result["diffs"] == {}

    ensure_c_locale()
    from fix_rest_placements import optimize_rest_placements

    working_copy = tmp_path / f"{unit}_stage3.mei"
    shutil.copyfile(base / "stage3" / working_copy.name, working_copy)
    run1, _ = optimize_rest_placements(working_copy)
    working_copy.write_bytes(run1)
    run2, _ = optimize_rest_placements(working_copy)
    assert run1 == run2


def test_tracked_provenance_offline_with_no_runs(tmp_path):
    source_dir = ROOT / "validation/provenance"
    for name in ("validation/works.json", "validation/remediation/band1_a2_ops.json"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, path)
    shutil.copytree(source_dir, tmp_path / "validation/provenance")
    # Supply every tracked reference without creating validation/runs.
    for path in source_dir.glob("*.json"):
        def copy_refs(node):
            if isinstance(node, dict):
                if node.get("storage") == "tracked" and "path" in node:
                    rel = Path(node["path"])
                    target = tmp_path / rel
                    if not target.is_file():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(ROOT / rel, target)
                for value in node.values():
                    copy_refs(value)
            elif isinstance(node, list):
                for value in node:
                    copy_refs(value)

        copy_refs(json.loads(path.read_bytes()))

    result = verify_tracked_provenance_offline(root=tmp_path)
    assert result["passed"]
    assert (result["work_count"], result["unit_count"], result["corrected_work_count"]) == (57, 215, 10)
    assert (result["band1_a2_work_count"], result["band1_a2_ops_count"]) == (31, 183)
    for key, count in (("stage2_summary_history_mismatch", 2), ("stage2_post_round_unrecorded_diff", 17),
                       ("stage3_ops_file_diverges_from_plan", 4)):
        assert result["legacy_gap_counts"][key] == count
    canon = (tmp_path / "validation/provenance/part1_14_canon_11.json").read_text(encoding="utf-8")
    assert json.loads(canon)["unit_count"] == 1
    assert "part1_14_canon_12" not in canon
    assert not (tmp_path / "validation/runs").exists()
    work = tmp_path / "validation/provenance/part1_14_canon_11.json"
    work.write_bytes(work.read_bytes() + b" ")
    with pytest.raises(ReceiptVerificationError, match="work hash mismatch"):
        verify_tracked_provenance_offline(root=tmp_path)
