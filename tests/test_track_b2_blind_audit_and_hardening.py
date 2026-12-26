"""Track B2: blind Stage 3a, reading comparator, neutral Stage 3b, Stage 2 review queue, hardening."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import build_stage3_audit_packet as pkt
import compare_readings as cr
import stage2_apply_and_gate as s2g
from ai_editorial_loop import notehead_geometry as ng
from ai_editorial_loop import stage2_workflow_common as s2c
from ai_editorial_loop import stage3_adjudication_common as s3c
from ai_editorial_loop.dsl import DSLSyntaxError, MEI, XML_ID, compile_measure_dsl, validate_staff_key
from ai_editorial_loop.patch_ops import PatchError, _find_edge_matching_note, apply_patch_ops
from edition_pipeline.audit_trail import resolve_recorded_stage3_findings_path
from edition_pipeline.receipts import (
    build_stage3a_receipt,
    verify_stage3a_receipt,
    write_receipt,
)

RUNS = ROOT / "validation" / "runs"


def _minimal_bundle(tmp_path: Path) -> tuple[Path, Path, Path]:
    stage2 = tmp_path / "stage2"
    stage3 = tmp_path / "stage3"
    stage2.mkdir()
    stage3.mkdir()
    bundles = [{
        "system": 1,
        "measure_count": 1,
        "incoming_state": {
            "clefs": {"1": "G2", "2": "F4"},
            "key_sig": "0",
            "meter": {"count": "4", "unit": "2", "sym": "cut"},
            "active_cross_bar_ties": [{"pname": "a", "oct": 3, "xml_id": "n_secret"}],
        },
        "crops": {
            "facs_system_png": "/tmp/facs_sys.png",
            "verovio_system_png": "/tmp/vrv_sys.png",
        },
        "kritische_bemerkungen": [{"text": "KB note"}],
        "measures": [{
            "measure_id": "m1",
            "measure_n": "1",
            "right_barline": "end",
            "dsl": {"1": ["c4:1"], "2": ["c3:1"]},
            "findings": [{"check": "x"}],
            "crops": {
                "facs_measure_png": "/tmp/facs_m1.png",
                "verovio_measure_png": "/tmp/vrv_m1.png",
            },
        }],
    }]
    bundles_path = stage2 / "unit_iter1_bundles.json"
    bundles_path.write_text(json.dumps(bundles), encoding="utf-8")
    report = {
        "page": 21,
        "rounds_executed": 1,
        "final_summary": {"bundles_json": str(bundles_path)},
    }
    (stage2 / "unit_stage2_report.json").write_text(json.dumps(report), encoding="utf-8")
    (stage2 / "unit_iter1_edits.json").write_text(json.dumps({
        "1": {"measures": [{"measure_id": "m1", "edit_mode": "dsl"}]}
    }), encoding="utf-8")
    return stage2, stage3, bundles_path


def test_blind_packet_omits_stage2_anchors_and_anchored_preserves_legacy(tmp_path: Path) -> None:
    stage2, stage3, _ = _minimal_bundle(tmp_path)
    blind = pkt.build_audit_packet(None, stage2, stage3, unit="unit", mode="blind")
    text = blind.read_text(encoding="utf-8")
    assert "Mode: blind" in text
    assert "BSB Facsimile System PNG" in text
    assert "Zoomed BSB PNG" in text
    assert "Kritische Bemerkungen" in text
    assert "### m.1 (`m1`)" in text
    for leak in (
        "Stage-2 Verovio System PNG",
        "Zoomed Stage-2 Verovio PNG",
        "stage2_edit_mode",
        "Staff 1 DSL",
        "Gate findings",
        "right=end",
        "active_cross_bar_ties",
        "n_secret",
        "/tmp/vrv_sys.png",
        "/tmp/vrv_m1.png",
    ):
        assert leak not in text
    incoming = json.loads(text.split("Incoming State: `", 1)[1].split("`", 1)[0])
    assert set(incoming) <= {"clefs", "key_sig", "meter"}

    anchored = pkt.build_audit_packet(None, stage2, stage3, unit="unit", mode="anchored")
    legacy = anchored.read_text(encoding="utf-8")
    assert "Stage-2 Verovio System PNG" in legacy
    assert "stage2_edit_mode=`dsl`" in legacy
    assert "Staff 1 DSL" in legacy
    assert "right=end" in legacy
    assert "active_cross_bar_ties" in legacy
    assert "Mode: blind" not in legacy


def test_stage3a_receipt_blind_requires_readings(tmp_path: Path) -> None:
    packet = tmp_path / "stage3_audit_packet_unit.md"
    packet.write_text("Mode: blind\n", encoding="utf-8")
    readings = tmp_path / "stage3_blind_readings.json"
    readings.write_text("[]\n", encoding="utf-8")
    receipt = tmp_path / "stage3a_audit_receipt.json"
    write_receipt(receipt, build_stage3a_receipt(
        root=tmp_path,
        artifacts={"readings": readings, "packet": packet},
        context={"mode": "blind", "model": "inherit", "schema_sha256": "a" * 64, "prompt_sha256": "b" * 64},
    ))
    assert verify_stage3a_receipt(receipt, root=tmp_path)["mode"] == "blind"

    findings = tmp_path / "stage3_audit_findings.json"
    findings.write_text("[]\n", encoding="utf-8")
    write_receipt(receipt, build_stage3a_receipt(
        root=tmp_path,
        artifacts={"findings": findings, "packet": packet},
        context={"mode": "anchored", "model": "inherit"},
    ))
    assert "findings" in verify_stage3a_receipt(receipt, root=tmp_path)["artifacts"]

    write_receipt(receipt, build_stage3a_receipt(
        root=tmp_path,
        artifacts={"packet": packet},
        context={"mode": "blind"},
    ))
    with pytest.raises(Exception, match="blind readings"):
        verify_stage3a_receipt(receipt, root=tmp_path)


def _write_mei(path: Path, measures: list[ET.Element], meter_count="4", meter_unit="4") -> None:
    mei = ET.Element(f"{MEI}mei")
    music = ET.SubElement(mei, f"{MEI}music")
    body = ET.SubElement(music, f"{MEI}body")
    mdiv = ET.SubElement(body, f"{MEI}mdiv")
    score = ET.SubElement(mdiv, f"{MEI}score")
    score_def = ET.SubElement(score, f"{MEI}scoreDef", {"meter.count": meter_count, "meter.unit": meter_unit})
    grp = ET.SubElement(score_def, f"{MEI}staffGrp")
    ET.SubElement(grp, f"{MEI}staffDef", {"n": "1", "lines": "5"})
    ET.SubElement(grp, f"{MEI}staffDef", {"n": "2", "lines": "5"})
    section = ET.SubElement(score, f"{MEI}section")
    for measure in measures:
        section.append(measure)
    ET.register_namespace("", MEI[1:-1])
    path.write_bytes(ET.tostring(mei, encoding="utf-8", xml_declaration=True))


def test_compare_readings_exact_match_parse_error_missing_and_duration(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    m1 = compile_measure_dsl({"1": ["c4:4 c4:4 c4:4 c4:4"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    m2 = compile_measure_dsl({"1": ["d4:4 d4:4 d4:4 d4:4"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure
    _write_mei(mei, [m1, m2])

    exact = cr.compare_unit_readings(
        mei,
        [
            {"system": 1, "measure_n": "1", "measure_id": "m1",
             "staff_dsl": {"1": ["c4:4 c4:4 c4:4 c4:4"], "2": ["mRest"]},
             "right_barline": None, "left_barline": None, "metcon": None},
            {"system": 1, "measure_n": "2", "measure_id": "m2",
             "staff_dsl": {"1": ["d4:4 d4:4 d4:4 d4:4"], "2": ["mRest"]},
             "right_barline": None, "left_barline": None, "metcon": None},
        ],
        stem="unit",
        printed_page=1,
        bundles=[{"system": 1, "measures": [
            {"measure_id": "m1", "measure_n": "1"},
            {"measure_id": "m2", "measure_n": "2"},
        ]}],
    )
    assert exact["exact_matches"] == 2
    assert exact["findings"] == []

    missing = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["c4:4 c4:4 c4:4 c4:4"], "2": ["mRest"]}}],
        stem="unit",
        bundles=[{"system": 1, "measures": [
            {"measure_id": "m1", "measure_n": "1"},
            {"measure_id": "m2", "measure_n": "2"},
        ]}],
    )
    assert any(f.get("comparator_status") == "missing_reading" for f in missing["findings"])

    bad = cr.compare_unit_readings(
        mei,
        [
            {"system": 1, "measure_n": "1", "measure_id": "m1", "staff_dsl": {"1": ["not-a-note"]}},
            {"system": 1, "measure_n": "2", "measure_id": "m2",
             "staff_dsl": {"1": ["d4:4"], "2": ["mRest"]}},
        ],
        stem="unit",
        bundles=[{"system": 1, "measures": [
            {"measure_id": "m1", "measure_n": "1"},
            {"measure_id": "m2", "measure_n": "2"},
        ]}],
    )
    statuses = {f.get("comparator_status") for f in bad["findings"]}
    assert "parse_error" in statuses
    assert "duration_mismatch" in statuses


def test_compare_readings_canonical_snapshots_are_source_neutral(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    measure = compile_measure_dsl(
        {"1": ["[c4:8 d4:8] c4:4 d4:4 (e4 c4):4"], "2": ["mRest"]},
        measure_id="m1", measure_n="1",
    ).measure
    _write_mei(mei, [measure])
    slice_ = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["c4:8 d4:8 c4:4 d4:4 (c4 e4):4"], "2": ["mRest"]}}],
        stem="unit",
        bundles=[{"system": 1, "measures": [{"measure_id": "m1", "measure_n": "1"}]}],
    )
    # Beam vs unbeamed eighths and chord member order are cosmetic and must not dispute.
    assert slice_["findings"] == []
    assert slice_["exact_matches"] == 1


def test_blind_adjudication_seed_prompt_and_unblinding(tmp_path: Path) -> None:
    slices = [{
        "bsb_stem": "unit",
        "page": 1,
        "findings": [{
            "measure_id": "m1",
            "measure_n": "1",
            "system": 1,
            "severity": "major",
            "category": "pitch",
            "description": "diff",
            "stage2_reading": {"staff_dsl": {"1": ["c4:1"], "2": ["mRest"]}, "right": None, "left": None, "metcon": None},
            "stage3a_reading": {"staff_dsl": {"1": ["d4:1"], "2": ["mRest"]}, "right": None, "left": None, "metcon": None},
            "dispute_categories": ["pitch"],
            "stage2_has_non_dsl_controls": False,
            "stage2_non_dsl_controls": [],
        }],
    }]
    index = {"unit": {
        "by_mid": {"m1": {
            "system": 1, "measure_id": "m1", "measure_n": "1",
            "facs_system_png": "facs_sys.png", "verovio_system_png": "vrv_sys.png",
            "facs_measure_png": "facs_m.png", "verovio_measure_png": "vrv_m.png",
            "dsl_with_ids": {"1": ["c4:1{nid}"]},
            "incoming_state": {"clefs": {"1": "G2"}, "key_sig": "0", "meter": {"count": "4", "unit": "4"},
                               "active_cross_bar_ties": [1]},
            "meter": {"count": "4", "unit": "4"},
            "clefs_entering": {"1": "G2"},
            "right_barline": None,
            "kritische_bemerkungen": [],
        }},
        "by_mn": {},
        "ordered": [],
    }}
    batches, total = s3c.build_adjudication_batches(slices, index, seed="stage3b-default")
    assert total == 1
    item = batches[0]["measures"][0]
    bit = hashlib.sha256(b"stage3b-default:unit:m1").digest()[0] & 1
    expected = {"A": "stage2", "B": "stage3a"} if bit == 0 else {"A": "stage3a", "B": "stage2"}
    assert item["blind_key"] == expected
    prompt = s3c.build_adjudication_prompt(batches[0], "work")
    assert "Reading A" in prompt and "Reading B" in prompt
    assert "blind_key" not in prompt
    assert "vrv_sys.png" not in prompt
    assert "vrv_m.png" not in prompt
    assert "c4:1{nid}" not in prompt
    assert "stage2_reading" not in prompt
    assert "facs_m.png" in prompt

    # Choose the A/B label that maps to stage2 -> false_positive
    label_stage2 = "A" if item["blind_key"]["A"] == "stage2" else "B"
    rollup = s3c.aggregate_adjudications(
        [{
            "batch_id": batches[0]["batch_id"],
            "stem": "unit",
            "batch_notes": "",
            "decisions": [{
                "measure_id": "m1", "measure_n": "1", "system": 1,
                "staff_line_or_space": "S1 L1", "pitch_reading": "c4",
                "chosen_reading": label_stage2, "confidence": "high",
                "evidence": "print matches stage2", "layer_duration_check": "ok",
                "custom_staff_dsl": None,
            }],
        }],
        batches=batches, total_input_findings=1, stage3_dir=tmp_path / "s3a", root=tmp_path,
    )
    assert rollup["counts_by_verdict"]["false_positive"] == 1
    assert rollup["ops_by_unit"] == {}

    label_stage3 = "A" if item["blind_key"]["A"] == "stage3a" else "B"
    rollup2 = s3c.aggregate_adjudications(
        [{
            "batch_id": batches[0]["batch_id"],
            "stem": "unit",
            "batch_notes": "",
            "decisions": [{
                "measure_id": "m1", "measure_n": "1", "system": 1,
                "staff_line_or_space": "S1 L1", "pitch_reading": "d4",
                "chosen_reading": label_stage3, "confidence": "high",
                "evidence": "print matches stage3a", "layer_duration_check": "ok",
                "custom_staff_dsl": None,
            }],
        }],
        batches=batches, total_input_findings=1, stage3_dir=tmp_path / "s3b", root=tmp_path,
    )
    assert rollup2["counts_by_verdict"]["confirmed"] == 1
    assert rollup2["counts_by_tier"]["accepted"] == 1
    ops = json.loads(Path(rollup2["per_unit_ops_files"]["unit"]).read_text(encoding="utf-8"))["ops"]
    assert ops[0]["op"] == "replace_measure_dsl"
    assert ops[0]["staff_dsl"]["1"] == ["d4:1"]


def test_aggregate_hardening_reconciliation_editorial_low_confidence_and_stale_ops(tmp_path: Path) -> None:
    batches = [{
        "batch_id": "unit",
        "stem": "unit",
        "mode": "anchored",
        "measures": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "findings": [{"category": "pitch", "severity": "major"}],
            "facs_measure_png": "f.png", "verovio_measure_png": "v.png",
            "stage2_has_non_dsl_controls": False,
        }],
    }]
    with pytest.raises(ValueError, match="1-to-1"):
        s3c.aggregate_adjudications(
            [{"stem": "unit", "decisions": []}],
            batches=batches, total_input_findings=1, stage3_dir=tmp_path / "miss", root=tmp_path,
        )

    stage3 = tmp_path / "agg"
    stage3.mkdir()
    stale_other = stage3 / "stage3_ops_other.json"
    stale_other.write_text("{}", encoding="utf-8")
    (stage3 / "stage3_ops_unit.json").write_text('{"ops":[{"op":"set_pitch"}]}', encoding="utf-8")
    rollup = s3c.aggregate_adjudications(
        [{
            "stem": "unit",
            "decisions": [{
                "measure_id": "m1", "measure_n": "1", "system": 1,
                "verdict": "editorial_note", "confidence": "high",
                "evidence": "escape", "layer_duration_check": "n/a", "ops": [],
            }],
        }],
        batches=batches, total_input_findings=1, stage3_dir=stage3, root=tmp_path,
    )
    assert rollup["counts_by_verdict"]["needs_coordinator_review"] == 1
    assert rollup["decisions"][0]["policy_violation"] == "editorial_note_forbidden_for_pitch_dispute"
    assert rollup["ops_by_unit"] == {}
    assert not (stage3 / "stage3_ops_unit.json").exists()
    assert stale_other.exists()

    low_batches = [{
        "batch_id": "unit", "stem": "unit", "mode": "anchored",
        "measures": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "findings": [{"category": "rhythm"}],
            "stage2_has_non_dsl_controls": False,
        }],
    }]
    low = s3c.aggregate_adjudications(
        [{
            "stem": "unit",
            "decisions": [{
                "measure_id": "m1", "measure_n": "1", "system": 1,
                "verdict": "confirmed", "confidence": "low",
                "evidence": "maybe", "layer_duration_check": "ok",
                "ops": [{"op": "set_dur", "event_id": "e1", "dur": "4"}],
            }],
        }],
        batches=low_batches, total_input_findings=1, stage3_dir=tmp_path / "low", root=tmp_path,
    )
    assert low["counts_by_tier"]["proposed"] == 1
    assert low["ops_by_unit"] == {}
    assert "unit" in low["proposed_ops_by_unit"]


def test_non_dsl_control_guard_downgrades_replace_measure(tmp_path: Path) -> None:
    batches = [{
        "batch_id": "unit", "stem": "unit", "mode": "anchored",
        "measures": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "findings": [{"category": "rhythm"}],
            "stage2_has_non_dsl_controls": True,
            "stage2_non_dsl_controls": [{"tag": "slur"}],
        }],
    }]
    rollup = s3c.aggregate_adjudications(
        [{
            "stem": "unit",
            "decisions": [{
                "measure_id": "m1", "measure_n": "1", "system": 1,
                "verdict": "confirmed", "confidence": "high",
                "evidence": "rewrite", "layer_duration_check": "ok",
                "ops": [{"op": "replace_measure_dsl", "measure_id": "m1",
                         "staff_dsl": {"1": ["c4:1"], "2": ["mRest"]}}],
            }],
        }],
        batches=batches, total_input_findings=1, stage3_dir=tmp_path / "guard", root=tmp_path,
    )
    assert rollup["counts_by_tier"]["proposed"] == 1
    assert rollup["ops_by_unit"] == {}
    assert rollup["escalations"][0]["escalation_reason"] == "replace_measure_dsl_would_drop_non_dsl_controls"


def test_strict_bundles_raise_when_measure_missing() -> None:
    slices = [{"bsb_stem": "unit", "page": 1, "findings": [{
        "measure_id": "missing", "measure_n": "9", "system": 1,
        "severity": "major", "category": "pitch", "description": "x",
        "suggested_dsl_or_fix": "", "staff": "1", "layer": "1",
    }]}]
    with pytest.raises((KeyError, ValueError)):
        s3c.build_adjudication_batches(slices, {"unit": {"by_mid": {}, "by_mn": {}, "ordered": []}})


def test_staff_key_validation_rejects_noncanonical_keys() -> None:
    for bad in ("", "0", "-1", '"1"', " 1 ", "staff1", "١", 1, "01"):
        with pytest.raises(DSLSyntaxError):
            validate_staff_key(bad)
        with pytest.raises(DSLSyntaxError):
            compile_measure_dsl({bad: ["c4:1"]}, measure_id="m1", measure_n="1")
    compile_measure_dsl({"1": ["c4:1"], "2": ["c3:1"]}, measure_id="m1", measure_n="1")
    root = compile_measure_dsl({"1": ["c4:1"]}, measure_id="m1", measure_n="1").measure
    mei = ET.Element(f"{MEI}mei")
    music = ET.SubElement(mei, f"{MEI}music")
    body = ET.SubElement(music, f"{MEI}body")
    mdiv = ET.SubElement(body, f"{MEI}mdiv")
    score = ET.SubElement(mdiv, f"{MEI}score")
    section = ET.SubElement(score, f"{MEI}section")
    section.append(root)
    with pytest.raises(PatchError):
        apply_patch_ops(mei, [{"op": "replace_layer_dsl", "measure_id": "m1", "staff_n": "01", "layer_n": "1", "dsl": "d4:1"}])


def _measure_from_file(path: Path, n: str) -> ET.Element:
    root = ET.parse(path).getroot()
    for measure in root.iter(f"{MEI}measure"):
        if measure.get("n") == n:
            return measure
    raise AssertionError(f"measure n={n} not in {path}")


@pytest.mark.parametrize("rel, measure_n, staff, layer, pname, oct_val, edge, forbidden_id, allowed_ids", [
    # m.18 layer 1 opens c4; the old bug linked a3 to the third beam note. Sibling L2 opens on a3.
    ("part1_03_vater_unser/stage2/bsb00023110_00037_stage2.mei", "18", "2", "1", "a", 3, "first",
     "gs679f4_s2_l1_n3", {None, "gs679f4_s2_l2_n1"}),
    # m.4 layer 1 ends c4; the old bug linked mid-beam g3. Sibling L2 truly ends on g3.
    ("part2_09_gelobet_seist_du_jesu_christ/stage2/bsb00023110_00150_stage2.mei", "4", "2", "1", "g", 3, "last",
     "oqqzwg_s2_l1_n4", {None, "oqqzwg_s2_l2_n5"}),
    # m.32 layer 1 ends f3; the old bug linked earlier d3. Sibling L2 truly ends on d3.
    ("part3_18_jesus_christus_unser_heiland/stage2/bsb00023110_00238_stage2.mei", "32", "2", "1", "d", 3, "last",
     "r1exodrg_s2_l1_n3", {None, "r1exodrg_s2_l2_n6"}),
])
def test_band1_non_edge_ties_do_not_match(
    rel, measure_n, staff, layer, pname, oct_val, edge, forbidden_id, allowed_ids,
) -> None:
    path = RUNS / rel
    if not path.is_file():
        pytest.skip(f"missing fixture {rel}")
    measure = _measure_from_file(path, measure_n)
    matched = _find_edge_matching_note(
        measure, staff_n=staff, layer_n=layer, pname=pname, oct_val=oct_val, edge=edge,
    )
    assert matched != forbidden_id
    assert matched in allowed_ids


def test_true_edge_notes_inside_beam_tuplet_chord_and_clef_still_match() -> None:
    xml = f'''<measure xmlns="{MEI[1:-1]}" xml:id="m1" n="1">
      <staff n="1">
        <layer n="1">
          <clef shape="G" line="2"/>
          <beam>
            <note xml:id="n_first" pname="c" oct="4" dur="8"/>
            <note xml:id="n_mid" pname="d" oct="4" dur="8"/>
          </beam>
          <tuplet num="3" numbase="2">
            <note xml:id="n_t1" pname="e" oct="4" dur="8"/>
            <note xml:id="n_t2" pname="f" oct="4" dur="8"/>
            <note xml:id="n_last" pname="g" oct="4" dur="8"/>
          </tuplet>
          <clef shape="F" line="4"/>
        </layer>
        <layer n="2">
          <chord xml:id="ch1" dur="4">
            <note xml:id="n_ch" pname="c" oct="3" dur="4"/>
            <note xml:id="n_ch2" pname="e" oct="3" dur="4"/>
          </chord>
          <rest dur="2"/>
          <note xml:id="n_late" pname="g" oct="3" dur="4"/>
        </layer>
      </staff>
    </measure>'''
    measure = ET.fromstring(xml)
    assert _find_edge_matching_note(measure, staff_n="1", layer_n="1", pname="c", oct_val=4, edge="first") == "n_first"
    assert _find_edge_matching_note(measure, staff_n="1", layer_n="1", pname="g", oct_val=4, edge="last") == "n_last"
    assert _find_edge_matching_note(measure, staff_n="1", layer_n="2", pname="e", oct_val=3, edge="first") == "n_ch2"
    # Preferred layer 1 ends with g4; sibling layer 2 ends with g3 — cross-layer swap still links.
    assert _find_edge_matching_note(measure, staff_n="1", layer_n="1", pname="g", oct_val=3, edge="last") == "n_late"
    # Rest at the start of layer 2 after the chord is not scanned for first-edge of layer 2; first is chord.
    assert _find_edge_matching_note(measure, staff_n="1", layer_n="2", pname="g", oct_val=3, edge="first") is None


def test_stage2_schema_requires_doubts_and_soft_lint_default_is_zero() -> None:
    measure_schema = s2c.SYSTEM_REPAIR_SCHEMA["properties"]["measures"]["items"]
    assert "doubts" in measure_schema["required"]
    assert "doubts" in measure_schema["properties"]
    assert "doubts" in s2c.STANDING_INSTRUCTIONS
    assert 'ONLY for the final measure of a work' in s2c.STANDING_INSTRUCTIONS or '"right": "end"' in s2c.STANDING_INSTRUCTIONS
    fps = s2c.stage2_context_fingerprints.__defaults__
    # Function signature default for soft_lint is 0; options hash includes retry_low_confidence.
    import inspect
    sig = inspect.signature(s2c.stage2_context_fingerprints)
    assert sig.parameters["soft_lint_max_verify_rounds"].default == 0
    assert sig.parameters["retry_low_confidence"].default is True
    res = s2g.classify_retry_systems(
        num_systems=1,
        gate_by_sys={1: [{
            "severity": "warning", "stage": "musical_lint", "check": "octave_displacement",
            "measure_n": "1", "staff_n": "1", "layer_n": "", "message": "leap",
        }]},
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=set(),
        metcon_false_mns=set(),
        metcon_false_desc_ids=set(),
    )
    assert res["systems_needing_retry"] == []
    assert res["suppressed_retry_warnings"]["soft_lint_capped"] == 1


def test_medium_confidence_and_doubts_do_not_retry() -> None:
    res = s2g.classify_retry_systems(
        num_systems=1,
        gate_by_sys={},
        residual_artifacts={},
        patch_errors={},
        low_conf_systems=set(),
        metcon_false_mids=set(),
        metcon_false_mns=set(),
        metcon_false_desc_ids=set(),
        retry_low_confidence=True,
    )
    assert res["systems_needing_retry"] == []
    low = s2g.classify_retry_systems(
        num_systems=1,
        gate_by_sys={},
        residual_artifacts={},
        patch_errors={},
        low_conf_systems={1},
        metcon_false_mids=set(),
        metcon_false_mns=set(),
        metcon_false_desc_ids=set(),
        retry_low_confidence=False,
    )
    assert low["systems_needing_retry"] == []


def test_workflow_scripts_still_parse_with_top_level_await() -> None:
    for rel in (
        "scripts/workflows/stage3_visual_audit.py",
        "scripts/workflows/stage3_adjudicate_findings.py",
        "scripts/workflows/stage2_page_repair.py",
        "scripts/workflows/stage2_work_repair.py",
    ):
        src = (ROOT / rel).read_text(encoding="utf-8")
        compile(src, rel, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def test_compare_real_stage2_self_reading_is_mostly_exact() -> None:
    mei = RUNS / "part1_13_ich_ruf_zu_dir/stage2/bsb00023110_00095_stage2.mei"
    report = RUNS / "part1_13_ich_ruf_zu_dir/stage2/bsb00023110_00095_stage2_report.json"
    if not mei.is_file() or not report.is_file():
        pytest.skip("Stage 2 fixture missing")
    from ai_editorial_loop.dsl import mei_measure_to_dsl
    root = ET.parse(mei).getroot()
    measures = []
    bundles_path = Path(json.loads(report.read_text(encoding="utf-8"))["final_summary"]["bundles_json"])
    if not bundles_path.is_file():
        bundles_path = report.parent / bundles_path.name
    bundles = json.loads(bundles_path.read_text(encoding="utf-8")) if bundles_path.is_file() else None
    sys_by_mid = {}
    if bundles:
        for b in bundles:
            for m in b["measures"]:
                sys_by_mid[m["measure_id"]] = int(b["system"])
    ties = list(root.iter(f"{MEI}tie"))
    for measure in root.iter(f"{MEI}measure"):
        mid = measure.get(XML_ID)
        dsl = mei_measure_to_dsl(measure, all_ties=ties, include_ids=False)
        measures.append({
            "system": sys_by_mid.get(mid, 1),
            "measure_n": measure.get("n"),
            "measure_id": mid,
            "staff_dsl": dsl,
            "right_barline": measure.get("right"),
            "left_barline": measure.get("left"),
            "metcon": measure.get("metcon"),
        })
    out = cr.compare_unit_readings(
        mei, measures, stem="bsb00023110_00095", printed_page=75, bundles=bundles,
    )
    # Self-comparison of Stage 2 against its own DSL should not explode into parse errors.
    parse_errors = [f for f in out["findings"] if f.get("comparator_status") == "parse_error"]
    assert parse_errors == []
    assert out["measures_compared"] >= 1
    assert out["exact_matches"] == out["measures_compared"]
    assert out["findings"] == []


def test_synthetic_clef_less_scan_keeps_system_initial_x0(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    from test_notehead_geometry import _make_synthetic_page
    ng.clear_page_cache()
    scan_path, zone_systems, _mei_path, tpl = _make_synthetic_page(tmp_path, tilt_px=1.0)
    page = ng.load_page(scan_path, zone_systems, templates=tpl)
    sys_geom = page.systems[0]
    zone = sys_geom.zones[0]
    x0, _x1 = sys_geom.bar_x_span(zone)
    assert ng.system_initial_music_x0(sys_geom, zone) == x0


def test_finalize_copies_review_queue_and_stamps_receipt(tmp_path: Path) -> None:
    from edition_pipeline.receipts import build_stage2_round_receipt, verify_stage2_receipt, write_receipt
    from test_pipeline_optimizations import write_stage2_round

    unit = "bsb00023110_00100"
    stage0 = tmp_path / "stage0.mei"
    stage0.write_bytes(b"<mei/>\n")
    stage2 = tmp_path / "stage2"
    output, summary = write_stage2_round(tmp_path, stage2, unit, stage0, stage0.read_bytes())
    queue = [{"system": 1, "measure_id": "m1", "measure_n": "1", "reason": "medium_confidence"}]
    qpath = stage2 / f"{unit}_iter1_review_queue.json"
    qpath.write_text(json.dumps(queue), encoding="utf-8")
    summary = {**summary, "review_queue_json": str(qpath), "review_queue_count": 1}
    summary_path = stage2 / f"{unit}_iter1_summary.json"
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    fingerprints = {
        "input_sha256": summary["input_sha256"], "edits_sha256": summary["edits_sha256"],
        "accepted_ops_count": summary["accepted_ops_count"],
        "accepted_ops_sha256": summary["accepted_ops_sha256"],
        "output_sha256": summary["output_sha256"], "gate_report_sha256": summary["gate_report_sha256"],
    }
    write_receipt(stage2 / f"{unit}_iter1_receipt.json", build_stage2_round_receipt(
        root=tmp_path, unit_id=unit, round_label="iter1", status="verified",
        artifacts={
            "input": stage0, "edits": stage2 / f"{unit}_iter1_edits.json",
            "accepted_ops": stage2 / f"{unit}_iter1_accepted_ops.json",
            "output": output, "gate": stage2 / f"{unit}_iter1_gate.json",
            "summary": summary_path, "bundles": stage2 / f"{unit}_iter1_bundles.json",
            "review_queue": qpath,
        },
        **fingerprints,
    ))
    report = s2c.finalize_page_stage2(
        stage2, bsb_stem=unit, unit_stem=unit, page_num=100, current_mei=output,
        history=[summary], last_summary=summary, active_systems=[], noop_stopped_systems=set(),
        stage0_mei=stage0, model="test", root=tmp_path,
        expected_context=s2c.stage2_context_fingerprints(stage0, "test", root=tmp_path),
    )
    final_q = stage2 / f"{unit}_review_queue.json"
    assert json.loads(final_q.read_text(encoding="utf-8")) == queue
    assert report["review_queue_count"] == 1
    receipt = verify_stage2_receipt(stage2 / f"{unit}_stage2_receipt.json", root=tmp_path)
    assert "review_queue" in receipt["artifacts"]
    compact = s2c.compact_page_outcome(report)
    assert compact["review_queue_count"] == 1


def test_apply_patch_ops_does_not_mutate_input_root() -> None:
    measure = compile_measure_dsl({"1": ["c4:1"]}, measure_id="m1", measure_n="1").measure
    mei = ET.Element(f"{MEI}mei")
    section = ET.SubElement(ET.SubElement(ET.SubElement(ET.SubElement(mei, f"{MEI}music"), f"{MEI}body"), f"{MEI}mdiv"), f"{MEI}score")
    sec = ET.SubElement(section, f"{MEI}section")
    sec.append(measure)
    before = ET.tostring(mei)
    patched, _log = apply_patch_ops(mei, [{"op": "set_pitch", "note_id": next(mei.iter(f"{MEI}note")).get(XML_ID), "pname": "d", "oct": 4}])
    assert ET.tostring(mei) == before
    assert next(patched.iter(f"{MEI}note")).get("pname") == "d"


def test_estimated_x_present_in_notescore_dict() -> None:
    ns = ng.NoteScore(
        note_id="n1", measure_id="m1", measure_n="1", staff_n=1, layer_n="1",
        onset_q=0.0, pname="c", oct=4, dur="4", head_type="filled", clef="G2",
        encoded_pos=0.0, best_pos=None, best_pos_score=0.0, score=0.0,
        matched_x=None, matched_head_type=None, flagged=True, estimated_x=12.5,
    )
    payload = ns.to_dict()
    assert payload["estimated_x"] == 12.5
    assert payload["matched_x"] is None


def _wrap_score(measures: list[ET.Element], extra: list[ET.Element] | None = None) -> ET.Element:
    mei = ET.Element(f"{MEI}mei")
    score = ET.SubElement(ET.SubElement(ET.SubElement(ET.SubElement(mei, f"{MEI}music"), f"{MEI}body"), f"{MEI}mdiv"), f"{MEI}score")
    sdef = ET.SubElement(score, f"{MEI}scoreDef", {"meter.count": "4", "meter.unit": "4"})
    grp = ET.SubElement(sdef, f"{MEI}staffGrp")
    ET.SubElement(grp, f"{MEI}staffDef", {"n": "1", "lines": "5"})
    ET.SubElement(grp, f"{MEI}staffDef", {"n": "2", "lines": "5"})
    section = ET.SubElement(score, f"{MEI}section")
    for measure in measures:
        section.append(measure)
    if extra:
        measures[0].extend(extra)
    return mei


def test_blind_packet_validator_rejects_anchored_and_accepts_fresh_blind(tmp_path: Path) -> None:
    stage2, stage3, _ = _minimal_bundle(tmp_path)
    blind = pkt.build_audit_packet(None, stage2, stage3, unit="unit", mode="blind")
    pkt.validate_blind_audit_packet(blind.read_text(encoding="utf-8"))

    anchored_live = RUNS / "part1_13_ich_ruf_zu_dir/stage3/stage3_audit_packet_00095.md"
    if anchored_live.is_file():
        with pytest.raises(ValueError):
            pkt.validate_blind_audit_packet(anchored_live.read_text(encoding="utf-8"))
    anchored = pkt.build_audit_packet(None, stage2, stage3, unit="unit", mode="anchored")
    with pytest.raises(ValueError):
        pkt.validate_blind_audit_packet(anchored.read_text(encoding="utf-8"))

    missing_mode = "Blind packet without the required header\n- BSB Facsimile System PNG: `x`\n"
    with pytest.raises(ValueError, match="Mode: blind"):
        pkt.validate_blind_audit_packet(missing_mode)
    mixed = "Mode: blind\n- Staff 1 DSL: `c4:1`\n"
    with pytest.raises(ValueError, match="Staff DSL"):
        pkt.validate_blind_audit_packet(mixed)


def _write_stage3a_receipt(tmp_path: Path, *, mode: str, artifacts: dict[str, Path]) -> Path:
    receipt = tmp_path / "stage3a_audit_receipt.json"
    write_receipt(receipt, build_stage3a_receipt(
        root=tmp_path, artifacts=artifacts, context={"mode": mode, "model": "inherit"},
    ))
    return receipt


def test_findings_selection_respects_mode_receipt_and_stale_comparison(tmp_path: Path) -> None:
    (tmp_path / "stage3_audit_findings.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "stage3_comparison_findings.json").write_text('{"slices":[]}\n', encoding="utf-8")
    assert s3c.select_stage3_findings_json(tmp_path, mode="anchored") == "stage3_audit_findings.json"
    assert s3c.select_stage3_findings_json(tmp_path, mode="blind_comparison") == "stage3_comparison_findings.json"
    # Neighboring: explicit findings_json wins even when a comparison file exists.
    assert s3c.select_stage3_findings_json(
        tmp_path, mode="anchored", findings_json="custom_findings.json",
    ) == "custom_findings.json"

    packet = tmp_path / "packet.md"
    packet.write_text("Mode: blind\n", encoding="utf-8")
    readings = tmp_path / "stage3_blind_readings.json"
    readings.write_text("[]\n", encoding="utf-8")
    comparison = tmp_path / "stage3_comparison_findings.json"
    comparison.write_text('{"slices":[]}\n', encoding="utf-8")
    _write_stage3a_receipt(tmp_path, mode="blind", artifacts={
        "readings": readings, "findings": comparison, "packet": packet,
    })
    assert s3c.select_stage3_findings_json(tmp_path, mode=None, root=tmp_path) == "stage3_comparison_findings.json"
    rec = verify_stage3a_receipt(tmp_path / "stage3a_audit_receipt.json", root=tmp_path)
    assert resolve_recorded_stage3_findings_path(tmp_path, tmp_path, rec).name == "stage3_comparison_findings.json"

    os.utime(comparison, ns=(1, 1))
    os.utime(readings, ns=(10**18, 10**18))
    with pytest.raises(ValueError, match="older"):
        s3c.select_stage3_findings_json(tmp_path, mode=None, root=tmp_path)

    comparison.unlink()
    _write_stage3a_receipt(tmp_path, mode="blind", artifacts={"readings": readings, "packet": packet})
    with pytest.raises(ValueError, match="no comparison findings"):
        s3c.select_stage3_findings_json(tmp_path, mode="blind_comparison", root=tmp_path)


def test_compare_readings_merges_half_page_slices_and_flags_duplicates(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    m1 = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    m2 = compile_measure_dsl({"1": ["d4:1"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure
    _write_mei(mei, [m1, m2])
    s2 = tmp_path / "s2"
    s3 = tmp_path / "s3"
    s2.mkdir(); s3.mkdir()
    (s2 / "unit_stage2.mei").write_bytes(mei.read_bytes())
    slice1 = {
        "bsb_stem": "unit", "page": 1,
        "page_edge_ties": {"m1_incoming": ["c4"], "last_bar_outgoing": []},
        "measures": [{"system": 1, "measure_n": "1", "measure_id": "m1",
                      "staff_dsl": {"1": ["c4:1"], "2": ["mRest"]}}],
    }
    slice2 = {
        "bsb_stem": "unit", "page": 1,
        "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": ["d4"]},
        "measures": [{"system": 2, "measure_n": "2", "measure_id": "m2",
                      "staff_dsl": {"1": ["d4:1"], "2": ["mRest"]}}],
    }
    (s3 / "stage3_blind_readings.json").write_text(json.dumps([slice1, slice2]), encoding="utf-8")
    merged = cr.compare_readings_files(stage2_dir=s2, stage3_dir=s3)
    assert merged["summary"]["measures_compared"] == 2
    assert merged["summary"]["disputed_measures"] == 0
    assert merged["page_edge_ties"]["unit"]["m1_incoming"] == ["c4"]
    assert merged["page_edge_ties"]["unit"]["last_bar_outgoing"] == ["d4"]

    dup = dict(slice2)
    dup["measures"] = [slice1["measures"][0]]
    (s3 / "stage3_blind_readings.json").write_text(json.dumps([slice1, dup, slice2]), encoding="utf-8")
    dup_out = cr.compare_readings_files(stage2_dir=s2, stage3_dir=s3)
    assert any(f.get("comparator_status") == "duplicate_reading" for sl in dup_out["slices"] for f in sl["findings"])


def test_compare_readings_mixed_tuplet_ordinary_does_not_crash(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    measure = compile_measure_dsl(
        {"1": ["c4:4 tuplet(3:2)[d4:8 e4:8 f4:8] g4:4"], "2": ["mRest"]},
        measure_id="m1", measure_n="1",
    ).measure
    _write_mei(mei, [measure])
    out = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["a4:4 tuplet(3:2)[d4:8 e4:8 f4:8] g4:4"], "2": ["mRest"]}}],
        stem="unit",
    )
    cats = out["findings"][0]["dispute_categories"]
    assert "pitch" in cats
    assert "accidental" not in cats

    real = RUNS / "part1_13_ich_ruf_zu_dir/stage2/bsb00023110_00087_stage2.mei"
    if real.is_file():
        root = ET.parse(real).getroot()
        measure = next((m for m in root.iter(f"{MEI}measure") if m.get("n") == "29"), None)
        if measure is not None:
            from ai_editorial_loop.dsl import mei_measure_to_dsl
            dsl = mei_measure_to_dsl(measure, all_ties=list(root.iter(f"{MEI}tie")), include_ids=False)
            mutated = {k: list(v) for k, v in dsl.items()}
            staff = next(iter(mutated))
            mutated[staff][0] = mutated[staff][0].replace("c", "d", 1) if "c" in mutated[staff][0] else ("a" + mutated[staff][0][1:])
            # Neighboring real mixed polyphony must compare without TypeError.
            cr.compare_unit_readings(
                real,
                [{"system": 1, "measure_n": "29", "measure_id": measure.get(XML_ID), "staff_dsl": mutated}],
                stem="bsb00023110_00087",
            )


def test_compare_readings_cross_staff_chord_is_not_an_exact_match(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    measure = compile_measure_dsl({"1": ["(c4 e4):1@s2"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    _write_mei(mei, [measure])
    out = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["(c4 e4):1"], "2": ["mRest"]}}],
        stem="unit",
    )
    assert out["findings"]
    assert "cross_staff" in out["findings"][0]["dispute_categories"]

    same = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["(c4 e4):1@s2"], "2": ["mRest"]}}],
        stem="unit",
    )
    assert same["findings"] == []


def test_canonical_keeps_tuplets_fermatas_and_executable_stays_lossless(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    measure = compile_measure_dsl(
        {"1": ["tuplet(3:2)[c4:8 d4:8 e4:8] tuplet(3:2)[f4:8 g4:8 a4:8] b4:4@fermata"], "2": ["mRest"]},
        measure_id="m1", measure_n="1",
    ).measure
    _write_mei(mei, [measure])
    out = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["[tuplet(3:2)[c4:8 d4:8 e4:8]] tuplet(3:2)[f4:8 g4:8 a4:8] c5:4@fermata:up"], "2": ["mRest"]}}],
        stem="unit",
    )
    finding = out["findings"][0]
    display = json.dumps(finding["stage3a_reading"])
    executable = json.dumps(finding["stage3a_executable_reading"])
    assert display.count("tuplet(3:2)") == 2
    assert "@fermata" in display
    assert ":up" in executable
    assert "[" in executable

    slices = [{
        "bsb_stem": "unit", "page": 1,
        "findings": [{
            "measure_id": "m1", "measure_n": "1", "system": 1, "severity": "major", "category": "pitch",
            "description": "diff", "stage2_reading": finding["stage2_reading"],
            "stage3a_reading": finding["stage3a_reading"],
            "stage3a_executable_reading": finding["stage3a_executable_reading"],
            "dispute_categories": finding["dispute_categories"],
        }],
    }]
    index = {"unit": {"by_mid": {"m1": {
        "system": 1, "measure_id": "m1", "measure_n": "1",
        "facs_system_png": "sys.png", "facs_measure_png": "m.png",
        "meter": {"count": 4, "unit": 4}, "clefs_entering": {}, "right_barline": None,
        "incoming_state": {}, "kritische_bemerkungen": [],
    }}, "by_mn": {}, "ordered": []}}
    batches, _ = s3c.build_adjudication_batches(slices, index)
    prompt = s3c.build_adjudication_prompt(batches[0], "work")
    assert "executable" not in prompt
    assert "stage3a_executable_reading" not in prompt


def test_page_edge_tie_stripping_keeps_intrabar_and_interior_ties(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    m1 = compile_measure_dsl({"1": ["g4:2~ g4:8 r:8 r:2"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    m2 = compile_measure_dsl({"1": ["c4:2~ c4:2"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure
    m3 = compile_measure_dsl({"1": ["~c4:2 d4:2"], "2": ["mRest"]}, measure_id="m3", measure_n="3").measure
    _write_mei(mei, [m1, m2, m3])
    # Interior cross-bar tie m2->m3 must be written onto the page.
    root = ET.parse(mei).getroot()
    n_out = [n for n in m2.iter(f"{MEI}note")][-1]
    n_in = next(m3.iter(f"{MEI}note"))
    # compile already encoded ties inside measures; add cross-bar tie between m2 last and m3 first if missing
    ET.SubElement(m2, f"{MEI}tie", {XML_ID: "t_cross", "startid": f"#{n_out.get(XML_ID)}", "endid": f"#{n_in.get(XML_ID)}"})
    # rewrite file from original compiled measures plus cross tie
    mei_el = _wrap_score([m1, m2, m3])
    path = tmp_path / "page.mei"
    path.write_bytes(ET.tostring(mei_el, encoding="utf-8", xml_declaration=True))

    dropped_intra = cr.compare_unit_readings(
        path,
        [
            {"system": 1, "measure_n": "1", "measure_id": "m1",
             "staff_dsl": {"1": ["g4:2 g4:8 r:8 r:2"], "2": ["mRest"]}},
            {"system": 1, "measure_n": "2", "measure_id": "m2",
             "staff_dsl": {"1": ["c4:2~ c4:2"], "2": ["mRest"]}},
            {"system": 1, "measure_n": "3", "measure_id": "m3",
             "staff_dsl": {"1": ["~c4:2 d4:2"], "2": ["mRest"]}},
        ],
        stem="unit",
    )
    m1f = next(f for f in dropped_intra["findings"] if f["measure_id"] == "m1")
    assert "tie" in m1f["dispute_categories"]

    dropped_interior = cr.compare_unit_readings(
        path,
        [
            {"system": 1, "measure_n": "1", "measure_id": "m1",
             "staff_dsl": {"1": ["g4:2~ g4:8 r:8 r:2"], "2": ["mRest"]}},
            {"system": 1, "measure_n": "2", "measure_id": "m2",
             "staff_dsl": {"1": ["c4:2 c4:2"], "2": ["mRest"]}},
            {"system": 1, "measure_n": "3", "measure_id": "m3",
             "staff_dsl": {"1": ["c4:2 d4:2"], "2": ["mRest"]}},
        ],
        stem="unit",
    )
    m2f = next(f for f in dropped_interior["findings"] if f["measure_id"] == "m2")
    assert "tie" in m2f["dispute_categories"]


def test_dispute_categories_accidentals_pitch_and_duration(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    measure = compile_measure_dsl(
        {"1": ["c#4:4 c4:4 c4:4 c4:4"], "2": ["d4:4 d4:4 d4:4 d4:4"]},
        measure_id="m1", measure_n="1",
    ).measure
    _write_mei(mei, [measure])
    swapped = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["c4:4 c4:4 c4:4 c4:4"], "2": ["d#4:4 d4:4 d4:4 d4:4"]}}],
        stem="unit",
    )
    assert swapped["findings"][0]["dispute_categories"] == ["accidental"]

    pitch_only = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["c#4:4 d4:4 c4:4 c4:4"], "2": ["d4:4 d4:4 d4:4 d4:4"]}}],
        stem="unit",
    )
    assert pitch_only["findings"][0]["dispute_categories"] == ["pitch"]

    both = cr.compare_unit_readings(
        mei,
        [{"system": 1, "measure_n": "1", "measure_id": "m1",
          "staff_dsl": {"1": ["e4:1"], "2": ["d4:4 d4:4 d4:4 d4:4"]}}],
        stem="unit",
    )
    cats = set(both["findings"][0]["dispute_categories"])
    assert {"pitch", "rhythm"} <= cats


def test_page_wide_control_index_includes_incoming_cross_bar_slur(tmp_path: Path) -> None:
    m1 = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    m2 = compile_measure_dsl({"1": ["d4:1"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure
    n1 = next(m1.iter(f"{MEI}note")).get(XML_ID)
    n2 = next(m2.iter(f"{MEI}note")).get(XML_ID)
    slur = ET.Element(f"{MEI}slur", {XML_ID: "sl1", "startid": f"#{n1}", "endid": f"#{n2}"})
    mei_el = _wrap_score([m1, m2], extra=[slur])
    path = tmp_path / "unit_stage2.mei"
    path.write_bytes(ET.tostring(mei_el, encoding="utf-8", xml_declaration=True))
    indexed = cr.index_page_non_dsl_controls(mei_el)
    assert any(c["xml_id"] == "sl1" for c in indexed.get("m2", []))

    out = cr.compare_unit_readings(
        path,
        [
            {"system": 1, "measure_n": "1", "measure_id": "m1", "staff_dsl": {"1": ["e4:1"], "2": ["mRest"]}},
            {"system": 1, "measure_n": "2", "measure_id": "m2", "staff_dsl": {"1": ["e4:1"], "2": ["mRest"]}},
        ],
        stem="unit",
    )
    m2f = next(f for f in out["findings"] if f["measure_id"] == "m2")
    assert m2f["stage2_has_non_dsl_controls"] is True

    stage2 = tmp_path / "stage2"
    stage2.mkdir()
    (stage2 / "unit_stage2.mei").write_bytes(path.read_bytes())
    bundles = [{
        "system": 1, "measure_count": 2, "incoming_state": {}, "crops": {},
        "measures": [
            {"measure_id": "m1", "measure_n": "1", "crops": {"facs_measure_png": "a.png"}},
            {"measure_id": "m2", "measure_n": "2", "crops": {"facs_measure_png": "b.png"}},
        ],
    }]
    bpath = stage2 / "unit_bundles.json"
    bpath.write_text(json.dumps(bundles), encoding="utf-8")
    (stage2 / "unit_stage2_report.json").write_text(json.dumps({
        "unit_id": "unit", "final_mei": str(stage2 / "unit_stage2.mei"),
        "final_summary": {"bundles_json": str(bpath)},
    }), encoding="utf-8")
    index = s3c.load_stage2_bundle_index(stage2)
    assert index["unit"]["by_mid"]["m2"]["stage2_has_non_dsl_controls"] is True


def test_blind_prompt_includes_measure_id_and_clean_prose() -> None:
    assert "Verovio" not in s3c.BLIND_ADJUDICATOR_INSTRUCTIONS
    assert "Stage-2" not in s3c.BLIND_ADJUDICATOR_INSTRUCTIONS
    slices = [{"bsb_stem": "unit", "page": 1, "findings": [{
        "measure_id": "m9", "measure_n": "9", "system": 2, "severity": "major", "category": "pitch",
        "stage2_reading": {"staff_dsl": {"1": ["c4:1"]}},
        "stage3a_reading": {"staff_dsl": {"1": ["d4:1"]}},
        "dispute_categories": ["pitch"],
    }]}]
    index = {"unit": {"by_mid": {"m9": {
        "system": 2, "measure_id": "m9", "measure_n": "9",
        "facs_measure_png": "m9.png", "facs_system_png": "sys.png",
        "meter": {}, "incoming_state": {}, "clefs_entering": {},
    }}, "by_mn": {}, "ordered": []}}
    batches, _ = s3c.build_adjudication_batches(slices, index, mode="blind_comparison")
    prompt = s3c.build_adjudication_prompt(batches[0], "work")
    assert "## m.9 (`m9`, System 2, dispute:" in prompt
    assert "Verovio" not in prompt and "Stage-2" not in prompt
    anchored = s3c.build_adjudication_batches(
        [{"bsb_stem": "unit", "page": 1, "findings": [{
            "measure_id": "m9", "measure_n": "9", "system": 2, "severity": "major", "category": "pitch",
        }]}],
        index, mode="anchored",
    )[0]
    aprompt = s3c.build_adjudication_prompt(anchored[0], "work")
    assert "Stage-2 Verovio" in aprompt


def test_replacement_validation_rejects_empty_layers_and_underfull_bars(tmp_path: Path) -> None:
    assert s3c._validate_staff_dsl_replacement(
        {"1": []}, measure_id="m1", measure_n="1", meter={"count": 4, "unit": 4},
    ) is False
    assert s3c._validate_staff_dsl_replacement(
        {"1": ["c4:4"]}, measure_id="m1", measure_n="1", meter={"count": 4, "unit": 4},
    ) is False
    assert s3c._validate_staff_dsl_replacement(
        {"1": ["c4:1"]}, measure_id="m1", measure_n="1", meter={"count": 4, "unit": 4},
        right="bogus",
    ) is False
    assert s3c._validate_staff_dsl_replacement(
        {"1": ["c4:1"]}, measure_id="m1", measure_n="1", meter={"count": 4, "unit": 4},
    ) is True

    batches = [{
        "batch_id": "unit", "stem": "unit", "mode": "anchored",
        "measures": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "findings": [{"category": "rhythm"}],
            "meter": {"count": 4, "unit": 4},
            "stage2_has_non_dsl_controls": False,
        }],
    }]
    rollup = s3c.aggregate_adjudications(
        [{"stem": "unit", "batch_notes": "", "decisions": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "verdict": "confirmed", "confidence": "high", "evidence": "x",
            "layer_duration_check": "1q",
            "ops": [{"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["c4:4"]}}],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=tmp_path / "bad", root=tmp_path,
    )
    assert rollup["counts_by_verdict"]["needs_coordinator_review"] == 1
    assert rollup["ops_by_unit"] == {}

    unknown = s3c.aggregate_adjudications(
        [{"stem": "unit", "batch_notes": "", "decisions": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "verdict": "confirmed", "confidence": "high", "evidence": "x",
            "layer_duration_check": "ok",
            "ops": [{"op": "invented_op", "measure_id": "m1"}],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=tmp_path / "unk", root=tmp_path,
    )
    assert unknown["counts_by_verdict"]["needs_coordinator_review"] == 1

    note_batches = [{
        "batch_id": "unit", "stem": "unit", "mode": "anchored",
        "measures": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "findings": [{"category": "rhythm"}],
            "stage2_has_non_dsl_controls": False,
        }],
    }]
    noted = s3c.aggregate_adjudications(
        [{"stem": "unit", "batch_notes": "", "decisions": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "verdict": "editorial_note", "confidence": "high", "evidence": "KB",
            "layer_duration_check": "n/a",
            "ops": [{"op": "add_dir", "measure_id": "m1", "text": "sic"}],
        }]}],
        batches=note_batches, total_input_findings=1, stage3_dir=tmp_path / "note", root=tmp_path,
    )
    assert noted["counts_by_tier"]["proposed"] == 1
    assert noted["proposed_ops_by_unit"]["unit"][0]["op"] == "add_dir"


def test_replace_op_clears_barlines_without_custom_none_clobber(tmp_path: Path) -> None:
    slices = [{
        "bsb_stem": "u1", "page": 1,
        "findings": [{
            "system": 1, "measure_n": "2", "measure_id": "m2", "severity": "major", "category": "barline",
            "stage2_reading": {"staff_dsl": {"1": ["a4:1"]}, "right": "dbl", "left": None, "metcon": "false"},
            "stage3a_reading": {"staff_dsl": {"1": ["b4:1"]}, "right": None, "left": None, "metcon": None},
            "stage3a_executable_reading": {"staff_dsl": {"1": ["b4:1"]}, "right": None, "left": None, "metcon": None},
            "dispute_categories": ["barline"],
        }],
    }]
    index = {"u1": {"by_mid": {"m2": {
        "system": 1, "measure_id": "m2", "measure_n": "2",
        "facs_measure_png": "m2.png", "facs_system_png": "sys.png",
        "meter": {"count": 4, "unit": 4}, "right_barline": "dbl",
        "incoming_state": {}, "clefs_entering": {},
    }}, "by_mn": {}, "ordered": []}}
    batches, _ = s3c.build_adjudication_batches(slices, index, seed="clear")
    item = batches[0]["measures"][0]
    label = "A" if item["blind_key"]["A"] == "stage3a" else "B"
    rollup = s3c.aggregate_adjudications(
        [{"batch_id": batches[0]["batch_id"], "stem": "u1", "batch_notes": "", "decisions": [{
            "measure_id": "m2", "measure_n": "2", "system": 1,
            "staff_line_or_space": "x", "pitch_reading": "b4", "chosen_reading": label,
            "confidence": "high", "evidence": "print", "layer_duration_check": "ok",
            "custom_staff_dsl": None, "custom_right_barline": None, "custom_metcon": None,
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=tmp_path / "clr", root=tmp_path,
    )
    op = rollup["ops_by_unit"]["u1"][0]
    assert op["right"] is None and op["metcon"] is None

    custom_batches, _ = s3c.build_adjudication_batches(slices, index, seed="clear")
    custom = s3c.aggregate_adjudications(
        [{"batch_id": custom_batches[0]["batch_id"], "stem": "u1", "batch_notes": "", "decisions": [{
            "measure_id": "m2", "measure_n": "2", "system": 1,
            "staff_line_or_space": "x", "pitch_reading": "b4", "chosen_reading": "custom",
            "confidence": "high", "evidence": "print", "layer_duration_check": "ok",
            "custom_staff_dsl": {"1": ["b4:1"]}, "custom_right_barline": "", "custom_metcon": None,
        }]}],
        batches=custom_batches, total_input_findings=1, stage3_dir=tmp_path / "cust", root=tmp_path,
    )
    cop = custom["ops_by_unit"]["u1"][0]
    assert "right" in cop


def test_persisted_adjudications_store_effective_verdicts(tmp_path: Path) -> None:
    batches = [{
        "batch_id": "unit", "stem": "unit", "mode": "anchored",
        "measures": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "findings": [{"category": "pitch"}],
            "stage2_has_non_dsl_controls": False,
        }],
    }]
    stage3 = tmp_path / "persist"
    rollup = s3c.aggregate_adjudications(
        [{"stem": "unit", "batch_notes": "raw notes", "decisions": [{
            "measure_id": "m1", "measure_n": "1", "system": 1,
            "verdict": "editorial_note", "confidence": "high",
            "evidence": "escape", "layer_duration_check": "n/a", "ops": [],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=stage3, root=tmp_path,
    )
    persisted = json.loads((stage3 / "stage3_adjudications.json").read_text(encoding="utf-8"))
    dec = persisted[0]["decisions"][0]
    assert dec["verdict"] == "needs_coordinator_review"
    assert dec["decision_tier"] == "rejected"
    assert dec["raw_decision"]["verdict"] == "editorial_note"
    assert persisted[0]["raw_batch_notes"] == "raw notes"
    assert rollup["decisions"][0]["verdict"] == dec["verdict"]


def test_empty_batches_reconcile_and_audited_stems_cleanup(tmp_path: Path) -> None:
    (tmp_path / "stage3_ops_u_clean.json").write_text("{}", encoding="utf-8")
    (tmp_path / "stage3_ops_u_other.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="1-to-1"):
        s3c.aggregate_adjudications(
            [{"stem": "u1", "decisions": [{"measure_id": "m1", "verdict": "confirmed", "ops": []}]}],
            batches=[], total_input_findings=0, stage3_dir=tmp_path, root=tmp_path,
        )
    s3c.aggregate_adjudications(
        [], batches=[], total_input_findings=0, stage3_dir=tmp_path, root=tmp_path,
        audited_stems={"u_clean"},
    )
    assert not (tmp_path / "stage3_ops_u_clean.json").exists()
    assert (tmp_path / "stage3_ops_u_other.json").exists()


def test_strict_bundle_lookup_requires_exact_id_and_facs_crop() -> None:
    index = {"unit": {
        "by_mid": {"m1": {"measure_id": "m1", "measure_n": "1", "facs_measure_png": "m1.png"}},
        "by_mn": {"1": {"measure_id": "m1", "measure_n": "1", "facs_measure_png": "m1.png"}},
        "ordered": [],
    }}
    with pytest.raises((KeyError, ValueError)):
        s3c.build_adjudication_batches(
            [{"bsb_stem": "unit", "page": 1, "findings": [{
                "measure_id": "WRONG", "measure_n": "1", "system": 1, "severity": "major", "category": "pitch",
            }]}],
            index,
        )
    # Neighboring: empty measure_id may fall back to measure_n.
    batches, total = s3c.build_adjudication_batches(
        [{"bsb_stem": "unit", "page": 1, "findings": [{
            "measure_id": "", "measure_n": "1", "system": 1, "severity": "major", "category": "pitch",
        }]}],
        index,
    )
    assert total == 1 and batches[0]["measures"][0]["measure_id"] == "m1"

    missing_crop = {"unit": {
        "by_mid": {"m1": {"measure_id": "m1", "measure_n": "1", "facs_measure_png": ""}},
        "by_mn": {}, "ordered": [],
    }}
    with pytest.raises((KeyError, ValueError)):
        s3c.build_adjudication_batches(
            [{"bsb_stem": "unit", "page": 1, "findings": [{
                "measure_id": "m1", "measure_n": "1", "system": 1, "severity": "major", "category": "pitch",
            }]}],
            missing_crop, strict_bundles=True,
        )


def test_dsl_rejects_malformed_layers_and_nonpositive_tuplets() -> None:
    for spec in ({"1": [None]}, {"1": []}, {"1": [123]}, {"1": ""}, {"1": None}):
        with pytest.raises(DSLSyntaxError):
            compile_measure_dsl(spec, measure_id="m1", measure_n="1")
    with pytest.raises(DSLSyntaxError):
        compile_measure_dsl({"1": ["tuplet(0:2)[c4:1]"]}, measure_id="m1", measure_n="1")
    with pytest.raises(DSLSyntaxError):
        compile_measure_dsl({"1": ["tuplet(3:0)[c4:8 c4:8 c4:8]"]}, measure_id="m1", measure_n="1")
    compile_measure_dsl({"1": ["tuplet(3:2)[c4:8 c4:8 c4:8] c4:2."], "2": ["mRest"]}, measure_id="m1", measure_n="1")


def test_originating_edge_ties_and_empty_cross_staff() -> None:
    m1 = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    m2 = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure
    root = _wrap_score([m1, m2])
    patched, _ = apply_patch_ops(root, [
        {"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["c4:2~ r:2"], "2": ["mRest"]}},
    ])
    assert list(patched.iter(f"{MEI}tie")) == []

    patched_in, _ = apply_patch_ops(root, [
        {"op": "replace_measure_dsl", "measure_id": "m2", "staff_dsl": {"1": ["r:2 ~c4:2"], "2": ["mRest"]}},
    ])
    assert list(patched_in.iter(f"{MEI}tie")) == []

    true_root = _wrap_score([
        compile_measure_dsl({"1": ["r:2 c4:2"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure,
        compile_measure_dsl({"1": ["c4:2 r:2"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure,
    ])
    linked, _ = apply_patch_ops(true_root, [
        {"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["r:2 c4:2~"], "2": ["mRest"]}},
        {"op": "replace_measure_dsl", "measure_id": "m2", "staff_dsl": {"1": ["~c4:2 r:2"], "2": ["mRest"]}},
    ])
    assert len(list(linked.iter(f"{MEI}tie"))) == 1

    chord_root = _wrap_score([
        compile_measure_dsl({"1": ["(c4 e4):1"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure,
        compile_measure_dsl({"1": ["(c4 g4):1"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure,
    ])
    chord_linked, _ = apply_patch_ops(chord_root, [
        {"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["(c4 e4):1~"], "2": ["mRest"]}},
        {"op": "replace_measure_dsl", "measure_id": "m2", "staff_dsl": {"1": ["(~c4 g4):1"], "2": ["mRest"]}},
    ])
    assert len(list(chord_linked.iter(f"{MEI}tie"))) >= 1

    n1 = next(m1.iter(f"{MEI}note")).get(XML_ID)
    with pytest.raises((PatchError, DSLSyntaxError)):
        apply_patch_ops(root, [{"op": "set_cross_staff", "event_ids": [n1], "staff_n": ""}])
    ok, _ = apply_patch_ops(root, [{"op": "set_cross_staff", "event_ids": [n1], "stem_dir": "up"}])
    assert next(ok.iter(f"{MEI}note")).get("stem.dir") == "up"


def test_stage2_malformed_ops_are_atomic_and_soft_lint_queue_rebuilds() -> None:
    ops, err = s2g.measure_ops_or_error({"ops": [{"op": "set_pitch", "note_id": "n1"}, "bad"]})
    assert ops is None and err
    good, err2 = s2g.measure_ops_or_error({"ops": [{"op": "set_pitch", "note_id": "n1", "pname": "d", "oct": 4}]})
    assert err2 is None and good and good[0]["op"] == "set_pitch"
    none_ops, err3 = s2g.measure_ops_or_error({"measure_id": "m1"})
    assert err3 is None and none_ops == []

    queue = s2g.build_review_queue(
        prior_items=[
            {"system": 2, "measure_id": "m2", "reason": "medium_confidence"},
            {"system": 2, "measure_id": "stale", "reason": "soft_lint", "check": "octave_displacement"},
            {"system": 1, "measure_id": "m1", "reason": "agent_doubt"},
        ],
        executed_systems={1},
        system_edits_raw={"1": {"measures": [{
            "measure_id": "m1", "measure_n": "1", "confidence": "medium", "doubts": ["smudge"],
        }]}},
        gate_by_sys={
            1: [{"stage": "musical_lint", "severity": "warning", "check": "octave_displacement",
                 "measure_n": "1", "measure_id": "", "staff_n": "1", "message": "leap"}],
            2: [{"stage": "musical_lint", "severity": "warning", "check": "same_staff_unison",
                 "measure_n": "2", "measure_id": "", "staff_n": "1", "message": "unison"}],
        },
        bundles=[
            {"system": 1, "measures": [{"measure_id": "mid1", "measure_n": "1"}]},
            {"system": 2, "measures": [{"measure_id": "mid2", "measure_n": "2"}]},
        ],
    )
    reasons = [(item["system"], item["reason"], item.get("measure_id")) for item in queue]
    assert (2, "medium_confidence", "m2") in reasons
    assert (1, "medium_confidence", "m1") in reasons
    assert (1, "agent_doubt", "m1") in reasons
    assert (1, "soft_lint", "mid1") in reasons
    assert (2, "soft_lint", "mid2") in reasons
    assert not any(item.get("measure_id") == "stale" for item in queue)


def test_compare_readings_normalizes_default_single_barline_and_true_metcon(tmp_path: Path) -> None:
    mei = tmp_path / "unit_stage2.mei"
    m1 = compile_measure_dsl({"1": ["c4:4 c4:4 c4:4 c4:4"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    _write_mei(mei, [m1])
    out = cr.compare_unit_readings(
        mei,
        [{
            "system": 1, "measure_n": "1", "measure_id": "m1",
            "staff_dsl": {"1": ["c4:4 c4:4 c4:4 c4:4"], "2": ["mRest"]},
            "right_barline": "single", "left_barline": None, "metcon": "true",
        }],
        stem="unit",
        printed_page=1,
        bundles=[{"system": 1, "measures": [{"measure_id": "m1", "measure_n": "1"}]}],
    )
    assert out["exact_matches"] == 1
    assert out["findings"] == []

    # Non-default right barline or metcon="false" must still be flagged.
    diff = cr.compare_unit_readings(
        mei,
        [{
            "system": 1, "measure_n": "1", "measure_id": "m1",
            "staff_dsl": {"1": ["c4:4 c4:4 c4:4 c4:4"], "2": ["mRest"]},
            "right_barline": "dbl", "left_barline": None, "metcon": "false",
        }],
        stem="unit",
        printed_page=1,
        bundles=[{"system": 1, "measures": [{"measure_id": "m1", "measure_n": "1"}]}],
    )
    assert diff["disputed_measures"] == 1
    assert "barline" in diff["findings"][0]["dispute_categories"]

    wf_src = (ROOT / "scripts" / "workflows" / "stage3_visual_audit.py").read_text(encoding="utf-8")
    assert "NEVER abbreviate `breve` as `br`" in wf_src
    assert "Full-measure silence MUST be `mRest`" in wf_src
    assert "right_barline: null" in wf_src
