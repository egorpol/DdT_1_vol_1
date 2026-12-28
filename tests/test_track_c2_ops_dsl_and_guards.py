"""Track C2: typed ops registry, missing DSL/patch ops, conservation, clefs, Stage 0 barlines."""
from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.dsl import (
    DSLSyntaxError,
    MEI,
    MEI_NS,
    XML_ID,
    compile_measure_dsl,
    mei_measure_to_dsl,
    parse_layer_dsl,
    sync_measure_clefs,
)
from ai_editorial_loop.op_registry import (
    CONSERVATION_CATEGORIES,
    KNOWN_PATCH_OPS,
    OPS,
    OpValidationError,
    build_ops_json_schema,
    build_ops_workflow_schema,
    render_ops_prompt_reference,
    validate_op,
    validate_ops,
)
from ai_editorial_loop.patch_ops import PatchError, _op_target_measure_ids, apply_patch_ops
from ai_editorial_loop.render import render_mei_to_svg_pages
from ai_editorial_loop import stage2_workflow_common as s2c
from ai_editorial_loop import stage3_adjudication_common as s3c
import compare_readings as cr
import musical_lint
import stage0_prepass as s0
from edition_pipeline.cross_page_ties import allocate_cross_page_tie_id, existing_tie_pairs
from edition_pipeline.replay import LedgerError, apply_and_record_ledger_ops, inspect_legacy_stage3_unit
from edition_pipeline.work_spec import validate_work_level_ops

RNG = etree.RelaxNG(etree.parse(str(ROOT / "schemas/mei-CMN-5.1.rng")))
RUNS = ROOT / "validation/runs"
FINALS = ROOT / "01_scheidt_tabulatura_nova_final"


def _wrap(*measures: ET.Element, surfaces: list[tuple[str, int]] | None = None) -> ET.Element:
    ET.register_namespace("", MEI_NS)
    mei = ET.Element(f"{MEI}mei", {"meiversion": "5.1+CMN"})
    head = ET.SubElement(mei, f"{MEI}meiHead")
    fd = ET.SubElement(head, f"{MEI}fileDesc")
    ts = ET.SubElement(fd, f"{MEI}titleStmt")
    ET.SubElement(ts, f"{MEI}title").text = "C2"
    ET.SubElement(fd, f"{MEI}pubStmt")
    music = ET.SubElement(mei, f"{MEI}music")
    if surfaces:
        facs = ET.SubElement(music, f"{MEI}facsimile")
        for sid, page in surfaces:
            surf = ET.SubElement(facs, f"{MEI}surface", {
                XML_ID: sid, "n": "1", "ulx": "0", "uly": "0", "lrx": "500", "lry": "500",
                "corresp": f"https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/{page}",
            })
            ET.SubElement(surf, f"{MEI}graphic", {
                "target": f"https://api.digitale-sammlungen.de/iiif/image/v2/bsb00023110_{page:05d}/full/full/0/default.jpg",
                "width": "500", "height": "500",
            })
    body = ET.SubElement(music, f"{MEI}body")
    mdiv = ET.SubElement(body, f"{MEI}mdiv")
    score = ET.SubElement(mdiv, f"{MEI}score")
    sd = ET.SubElement(score, f"{MEI}scoreDef")
    sg = ET.SubElement(sd, f"{MEI}staffGrp")
    for sn, sh, ln in (("1", "G", "2"), ("2", "F", "4")):
        sdef = ET.SubElement(sg, f"{MEI}staffDef", {"n": sn, "lines": "5", "clef.shape": sh, "clef.line": ln})
        ET.SubElement(sdef, f"{MEI}meterSig", {"count": "4", "unit": "2", "sym": "cut"})
    sec = ET.SubElement(score, f"{MEI}section")
    for m in measures:
        sec.append(m)
    return mei


def _assert_rng(root: ET.Element) -> None:
    doc = etree.fromstring(ET.tostring(root, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)


def _positive_ops() -> list[dict]:
    return [
        {"op": "set_pitch", "note_id": "n1", "pname": "f", "oct": 4},
        {"op": "set_dur", "event_id": "n1", "dur": "2", "dots": 0},
        {"op": "set_dur", "note_id": "n1", "dur": "4"},
        {"op": "set_accid", "note_id": "n1", "accid": "s"},
        {"op": "add_tie", "startid": "n1", "endid": "n2", "curvedir": "above"},
        {"op": "remove_tie", "tie_id": "t1"},
        {"op": "remove_tie", "startid": "n1", "endid": "n2"},
        {"op": "add_slur", "startid": "n1", "endid": "n2", "staff_n": "1", "curvedir": "below"},
        {"op": "remove_slur", "slur_id": "sl1"},
        {"op": "add_dir", "measure_id": "m1", "text": "Solo", "staff_n": "1", "tstamp": "1", "place": "above"},
        {"op": "insert_breve_rest", "measure_id": "m1", "staff_n": "1", "layer_n": "1", "position": "start"},
        {"op": "remove_space", "space_id": "sp1"},
        {"op": "remove_space", "measure_id": "m1", "staff_n": "1"},
        {"op": "replace_with_mrest", "measure_id": "m1", "staff_n": "2"},
        {"op": "set_clef", "shape": "C", "line": "3", "staff_n": "2", "measure_id": "m1", "position": "end"},
        {"op": "move_note_layer", "event_id": "n1", "target_layer_n": "2"},
        {"op": "delete_event", "event_id": "n1"},
        {"op": "set_barline", "measure_id": "m1", "right": "dbl"},
        {"op": "set_meter", "count": "4", "unit": "2", "sym": "cut"},
        {"op": "add_fermata", "measure_id": "m1", "startid": "n1", "staff_n": "1"},
        {"op": "add_editorial_annot", "measure_id": "m1", "plist": ["n1"], "text": "Restored."},
        {"op": "remove_editorial_annot", "annot_id": "annot1"},
        {"op": "update_editorial_annot", "annot_id": "annot1", "text": "Corrected."},
        {"op": "set_cross_staff", "event_ids": ["n1", "n2"], "staff_n": "2", "stem_dir": "up"},
        {"op": "replace_layer_dsl", "measure_id": "m1", "staff_n": "1", "layer_n": "1", "dsl": "d4:1"},
        {"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["c4:1"], "2": "mRest"}},
        {"op": "set_breaksec", "event_id": "n1", "breaksec": 1},
        {"op": "set_tuplet_visibility", "tuplet_id": "tup1", "num_visible": False, "bracket_visible": False},
        {"op": "set_curvedir", "control_id": "t1", "curvedir": "above"},
        {"op": "add_beam_span", "startid": "n1", "endid": "n2"},
        {"op": "remove_beam_span", "beam_span_id": "bs1"},
        {"op": "add_cross_page_tie", "from_page": 41, "to_page": 43, "startid": "n1", "endid": "n2"},
    ]


def test_pure_stdlib_import_under_python3_dash_s() -> None:
    proc = subprocess.run(
        [
            "python3", "-S", "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import ai_editorial_loop.op_registry, ai_editorial_loop.dsl, "
            "ai_editorial_loop.stage2_workflow_common, ai_editorial_loop.stage3_adjudication_common, "
            "edition_pipeline, edition_pipeline.work_spec, edition_pipeline.ledger, compare_readings, edition_cli; "
            "assert 'edition_pipeline.replay' not in sys.modules and 'edition_pipeline.finalize' not in sys.modules; "
            "print('STDLIB_OK')",
        ],
        cwd=str(ROOT), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "STDLIB_OK" in proc.stdout


def test_op_registry_validation_schema_prompt_and_historical_ops() -> None:
    assert len(OPS) == 29
    assert KNOWN_PATCH_OPS == s3c.KNOWN_PATCH_OPS
    for op in _positive_ops():
        validate_op(op)
    with pytest.raises(OpValidationError, match="unknown extra"):
        validate_op({"op": "set_pitch", "note_id": "n1", "pname": "c", "oct": 4, "extra": 1})
    for bad in (
        {"op": "set_pitch", "note_id": "n1", "pname": "c", "oct": True},
        {"op": "set_breaksec", "event_id": "n1", "breaksec": True},
        {"op": "add_cross_page_tie", "from_page": True, "to_page": 42, "startid": "n1", "endid": "n2"},
        {"op": "set_tuplet_visibility", "tuplet_id": "tup1", "num_visible": 1},
        {"op": "set_cross_staff", "event_id": "n1", "event_ids": ["n1"], "staff_n": "2"},
        {"op": "remove_tie", "tie_id": "t1", "startid": "n1", "endid": "n2"},
        {"op": "set_curvedir", "control_id": "t1", "startid": "n1", "endid": "n2", "curvedir": "above"},
    ):
        with pytest.raises(OpValidationError):
            validate_op(bad)
    raw = {"op": "set_dur", "note_id": "n1", "dur": "2"}
    snapshot = dict(raw)
    validate_op(raw)
    assert raw == snapshot
    strict = build_ops_json_schema(strict=True)
    assert strict["items"]["oneOf"]
    assert all(branch.get("additionalProperties") is False for branch in strict["items"]["oneOf"])
    workflow = build_ops_workflow_schema(stage="stage2")
    assert "set_breaksec" in workflow["items"]["properties"]["op"]["enum"]
    assert "add_cross_page_tie" not in workflow["items"]["properties"]["op"]["enum"]
    prompt = render_ops_prompt_reference(stage="stage2")
    assert "set_breaksec" in prompt and "note_id" not in prompt.split("set_breaksec")[1][:80]
    assert "doubts" in s2c.STANDING_INSTRUCTIONS
    assert '"right": "end"' in s2c.STANDING_INSTRUCTIONS
    assert s2c.SYSTEM_REPAIR_SCHEMA["properties"]["measures"]["items"]["properties"]["ops"]["items"]["properties"]["op"]["enum"]
    if RUNS.is_dir():
        s3_plans = list(RUNS.glob("*/stage3/stage3_patch_plan.json"))
        if s3_plans:
            s3_ops = []
            for plan in s3_plans:
                data = json.loads(plan.read_text(encoding="utf-8"))
                for ops in (data.get("ops_by_unit") or {}).values():
                    s3_ops.extend(ops)
            assert len(s3_ops) == 251
            validate_ops(s3_ops, stage="stage3b")
        s2_files = list(RUNS.glob("*/stage2/*_edits.json"))
        if s2_files:
            s2_ops = []
            for edits in s2_files:
                data = json.loads(edits.read_text(encoding="utf-8"))
                payload = data.get("system_edits") or data.get("systems") or data
                systems = payload.values() if isinstance(payload, dict) else payload
                for sysv in systems:
                    if isinstance(sysv, dict):
                        for measure in sysv.get("measures") or []:
                            s2_ops.extend(measure.get("ops") or [])
            assert len(s2_ops) == 7030
            validate_ops(s2_ops, stage="stage2")


@pytest.mark.parametrize("dsl", [
    "[a4:32 | b4:32]",
    "[a4:32| b4:32]",
    "[a4:32 |2 b4:32]",
    "[a4:32|2 b4:32]",
    "[(c4 e4):32| d4:32]",
])
def test_breaksec_dsl_spaced_and_unspaced(dsl: str) -> None:
    items = parse_layer_dsl(dsl)
    first = items[0].items[0]
    assert first.breaksec in (1, 2)


@pytest.mark.parametrize("dsl", [
    "a4:32 | b4:32",
    "[| a4:32 b4:32]",
    "[a4:32 b4:32 |]",
    "[a4:32 | | b4:32]",
    "[r:32 | a4:32]",
    "[a4:32 |0 b4:32]",
])
def test_breaksec_dsl_rejects_invalid_placement(dsl: str) -> None:
    with pytest.raises(DSLSyntaxError):
        parse_layer_dsl(dsl)


def test_breaksec_roundtrip_beam_and_nested_tuplet_and_set_breaksec() -> None:
    res = compile_measure_dsl(
        {"1": ["[a4:32 |2 b4:32 c4:16]", "[tuplet(3:2)[d4:32 | e4:32 f4:32]]"], "2": ["mRest"]},
        measure_id="m_bs", measure_n="1",
    )
    mei = _wrap(res.measure)
    _assert_rng(mei)
    rev = mei_measure_to_dsl(res.measure)
    assert "|2" in rev["1"][0]
    assert "|" in rev["1"][1]
    beamed = next(n for n in res.measure.iter(f"{MEI}note") if n.get("breaksec") == "2")
    nested = next(
        n for tup in res.measure.iter(f"{MEI}tuplet") for n in tup.iter(f"{MEI}note") if n.get("breaksec") == "1"
    )
    patched, _ = apply_patch_ops(mei, [{"op": "set_breaksec", "note_id": beamed.get(XML_ID), "breaksec": 1}])
    assert next(el for el in patched.iter(f"{MEI}note") if el.get(XML_ID) == beamed.get(XML_ID)).get("breaksec") == "1"
    cleared, _ = apply_patch_ops(patched, [{"op": "set_breaksec", "event_id": nested.get(XML_ID), "breaksec": None}])
    assert next(el for el in cleared.iter(f"{MEI}note") if el.get(XML_ID) == nested.get(XML_ID)).get("breaksec") is None
    plain = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m_plain", measure_n="1")
    plain_mei = _wrap(plain.measure)
    nid = next(plain_mei.iter(f"{MEI}note")).get(XML_ID)
    with pytest.raises(PatchError, match="beam"):
        apply_patch_ops(plain_mei, [{"op": "set_breaksec", "event_id": nid, "breaksec": 1}])


def _breaksec_signature(measure: ET.Element) -> list[tuple[str, str, str, str]]:
    return [
        (el.get("pname") or "", el.get("oct") or "", el.get("dur") or "", el.get("breaksec") or "")
        for el in measure.iter()
        if isinstance(el.tag, str) and el.get("breaksec")
    ]


def _strip_open_ties(dsl: dict[str, list[str]]) -> dict[str, list[str]]:
    return {
        staff: [re.sub(r"~(?=(?:@|:|\s|$))", "", layer) for layer in layers]
        for staff, layers in dsl.items()
    }


def test_breaksec_roundtrip_on_real_band1_measure() -> None:
    path = FINALS / "part1_06_passamezzo_corr.mei"
    if not path.is_file():
        pytest.skip("Band 1 part1_06 missing")
    root = ET.parse(path).getroot()
    m127 = next(m for m in root.iter(f"{MEI}measure") if m.get("n") == "127")
    rev = mei_measure_to_dsl(m127)
    blob = " ".join(tok for layers in rev.values() for tok in layers)
    assert "tuplet(3:2)" in blob and "] |" in blob
    for layers in rev.values():
        for layer in layers:
            parse_layer_dsl(layer)
    compiled = compile_measure_dsl(rev, measure_id=m127.get(XML_ID) or "m127", measure_n="127")
    assert _breaksec_signature(compiled.measure) == _breaksec_signature(m127)
    assert _strip_open_ties(mei_measure_to_dsl(compiled.measure)) == _strip_open_ties(rev)

    checked = 0
    for mei_path in sorted(FINALS.glob("*.mei")):
        page = ET.parse(mei_path).getroot()
        for measure in page.iter(f"{MEI}measure"):
            if not any(el.get("breaksec") for el in measure.iter() if isinstance(el.tag, str)):
                continue
            dsl = mei_measure_to_dsl(measure)
            for layers in dsl.values():
                for layer in layers:
                    parse_layer_dsl(layer)
            rebuilt = compile_measure_dsl(
                dsl, measure_id=measure.get(XML_ID) or "m", measure_n=measure.get("n") or "1",
            )
            assert _breaksec_signature(rebuilt.measure) == _breaksec_signature(measure)
            assert _strip_open_ties(mei_measure_to_dsl(rebuilt.measure)) == _strip_open_ties(dsl)
            checked += 1
    assert checked >= 1


def test_set_tuplet_visibility_set_clear_and_reject() -> None:
    res = compile_measure_dsl(
        {"1": ["tuplet(3:2)[c4:4 d4:4 e4:4] c4:2"], "2": ["mRest"]},
        measure_id="m_tup", measure_n="1",
    )
    mei = _wrap(res.measure)
    tup = next(mei.iter(f"{MEI}tuplet"))
    tid = tup.get(XML_ID)
    patched, _ = apply_patch_ops(mei, [{
        "op": "set_tuplet_visibility", "tuplet_id": tid,
        "num_visible": False, "bracket_visible": True,
        "num_place": "above", "bracket_place": "below", "num_format": "ratio",
    }])
    tup2 = next(el for el in patched.iter(f"{MEI}tuplet") if el.get(XML_ID) == tid)
    assert tup2.get("num.visible") == "false"
    assert tup2.get("bracket.visible") == "true"
    assert tup2.get("num.place") == "above"
    assert tup2.get("bracket.place") == "below"
    assert tup2.get("num.format") == "ratio"
    _assert_rng(patched)
    cleared, _ = apply_patch_ops(patched, [{
        "op": "set_tuplet_visibility", "tuplet_id": tid,
        "num_visible": None, "bracket_visible": None,
        "num_place": None, "bracket_place": None, "num_format": None,
    }])
    tup3 = next(el for el in cleared.iter(f"{MEI}tuplet") if el.get(XML_ID) == tid)
    assert tup3.get("num.visible") is None and tup3.get("num.format") is None
    with pytest.raises(PatchError):
        apply_patch_ops(mei, [{"op": "set_tuplet_visibility", "tuplet_id": tid}])
    with pytest.raises(PatchError):
        apply_patch_ops(mei, [{"op": "set_tuplet_visibility", "tuplet_id": tid, "num_visible": 1}])


def test_set_curvedir_and_add_tie_curvedir() -> None:
    m1 = compile_measure_dsl({"1": ["c4:2 d4:2"], "2": ["mRest"]}, measure_id="m_cd", measure_n="1").measure
    notes = [n.get(XML_ID) for n in m1.iter(f"{MEI}note")]
    mei = _wrap(m1)
    tied, log = apply_patch_ops(mei, [{"op": "add_tie", "startid": notes[0], "endid": notes[1], "curvedir": "above"}])
    tie = next(tied.iter(f"{MEI}tie"))
    assert tie.get("curvedir") == "above"
    dup, log2 = apply_patch_ops(tied, [{"op": "add_tie", "startid": notes[0], "endid": notes[1], "curvedir": "above"}])
    assert log2[0].get("duplicate") is True
    with pytest.raises(PatchError, match="set_curvedir"):
        apply_patch_ops(tied, [{"op": "add_tie", "startid": notes[0], "endid": notes[1], "curvedir": "below"}])
    updated, _ = apply_patch_ops(tied, [{"op": "set_curvedir", "tie_id": tie.get(XML_ID), "curvedir": "below"}])
    assert next(updated.iter(f"{MEI}tie")).get("curvedir") == "below"
    cleared, _ = apply_patch_ops(updated, [{"op": "set_curvedir", "startid": notes[0], "endid": notes[1], "curvedir": None}])
    assert next(cleared.iter(f"{MEI}tie")).get("curvedir") is None
    slurred, _ = apply_patch_ops(cleared, [{"op": "add_slur", "startid": notes[0], "endid": notes[1], "curvedir": "above"}])
    with pytest.raises(PatchError, match="ambiguous"):
        apply_patch_ops(slurred, [{"op": "set_curvedir", "startid": notes[0], "endid": notes[1], "curvedir": "below"}])
    disamb, _ = apply_patch_ops(slurred, [{
        "op": "set_curvedir", "startid": notes[0], "endid": notes[1], "target_tag": "slur", "curvedir": "below",
    }])
    assert next(disamb.iter(f"{MEI}slur")).get("curvedir") == "below"
    no_cd, _ = apply_patch_ops(mei, [{"op": "add_tie", "startid": notes[0], "endid": notes[1]}])
    filled, log3 = apply_patch_ops(no_cd, [{"op": "add_tie", "startid": notes[0], "endid": notes[1], "curvedir": "above"}])
    assert log3[0].get("curvedir_updated") is True
    assert next(filled.iter(f"{MEI}tie")).get("curvedir") == "above"


def test_cross_staff_beams_and_beam_span_ops() -> None:
    items = parse_layer_dsl("[a3:8 b3:8]@s2")
    assert all(n.cross_staff == "2" for n in items[0].items)
    items2 = parse_layer_dsl("[a3:8 b3:8]@s2~@fermata")
    assert items2[0].items[-1].tie_out and items2[0].items[-1].fermata
    mixed = parse_layer_dsl("[g3:16:up g4:32@s1:down | f#4:32@s1:down]")
    assert mixed[0].items[1].cross_staff == "1" and mixed[0].items[1].breaksec == 1
    res = compile_measure_dsl(
        {"1": ["c4:4 d4:4 e4:4 f4:4"], "2": ["g3:4 a3:4 b3:4 c4:4"]},
        measure_id="m_span", measure_n="1",
    )
    mei = _wrap(res.measure)
    notes = [n.get(XML_ID) for n in res.measure.find(f"{MEI}staff[@n='1']").iter(f"{MEI}note")]
    patched, log = apply_patch_ops(mei, [{"op": "add_beam_span", "startid": notes[0], "endid": notes[1]}])
    span = next(patched.iter(f"{MEI}beamSpan"))
    _assert_rng(patched)
    dup, log2 = apply_patch_ops(patched, [{"op": "add_beam_span", "startid": notes[0], "endid": notes[1]}])
    assert log2[0].get("duplicate") is True
    removed, _ = apply_patch_ops(patched, [{"op": "remove_beam_span", "beam_span_id": span.get(XML_ID)}])
    assert next(removed.iter(f"{MEI}beamSpan"), None) is None
    beamed = compile_measure_dsl({"1": ["[c4:8 d4:8] e4:4 f4:4 g4:4"], "2": ["mRest"]}, measure_id="m_b", measure_n="1")
    bmei = _wrap(beamed.measure)
    bn = next(bmei.iter(f"{MEI}note")).get(XML_ID)
    other = [n.get(XML_ID) for n in bmei.iter(f"{MEI}note")][-1]
    with pytest.raises(PatchError, match="beam"):
        apply_patch_ops(bmei, [{"op": "add_beam_span", "startid": bn, "endid": other}])
    spanned, _ = apply_patch_ops(mei, [{"op": "add_beam_span", "startid": notes[0], "endid": notes[1], "beam_span_id": "bs_keep"}])
    gone, _ = apply_patch_ops(spanned, [{"op": "delete_event", "event_id": notes[0]}])
    assert next(gone.iter(f"{MEI}beamSpan"), None) is None


def _two_page_mei(*, chord: bool = False) -> ET.Element:
    left = "[c4:8 d4:8 e4:8 f4:8]" if not chord else "(c4 e4):1"
    right = "f4:1" if not chord else "(c4 e4):1"
    m1 = compile_measure_dsl({"1": [left], "2": ["mRest"]}, measure_id="p1m", measure_n="1").measure
    m2 = compile_measure_dsl({"1": [right], "2": ["mRest"]}, measure_id="p2m", measure_n="1").measure
    m1.set("facs", "#z1")
    m2.set("facs", "#z2")
    mei = _wrap(m1, m2, surfaces=[("surf1", 41), ("surf2", 42)])
    facs = mei.find(f".//{MEI}facsimile")
    ET.SubElement(facs.find(f"{MEI}surface"), f"{MEI}zone", {
        XML_ID: "z1", "type": "measure", "ulx": "10", "uly": "10", "lrx": "400", "lry": "200",
    })
    ET.SubElement(list(facs)[1], f"{MEI}zone", {
        XML_ID: "z2", "type": "measure", "ulx": "10", "uly": "10", "lrx": "400", "lry": "200",
    })
    sec = mei.find(f".//{MEI}section")
    pb = ET.Element(f"{MEI}pb", {"facs": "#surf2", "n": "2"})
    sec.insert(1, pb)
    return mei


def _edge_ids(mei: ET.Element) -> tuple[str, str]:
    measures = list(mei.iter(f"{MEI}measure"))
    start = list(measures[0].find(f"{MEI}staff[@n='1']").iter(f"{MEI}note"))[-1]
    end_el = measures[1].find(f"{MEI}staff[@n='1']/{MEI}layer")
    end = next(end_el.iter(f"{MEI}note"))
    # For chords, use the chord id if present.
    start_chord = measures[0].find(f".//{MEI}chord")
    end_chord = measures[1].find(f".//{MEI}chord")
    if start_chord is not None and end_chord is not None:
        return start_chord.get(XML_ID), end_chord.get(XML_ID)
    return start.get(XML_ID), end.get(XML_ID)


def test_add_cross_page_tie_stage3_and_patch_ops(tmp_path: Path) -> None:
    mei = _two_page_mei()
    sid, eid = _edge_ids(mei)
    op = {"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": f"#{sid}", "endid": eid, "curvedir": "above"}
    patched, log = apply_patch_ops(mei, [op])
    tie = next(el for el in patched.iter(f"{MEI}tie") if (el.get(XML_ID) or "").startswith("tie_crosspage_"))
    assert tie.get("curvedir") == "above"
    _assert_rng(patched)
    with pytest.raises(PatchError):
        apply_patch_ops(patched, [op])
    single = _wrap(compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="only", measure_n="1").measure)
    nid = next(single.iter(f"{MEI}note")).get(XML_ID)
    with pytest.raises(PatchError):
        apply_patch_ops(single, [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": nid, "endid": nid}])
    same_page = _wrap(
        compile_measure_dsl({"1": ["c4:2 d4:2"], "2": ["mRest"]}, measure_id="a", measure_n="1").measure,
        compile_measure_dsl({"1": ["e4:1"], "2": ["mRest"]}, measure_id="b", measure_n="2").measure,
        surfaces=[("surf1", 41)],
    )
    notes = [n.get(XML_ID) for n in same_page.iter(f"{MEI}note")]
    with pytest.raises(PatchError):
        apply_patch_ops(same_page, [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": notes[0], "endid": notes[-1]}])
    inner = list(mei.iter(f"{MEI}measure"))[0]
    inner_notes = [n.get(XML_ID) for n in inner.iter(f"{MEI}note")]
    if len(inner_notes) >= 2:
        with pytest.raises(PatchError):
            apply_patch_ops(mei, [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": inner_notes[0], "endid": eid}])
    with pytest.raises(PatchError, match="from_page"):
        apply_patch_ops(mei, [{"op": "add_cross_page_tie", "from_page": 99, "to_page": 42, "startid": sid, "endid": eid}])

    chord_mei = _two_page_mei(chord=True)
    cs, ce = _edge_ids(chord_mei)
    chord_patched, _ = apply_patch_ops(chord_mei, [{
        "op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": cs, "endid": ce,
    }])
    assert len([t for t in chord_patched.iter(f"{MEI}tie") if (t.get(XML_ID) or "").startswith("tie_crosspage_")]) == 2
    _assert_rng(chord_patched)

    batches = [{
        "batch_id": "unit", "stem": "unit", "mode": "anchored",
        "measures": [{
            "measure_id": "p1m", "measure_n": "1", "system": 1,
            "findings": [{"category": "tie"}],
        }],
    }]
    stage3_dir = tmp_path / "stage3"
    stage3_dir.mkdir()
    (stage3_dir / "cross_page_ties.json").write_text("[]", encoding="utf-8")
    rollup = s3c.aggregate_adjudications(
        [{"stem": "unit", "decisions": [{
            "measure_id": "p1m", "measure_n": "1", "system": 1,
            "verdict": "confirmed", "confidence": "high",
            "evidence": "cross-page tie", "layer_duration_check": "ok",
            "ops": [op],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=stage3_dir, root=tmp_path,
    )
    assert rollup["ops_by_unit"] == {}
    assert rollup["cross_page_ties"] and "op" not in rollup["cross_page_ties"][0]
    written = json.loads((stage3_dir / "cross_page_ties.json").read_text(encoding="utf-8"))
    assert written[0]["startid"] == sid
    ops_file = stage3_dir / "stage3_ops_unit.json"
    assert not ops_file.exists() or "add_cross_page_tie" not in ops_file.read_text(encoding="utf-8")
    receipt = json.loads((stage3_dir / "stage3b_adjudication_receipt.json").read_text(encoding="utf-8"))
    assert "cross_page_ties" in receipt["artifacts"]
    assert receipt.get("cross_page_ties_sha256")

    low = s3c.aggregate_adjudications(
        [{"stem": "unit", "decisions": [{
            "measure_id": "p1m", "measure_n": "1", "system": 1,
            "verdict": "confirmed", "confidence": "low",
            "evidence": "maybe", "layer_duration_check": "ok",
            "ops": [op],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=tmp_path / "low", root=tmp_path,
    )
    assert low["proposed_cross_page_ties"]
    assert not (tmp_path / "low" / "cross_page_ties.json").exists()

    empty = s3c.aggregate_adjudications(
        [{"stem": "unit", "decisions": [{
            "measure_id": "p1m", "measure_n": "1", "system": 1,
            "verdict": "false_positive", "confidence": "high",
            "evidence": "none", "layer_duration_check": "ok", "ops": [],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=stage3_dir, root=tmp_path,
    )
    assert empty["cross_page_ties"] == []
    assert not (stage3_dir / "cross_page_ties.json").exists()

    conflict_dir = tmp_path / "conflict"
    s3c.aggregate_adjudications(
        [{"stem": "unit", "decisions": [{
            "measure_id": "p1m", "measure_n": "1", "system": 1,
            "verdict": "confirmed", "confidence": "high",
            "evidence": "a", "layer_duration_check": "ok",
            "ops": [
                {"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid, "curvedir": "above"},
                {"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid, "curvedir": "below"},
            ],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=conflict_dir, root=tmp_path,
    )
    conflict_plan = json.loads((conflict_dir / "stage3_patch_plan.json").read_text(encoding="utf-8"))
    assert conflict_plan["cross_page_ties"] == []
    assert any(e.get("escalation_reason") == "conflicting_cross_page_tie" for e in conflict_plan["escalations"])


def test_conservation_guard_categories_and_modes() -> None:
    m1 = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"], "3": ["mRest"]}, measure_id="m_cons", measure_n="1").measure
    note = next(m1.iter(f"{MEI}note"))
    ET.SubElement(m1, f"{MEI}annot", {XML_ID: "an1", "type": "editorial"}).text = "keep"
    ET.SubElement(m1, f"{MEI}dir", {XML_ID: "d1", "staff": "1", "tstamp": "1"}).text = "Solo"
    ET.SubElement(m1, f"{MEI}dynam", {XML_ID: "dy1", "staff": "1", "tstamp": "1"}).text = "p"
    ET.SubElement(m1, f"{MEI}repeatMark", {XML_ID: "rm1", "staff": "1", "tstamp": "1"})
    mei = _wrap(m1)
    kept, _ = apply_patch_ops(mei, [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]}}])
    assert kept.find(f".//{MEI}annot") is not None
    assert kept.find(f".//{MEI}dir") is not None
    assert kept.find(f".//{MEI}dynam") is not None
    assert kept.find(f".//{MEI}repeatMark") is not None

    slur_m = copy.deepcopy(m1)
    ET.SubElement(slur_m, f"{MEI}slur", {XML_ID: "sl_drop", "startid": f"#{note.get(XML_ID)}", "endid": f"#{note.get(XML_ID)}"})
    with pytest.raises(PatchError, match="slur"):
        apply_patch_ops(_wrap(slur_m), [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]}}])
    allowed, _ = apply_patch_ops(_wrap(copy.deepcopy(slur_m)), [{
        "op": "replace_measure_dsl", "measure_id": "m_cons",
        "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]},
        "allow_drop_controls": ["slur"],
    }])
    assert allowed.find(f".//{MEI}slur") is None
    with pytest.raises(PatchError, match="slur"):
        apply_patch_ops(_wrap(copy.deepcopy(slur_m)), [{
            "op": "replace_measure_dsl", "measure_id": "m_cons",
            "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]},
            "allow_drop_controls": ["fing"],
        }])
    dropped_ok, _ = apply_patch_ops(_wrap(copy.deepcopy(slur_m)), [{
        "op": "replace_measure_dsl", "measure_id": "m_cons",
        "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]},
        "allow_drop_controls": True,
    }])
    assert dropped_ok is not None

    with pytest.raises(PatchError, match="dropped_staves"):
        apply_patch_ops(mei, [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"]}}])
    stage2_ok, _ = apply_patch_ops(
        _wrap(copy.deepcopy(slur_m)),
        [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]}}],
        enforce_conservation="stage2",
    )
    assert stage2_ok.find(f".//{MEI}slur") is None
    with pytest.raises(PatchError, match="dropped_staves"):
        apply_patch_ops(
            mei,
            [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"]}}],
            enforce_conservation="stage2",
        )

    fing_m = copy.deepcopy(m1)
    ET.SubElement(fing_m, f"{MEI}fing", {XML_ID: "fg1", "startid": f"#{note.get(XML_ID)}"}).text = "3"
    with pytest.raises(PatchError, match="fing"):
        apply_patch_ops(_wrap(fing_m), [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]}}])

    span_m = compile_measure_dsl({"1": ["c4:4 d4:4 e4:4 f4:4"], "2": ["mRest"]}, measure_id="m_span2", measure_n="1").measure
    ns = [n.get(XML_ID) for n in span_m.iter(f"{MEI}note")]
    ET.SubElement(span_m, f"{MEI}beamSpan", {XML_ID: "bsp1", "startid": f"#{ns[0]}", "endid": f"#{ns[1]}"})
    with pytest.raises(PatchError, match="beamSpan"):
        apply_patch_ops(_wrap(span_m), [{"op": "replace_measure_dsl", "measure_id": "m_span2", "staff_dsl": {"1": ["c4:1"], "2": ["mRest"]}}])

    arp_m = copy.deepcopy(m1)
    ET.SubElement(arp_m, f"{MEI}arpeg", {XML_ID: "ap1", "plist": f"#{note.get(XML_ID)}"})
    with pytest.raises(PatchError, match="arpeg"):
        apply_patch_ops(_wrap(arp_m), [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]}}])

    a = compile_measure_dsl({"1": ["c4:2 c4:2~"], "2": ["mRest"]}, measure_id="ma", measure_n="1").measure
    b = compile_measure_dsl({"1": ["~c4:2 c4:2"], "2": ["mRest"]}, measure_id="mb", measure_n="2").measure
    tied, _ = apply_patch_ops(_wrap(a, b), [])
    # Force an explicit cross-bar tie if reconcile did not.
    if not any(True for _ in tied.iter(f"{MEI}tie")):
        n1 = [n.get(XML_ID) for n in list(tied.iter(f"{MEI}measure"))[0].iter(f"{MEI}note")][-1]
        n2 = next(list(tied.iter(f"{MEI}measure"))[1].iter(f"{MEI}note")).get(XML_ID)
        ET.SubElement(list(tied.iter(f"{MEI}measure"))[0], f"{MEI}tie", {XML_ID: "xt", "startid": f"#{n1}", "endid": f"#{n2}"})
    with pytest.raises(PatchError, match="cross_bar_tie"):
        apply_patch_ops(tied, [{"op": "replace_measure_dsl", "measure_id": "ma", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"]}}])
    relinked, _ = apply_patch_ops(tied, [
        {"op": "replace_measure_dsl", "measure_id": "ma", "staff_dsl": {"1": ["c4:2 c4:2~"], "2": ["mRest"]}},
        {"op": "replace_measure_dsl", "measure_id": "mb", "staff_dsl": {"1": ["~c4:2 c4:2"], "2": ["mRest"]}},
    ])
    assert any(True for _ in relinked.iter(f"{MEI}tie"))

    cd_m = compile_measure_dsl({"1": ["c4:2 d4:2"], "2": ["mRest"]}, measure_id="mcd", measure_n="1").measure
    cd_notes = [n.get(XML_ID) for n in cd_m.iter(f"{MEI}note")]
    ET.SubElement(cd_m, f"{MEI}tie", {XML_ID: "tcd", "startid": f"#{cd_notes[0]}", "endid": f"#{cd_notes[1]}", "curvedir": "above"})
    with pytest.raises(PatchError, match="tie_curvedir"):
        apply_patch_ops(_wrap(cd_m), [{"op": "replace_measure_dsl", "measure_id": "mcd", "staff_dsl": {"1": ["c4:2 d4:2"], "2": ["mRest"]}}])

    tup_m = compile_measure_dsl({"1": ["tuplet(3:2)[c4:4 d4:4 e4:4] c4:2"], "2": ["mRest"]}, measure_id="mtv", measure_n="1").measure
    next(tup_m.iter(f"{MEI}tuplet")).set("num.visible", "false")
    with pytest.raises(PatchError, match="tuplet_visibility"):
        apply_patch_ops(_wrap(tup_m), [{"op": "replace_measure_dsl", "measure_id": "mtv", "staff_dsl": {"1": ["tuplet(3:2)[c4:4 d4:4 e4:4] c4:2"], "2": ["mRest"]}}])

    bs_m = compile_measure_dsl({"1": ["[a4:32 b4:32 c4:16 d4:8] r:2."], "2": ["mRest"]}, measure_id="mbs", measure_n="1").measure
    first = next(n for n in bs_m.iter(f"{MEI}note") if n.get("dur") == "32")
    first.set("breaksec", "1")
    with pytest.raises(PatchError, match="breaksec"):
        apply_patch_ops(_wrap(bs_m), [{"op": "replace_measure_dsl", "measure_id": "mbs", "staff_dsl": {"1": ["[a4:32 b4:32 c4:16 d4:8] r:2."], "2": ["mRest"]}}])
    preserved, _ = apply_patch_ops(_wrap(copy.deepcopy(bs_m)), [{
        "op": "replace_measure_dsl", "measure_id": "mbs",
        "staff_dsl": {"1": ["[a4:32 | b4:32 c4:16 d4:8] r:2."], "2": ["mRest"]},
    }])
    assert any(n.get("breaksec") == "1" for n in preserved.iter(f"{MEI}note"))

    ph = compile_measure_dsl({"1": ["mRest"], "2": ["mRest"]}, measure_id="mph", measure_n="1").measure
    ph.set("type", "omr-placeholder")
    ET.SubElement(ph, f"{MEI}slur", {XML_ID: "phsl", "startid": "#x", "endid": "#y"})
    apply_patch_ops(_wrap(ph), [{"op": "replace_measure_dsl", "measure_id": "mph", "staff_dsl": {"1": ["c4:1"], "2": ["mRest"]}}])

    legacy, _ = apply_patch_ops(
        _wrap(copy.deepcopy(slur_m)),
        [{"op": "replace_measure_dsl", "measure_id": "m_cons", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"], "3": ["mRest"]}}],
        enforce_conservation=False,
    )
    assert legacy.find(f".//{MEI}slur") is None
    assert "dropped_staves" in CONSERVATION_CATEGORIES
    indexed = cr.index_page_non_dsl_controls(_wrap(copy.deepcopy(slur_m)))
    assert any(c["tag"] == "slur" for c in indexed.get("m_cons", []))


def test_legacy_stage3_replay_tolerates_conservation() -> None:
    stage2 = RUNS / "part3_18_jesus_christus_unser_heiland/stage2"
    stage3 = RUNS / "part3_18_jesus_christus_unser_heiland/stage3"
    if not (stage2 / "bsb00023110_00238_stage2.mei").is_file():
        pytest.skip("00238 artifacts missing")
    result = inspect_legacy_stage3_unit(stage2, stage3, "bsb00023110_00238")
    assert "stage3_legacy_replay_failed" not in {g.get("kind") for g in result.get("legacy_gaps") or []}


def _sync_copy(path: Path) -> ET.Element:
    root = ET.parse(path).getroot()
    for measure in root.iter(f"{MEI}measure"):
        sync_measure_clefs(measure)
    return root


def test_trailing_clef_sync_lint_and_verovio(tmp_path: Path) -> None:
    p127 = RUNS / "part2_04_herzlich_lieb/stage2/bsb00023110_00127_stage2.mei"
    p234 = RUNS / "part3_16_o_lux_beata_trinitas/stage2/bsb00023110_00234_stage2.mei"
    if not p127.is_file() or not p234.is_file():
        pytest.skip("Stage 2 trailing-clef pages missing")
    raw_rows = musical_lint.lint_mei_path(p127, page_mode=True)
    assert any(r["check"] == "exit_clef_conflict" for r in raw_rows)
    synced = _sync_copy(p127)
    m31 = next(m for m in synced.iter(f"{MEI}measure") if m.get("n") == "31")
    staff2 = m31.find(f"{MEI}staff[@n='2']")
    layers = staff2.findall(f"{MEI}layer")
    final_primary = [c for c in layers[0].findall(f"{MEI}clef") if c.get("shape")][-1]
    assert layers[1][-1].tag == f"{MEI}clef"
    assert (layers[1][-1].get("sameas") or "").endswith(final_primary.get(XML_ID))
    ET.register_namespace("", MEI_NS)
    out = tmp_path / "00127_synced.mei"
    out.write_bytes(ET.tostring(synced, encoding="utf-8", xml_declaration=True))
    _assert_rng(synced)
    svgs, _warnings, _ver = render_mei_to_svg_pages(out)
    blob = "\n".join(svgs)
    m32 = next(m for m in synced.iter(f"{MEI}measure") if m.get("n") == "32")
    raw_out = tmp_path / "00127_raw.mei"
    raw_out.write_bytes(ET.tostring(ET.parse(p127).getroot(), encoding="utf-8", xml_declaration=True))
    raw_svgs, _, _ = render_mei_to_svg_pages(raw_out)
    raw_blob = "\n".join(raw_svgs)
    note = next(m32.find(f"{MEI}staff[@n='2']").iter(f"{MEI}note"))
    def _note_y(svg: str, nid: str) -> str:
        match = re.search(rf'id="{re.escape(nid)}".{{0,400}}?<use[^>]*translate\(([^)]+)\)', svg, re.S)
        assert match, nid
        return match.group(1).split(",")[-1].strip()
    assert _note_y(blob, note.get(XML_ID)) != _note_y(raw_blob, note.get(XML_ID))
    svg_root = etree.fromstring(blob.encode("utf-8"))

    def _opening_staff_hrefs(svg: etree._Element, measure_id: str, staff_n: str) -> list[str]:
        measure_nodes = svg.xpath(f'//*[@id="{measure_id}"]')
        assert measure_nodes, measure_id
        system = measure_nodes[0]
        while system is not None and "system" not in (system.get("class") or ""):
            system = system.getparent()
        assert system is not None
        first_measure = system.xpath('./*[@class="measure"]')[0]
        staff_nodes = [
            node for node in first_measure.xpath('./*[@class="staff"]')
            if f"_s{staff_n}_" in (node.get("id") or "")
        ]
        assert staff_nodes, staff_n
        return staff_nodes[0].xpath('.//*[@class="clef"]//*[local-name()="use"]/@*[local-name()="href"]')

    staff2_hrefs = _opening_staff_hrefs(svg_root, m32.get(XML_ID), "2")
    assert any("E062" in str(href) for href in staff2_hrefs)
    staff1_same_system = _opening_staff_hrefs(svg_root, m32.get(XML_ID), "1")
    assert not any("E062" in str(href) for href in staff1_same_system)
    for clef in synced.iter(f"{MEI}clef"):
        if not clef.get("sameas"):
            continue
        nodes = svg_root.xpath(f'//*[@id="{clef.get(XML_ID)}"]')
        assert nodes
        assert not nodes[0].xpath('.//*[local-name()="use"]')

    synced234 = _sync_copy(p234)
    m17 = next(m for m in synced234.iter(f"{MEI}measure") if m.get("n") == "17")
    st1 = m17.find(f"{MEI}staff[@n='1']")
    l2 = st1.findall(f"{MEI}layer")[1]
    assert l2[-1].tag == f"{MEI}clef" and l2[-1].get("sameas")
    out234 = tmp_path / "00234_synced.mei"
    out234.write_bytes(ET.tostring(synced234, encoding="utf-8", xml_declaration=True))
    svgs234, _, _ = render_mei_to_svg_pages(out234)
    blob234 = "\n".join(svgs234)
    m18 = next(m for m in synced234.iter(f"{MEI}measure") if m.get("n") == "18")
    raw234 = tmp_path / "00234_raw.mei"
    raw234.write_bytes(ET.tostring(ET.parse(p234).getroot(), encoding="utf-8", xml_declaration=True))
    raw_blob234 = "\n".join(render_mei_to_svg_pages(raw234)[0])
    note234 = next(m18.find(f"{MEI}staff[@n='1']").iter(f"{MEI}note"))
    assert _note_y(blob234, note234.get(XML_ID)) != _note_y(raw_blob234, note234.get(XML_ID))
    svg234 = etree.fromstring(blob234.encode("utf-8"))
    staff1_hrefs = _opening_staff_hrefs(svg234, m18.get(XML_ID), "1")
    assert any("E050" in str(href) for href in staff1_hrefs)
    staff2_same_system = _opening_staff_hrefs(svg234, m18.get(XML_ID), "2")
    assert not any("E050" in str(href) for href in staff2_same_system)
    for clef in synced234.iter(f"{MEI}clef"):
        if not clef.get("sameas"):
            continue
        nodes = svg234.xpath(f'//*[@id="{clef.get(XML_ID)}"]')
        assert nodes
        assert not nodes[0].xpath('.//*[local-name()="use"]')

    # mRest sibling layer still serializes as mRest after trailing sameas insertion.
    res = compile_measure_dsl(
        {"1": ["mRest"], "2": ["c4:4 d4:4 e4:4 f4:4 clef(F4)", "mRest"]},
        measure_id="m_rest_clef", measure_n="1",
    )
    staff2 = res.measure.find(f"{MEI}staff[@n='2']")
    l2 = staff2.findall(f"{MEI}layer")[1]
    assert any(ch.get("sameas") for ch in l2 if ch.tag == f"{MEI}clef")
    rev = mei_measure_to_dsl(res.measure)
    assert rev["2"][1] == "mRest"

    conflicts = 0
    finals = sorted(FINALS.glob("*.mei"))
    assert finals
    for mei_path in finals:
        rows = musical_lint.lint_mei_path(mei_path, page_mode=False)
        conflicts += sum(1 for r in rows if r["check"] == "exit_clef_conflict")
    assert conflicts == 0


def test_stage0_normalizes_internal_end_barlines(tmp_path: Path) -> None:
    corpus = ROOT / "01_scheidt_tabulatura_nova_bsb00023110"
    raw = corpus / "bsb00023110_00025.mei"
    ann = corpus / "bsb00023110_00025_measure_annotations.xml"
    if not raw.is_file():
        pytest.skip("raw 00025 missing")
    mutated = tmp_path / "raw.mei"
    root = ET.parse(raw).getroot()
    measures = list(root.iter(f"{MEI}measure"))
    assert len(measures) >= 3
    measures[0].set("right", "end")
    measures[1].set("right", "end")
    ET.SubElement(measures[1], f"{MEI}fermata", {XML_ID: "fm_keep", "startid": "#dummy"})
    measures[-1].set("right", "end")
    mutated.write_bytes(ET.tostring(root, encoding="utf-8", xml_declaration=True))
    out = tmp_path / "stage0.mei"
    stats = s0.preprocess_page_mei(
        mutated, ann, bsb_stem="bsb00023110_00025", page_num=25, out_mei_path=out, regen_accid_ges=False,
    )
    assert stats["normalized_internal_end_barlines"] >= 1
    cleaned = list(ET.parse(out).getroot().iter(f"{MEI}measure"))
    assert cleaned[0].get("right") == "dbl"
    assert cleaned[1].get("right") == "end"
    assert cleaned[-1].get("right") == "end"


def test_work_level_ops_use_registry() -> None:
    validate_work_level_ops([{"op": "set_pitch", "note_id": "n1", "pname": "c", "oct": 4}])
    with pytest.raises(ValueError):
        validate_work_level_ops([{"op": "set_pitch", "note_id": "n1", "pname": "c", "oct": True}])
    validate_work_level_ops([{
        "op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": "n1", "endid": "n2",
    }])


def test_round2_dsl_modifiers_tuplet_ids_and_clef_sync_idempotent() -> None:
    parse_layer_dsl("[tuplet(3:2)[c4:16 b3:16 c4:16] | tuplet(3:2)[a3:16 b3:16 c4:16]]")
    with pytest.raises(DSLSyntaxError, match="Duplicate"):
        parse_layer_dsl("[c4:8 d4:8]~ ~")
    with pytest.raises(DSLSyntaxError, match="Duplicate"):
        parse_layer_dsl("[c4:8 d4:8]@s2 @s1")
    res = compile_measure_dsl(
        {"1": ["tuplet(3:2)[c4:4 d4:4 e4:4] c4:2"], "2": ["mRest"]},
        measure_id="m_tid", measure_n="1",
    )
    with_ids = mei_measure_to_dsl(res.measure, include_ids=True)
    tid = next(res.measure.iter(f"{MEI}tuplet")).get(XML_ID)
    assert f"tuplet(3:2){{{tid}}}[" in with_ids["1"][0]
    assert "tuplet(3:2)[" in mei_measure_to_dsl(res.measure)["1"][0]

    compiled = compile_measure_dsl(
        {"1": [
            "c4:4 d4:4 e4:2 clef(F4)",
            "clef(C3) c4:4 clef(G2) d4:2.",
            "mRest",
        ]},
        measure_id="m_clef_sync", measure_n="1",
    )
    staff = compiled.measure.find(f"{MEI}staff")
    layers = staff.findall(f"{MEI}layer")
    f4 = [c for c in layers[0].findall(f"{MEI}clef") if c.get("shape") == "F"][-1]
    assert any((c.get("sameas") or "").endswith(f4.get(XML_ID)) for c in layers[2] if c.tag == f"{MEI}clef")
    ids_first = [c.get(XML_ID) for ly in layers for c in ly if c.tag == f"{MEI}clef" and c.get("sameas")]
    used = {el.get(XML_ID) for el in compiled.measure.iter() if el.get(XML_ID)}
    sync_measure_clefs(compiled.measure, used)
    ids_second = [
        c.get(XML_ID)
        for ly in compiled.measure.find(f"{MEI}staff").findall(f"{MEI}layer")
        for c in ly if c.tag == f"{MEI}clef" and c.get("sameas")
    ]
    assert ids_first == ids_second


def test_round2_registry_schema_null_xor_and_unhashable() -> None:
    for bad in (
        {"op": "set_barline", "measure_id": "m1", "right": []},
        {"op": "set_accid", "note_id": "n1", "accid": {}},
        {"op": "set_curvedir", "control_id": "t1", "curvedir": []},
        {"op": "insert_breve_rest", "measure_id": "m1", "staff_n": None},
        {"op": "set_dur", "event_id": "a", "note_id": "", "dur": "1"},
        {"op": "set_cross_staff", "event_id": "n1", "ploc": None, "oloc": True},
        {"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": "n1", "endid": "n2", "staff": None},
        {"op": "set_curvedir", "control_id": "t1", "curvedir": "above", "target_tag": "tie"},
        {"op": "set_curvedir", "startid": "n1", "endid": "n2", "curvedir": "above", "target_tag": None},
    ):
        with pytest.raises(OpValidationError):
            validate_op(bad)
    validate_op({"op": "set_accid", "note_id": "n1", "accid": None})
    schema = build_ops_json_schema(strict=True)
    by_op = {branch["properties"]["op"]["const"]: branch for branch in schema["items"]["oneOf"]}
    assert by_op["set_breaksec"]["properties"]["breaksec"]["anyOf"][0]["minimum"] == 1
    assert by_op["add_cross_page_tie"]["properties"]["from_page"]["minimum"] == 1
    assert by_op["set_pitch"]["properties"]["pname"]["enum"]
    assert by_op["set_cross_staff"]["properties"]["event_ids"]["type"] == "array"
    assert by_op["replace_measure_dsl"]["properties"]["allow_drop_controls"]["anyOf"][1]["items"]["enum"]
    assert OPS["remove_tie"]["example"] == {"op": "remove_tie", "tie_id": "t1"}
    assert set(OPS["remove_space"]["example"]) <= {"op", *OPS["remove_space"]["canonical_fields"]}
    from ai_editorial_loop.op_registry import CANONICAL_OPS, KNOWN_PATCH_OPS
    assert CANONICAL_OPS and KNOWN_PATCH_OPS


def test_round2_cross_page_ids_beam_span_and_conservation(tmp_path: Path) -> None:
    used = {"tie_crosspage_p41_p42_s1"}
    counts: dict[tuple[int, int, str], int] = {}
    tid = allocate_cross_page_tie_id(
        from_page=41, to_page=42, staff="1", used_ids=used, seam_counts=counts,
    )
    assert tid == "tie_crosspage_p41_p42_s1_2"
    mei = _wrap(compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m_tie", measure_n="1").measure)
    ET.SubElement(next(mei.iter(f"{MEI}measure")), f"{MEI}tie", {"startid": "nA", "endid": "nB"})
    assert ("#nA", "#nB") in existing_tie_pairs(mei)

    page = _two_page_mei()
    sid, eid = _edge_ids(page)
    surfaces = list(page.find(f".//{MEI}facsimile"))
    graphic = surfaces[0].find(f"{MEI}graphic")
    graphic.set("target", "https://api.digitale-sammlungen.de/iiif/image/v2/bsb00023110_00041/full/full/0/default.jpg")
    surfaces[0].set("corresp", "https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/99")
    with pytest.raises(PatchError, match="mismatch"):
        apply_patch_ops(page, [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid}])

    assembled = _two_page_mei()
    measures = list(assembled.iter(f"{MEI}measure"))
    measures[0].set("n", "35")
    measures[1].set("n", "36")
    sid, eid = _edge_ids(assembled)
    apply_patch_ops(assembled, [{
        "op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid,
        "from_measure_local": "1", "to_measure_local": "1",
    }])
    apply_patch_ops(_two_page_mei(), [{
        "op": "add_cross_page_tie", "from_page": 41, "to_page": 42,
        "startid": _edge_ids(_two_page_mei())[0], "endid": _edge_ids(_two_page_mei())[1],
        "from_measure_local": "1", "to_measure_local": "1",
    }])

    midbar = _two_page_mei()
    sec = midbar.find(f".//{MEI}section")
    pb = next(ch for ch in list(sec) if ch.tag == f"{MEI}pb")
    orphan = ET.Element(f"{MEI}measure", {"n": "x"})
    sid, eid = _edge_ids(midbar)
    sec.insert(list(sec).index(pb), orphan)
    with pytest.raises(PatchError, match="adjacent|last measure"):
        apply_patch_ops(midbar, [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid}])

    beamed = compile_measure_dsl({"1": ["c4:8 d4:8 e4:4 f4:4 g4:4"], "2": ["mRest"]}, measure_id="m_bsn", measure_n="1")
    mei_b = _wrap(beamed.measure)
    notes = [n.get(XML_ID) for n in mei_b.iter(f"{MEI}note")]
    with pytest.raises(PatchError, match="plist"):
        apply_patch_ops(mei_b, [{"op": "add_beam_span", "startid": notes[-2], "endid": notes[-1], "plist": ["missing"]}])
    spanned, _ = apply_patch_ops(mei_b, [{
        "op": "add_beam_span", "startid": notes[-2], "endid": notes[-1], "plist": [notes[-2], notes[-1]], "beam_span_id": "bs_keep",
    }])
    with pytest.raises(PatchError, match="conflict"):
        apply_patch_ops(spanned, [{
            "op": "add_beam_span", "startid": notes[-2], "endid": notes[-1], "plist": [notes[-1]],
        }])

    slur_m = compile_measure_dsl({"1": ["c4:2 d4:2"], "2": ["mRest"]}, measure_id="m_rm", measure_n="1").measure
    notes = list(slur_m.iter(f"{MEI}note"))
    ET.SubElement(slur_m, f"{MEI}slur", {XML_ID: "s_keep", "startid": f"#{notes[0].get(XML_ID)}", "endid": f"#{notes[1].get(XML_ID)}"})
    apply_patch_ops(_wrap(slur_m), [
        {"op": "remove_slur", "slur_id": "s_keep"},
        {"op": "replace_measure_dsl", "measure_id": "m_rm", "staff_dsl": {"1": ["c4:2 d4:2"], "2": ["mRest"]}},
    ])

    two = compile_measure_dsl(
        {"1": ["c4:1", "d4:1"], "2": ["mRest"]}, measure_id="m_iso", measure_n="1",
    ).measure
    l1 = two.find(f"{MEI}staff/{MEI}layer")
    n1 = next(l1.iter(f"{MEI}note"))
    staff = two.find(f"{MEI}staff")
    l2 = staff.findall(f"{MEI}layer")[1]
    n2 = next(l2.iter(f"{MEI}note"))
    ET.SubElement(two, f"{MEI}slur", {XML_ID: "sl_l2", "startid": f"#{n2.get(XML_ID)}", "endid": f"#{n2.get(XML_ID)}"})
    with pytest.raises(PatchError, match="slur"):
        apply_patch_ops(_wrap(two), [
            {"op": "replace_layer_dsl", "measure_id": "m_iso", "staff_n": "1", "layer_n": "1", "dsl": "c4:1", "allow_drop_controls": ["slur"]},
            {"op": "replace_layer_dsl", "measure_id": "m_iso", "staff_n": "1", "layer_n": "2", "dsl": "e4:1"},
        ])

    preserved = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m_pid", measure_n="1").measure
    ET.SubElement(preserved, f"{MEI}dir", {
        XML_ID: "m_pid_s1_l1_n1", "staff": "1", "tstamp": "1",
    }).text = "Solo"
    rebuilt, _ = apply_patch_ops(_wrap(preserved), [{
        "op": "replace_measure_dsl", "measure_id": "m_pid", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"]},
    }])
    ids = [el.get(XML_ID) for el in rebuilt.iter() if el.get(XML_ID)]
    assert len(ids) == len(set(ids))
    assert rebuilt.find(f".//{MEI}dir").get(XML_ID) == "m_pid_s1_l1_n1"


def test_round2_stage3_cli_compare_replay_and_lint(tmp_path: Path) -> None:
    batches = [{
        "batch_id": "unit", "stem": "unit", "mode": "anchored",
        "measures": [{"measure_id": "p1m", "measure_n": "1", "system": 1, "findings": [{"category": "tie"}]}],
    }]
    stage3_dir = tmp_path / "stage3_bad"
    rollup = s3c.aggregate_adjudications(
        [{"stem": "unit", "decisions": [{
            "measure_id": "p1m", "measure_n": "1", "system": 1,
            "verdict": "confirmed", "confidence": "high",
            "evidence": "bad", "ops": [{}, {"op": "set_pitch", "note_id": "n1", "pname": "c", "oct": 4}],
        }]}],
        batches=batches, total_input_findings=1, stage3_dir=stage3_dir, root=tmp_path,
    )
    assert rollup["counts_by_verdict"]["needs_coordinator_review"] == 1
    assert rollup["ops_by_unit"] == {}

    mei = _two_page_mei()
    sid, eid = _edge_ids(mei)
    conflict = s3c.aggregate_adjudications(
        [
            {"stem": "unitA", "decisions": [{
                "measure_id": "p1m", "measure_n": "1", "system": 1,
                "verdict": "confirmed", "confidence": "high", "evidence": "a",
                "ops": [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid, "id": "shared_tie"}],
            }]},
            {"stem": "unitB", "decisions": [{
                "measure_id": "p2m", "measure_n": "1", "system": 1,
                "verdict": "confirmed", "confidence": "high", "evidence": "b",
                "ops": [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": "other", "endid": "pair", "id": "shared_tie"}],
            }]},
        ],
        batches=[
            {"batch_id": "a", "stem": "unitA", "mode": "anchored", "measures": [{"measure_id": "p1m", "measure_n": "1", "system": 1, "findings": []}]},
            {"batch_id": "b", "stem": "unitB", "mode": "anchored", "measures": [{"measure_id": "p2m", "measure_n": "1", "system": 1, "findings": []}]},
        ],
        total_input_findings=2, stage3_dir=tmp_path / "idcol", root=tmp_path,
    )
    assert conflict["cross_page_ties"] == []
    assert any(e.get("stem") in {"unitA", "unitB"} and e.get("measure_id") for e in conflict["escalations"])

    page_dir = tmp_path / "stage2"
    page_dir.mkdir()
    prev = _wrap(compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="prev_last", measure_n="9").measure)
    nxt = _wrap(compile_measure_dsl({"1": ["d4:1"], "2": ["mRest"]}, measure_id="next_first", measure_n="1").measure)
    (page_dir / "bsb00023110_00041_stage2.mei").write_bytes(ET.tostring(prev, encoding="utf-8", xml_declaration=True))
    (page_dir / "bsb00023110_00043_stage2.mei").write_bytes(ET.tostring(nxt, encoding="utf-8", xml_declaration=True))
    current_mei = page_dir / "bsb00023110_00042_stage2.mei"
    current_mei.write_bytes(ET.tostring(
        _wrap(compile_measure_dsl({"1": ["e4:1"], "2": ["mRest"]}, measure_id="cur_first", measure_n="1").measure),
        encoding="utf-8", xml_declaration=True,
    ))
    index = {
        "bsb00023110_00042": {
            "ordered": [{"measure_id": "cur_first", "measure_n": "1", "facs_measure_png": "cur.png"}],
            "by_mid": {"cur_first": {"measure_id": "cur_first", "measure_n": "1", "system": 1}},
            "by_mn": {"1": {"measure_id": "cur_first", "measure_n": "1", "system": 1}},
            "stage2_mei": str(current_mei),
        }
    }
    anchored, _ = s3c.build_adjudication_batches(
        [{"bsb_stem": "bsb00023110_00042", "findings": [{"measure_id": "cur_first", "measure_n": "1", "system": 1, "category": "tie"}]}],
        index, mode="anchored", strict_bundles=False,
    )
    edge = anchored[0]["measures"][0].get("adjacent_page_edge")
    edges = edge if isinstance(edge, list) else [edge]
    assert any(item and item.get("edge_measure_id") == "prev_last" for item in edges)
    assert any(n.get("xml_id") for item in edges if item for n in item.get("edge_notes") or [])
    blind, _ = s3c.build_adjudication_batches(
        [{"bsb_stem": "bsb00023110_00042", "findings": [{"measure_id": "cur_first", "measure_n": "1", "system": 1, "category": "tie"}]}],
        index, mode="blind_comparison", strict_bundles=False,
    )
    assert "adjacent_page_edge" not in blind[0]["measures"][0]
    prompt = s3c.build_adjudication_prompt(blind[0], "work")
    assert "prev_last" not in prompt

    host = compile_measure_dsl({"1": ["c4:2 d4:2"], "2": ["e4:1"]}, measure_id="m_cmp", measure_n="1").measure
    notes = [n.get(XML_ID) for n in host.iter(f"{MEI}note")]
    ET.SubElement(host, f"{MEI}slur", {"plist": f"#{notes[0]} #{notes[2]}", "startid": f"#{notes[0]}", "endid": f"#{notes[2]}"})
    indexed = cr.index_page_non_dsl_controls(_wrap(host))
    assert any(c["tag"] == "slur" for c in indexed.get("m_cmp", []))

    mei_path = tmp_path / "ledger.mei"
    mei_path.write_bytes(ET.tostring(_wrap(compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m_led", measure_n="1").measure), encoding="utf-8"))
    with pytest.raises(LedgerError, match="strict conservation"):
        apply_and_record_ledger_ops(
            mei_path, [{"op": "set_pitch", "note_id": next(ET.parse(mei_path).getroot().iter(f"{MEI}note")).get(XML_ID), "pname": "d", "oct": 4}],
            ledger_path=tmp_path / "ledger.jsonl", work_key="w", unit_id="u", target_scope="page",
            stage="cli", classification="test", author="test", enforce_conservation=False,
        )

    lint_root = _wrap(compile_measure_dsl(
        {"1": ["c4:1", "d4:1"], "2": ["mRest"]}, measure_id="m_lint", measure_n="1",
    ).measure)
    staff = lint_root.find(f".//{MEI}staff[@n='1']")
    layers = staff.findall(f"{MEI}layer")
    for ly in layers:
        for ch in list(ly):
            if ch.tag == f"{MEI}clef" and ch.get("sameas"):
                ly.remove(ch)
    ET.SubElement(layers[0], f"{MEI}clef", {"shape": "F", "line": "4"})
    layers[1].insert(0, ET.Element(f"{MEI}clef", {"shape": "C", "line": "3"}))
    lint_path = tmp_path / "lint.mei"
    ET.register_namespace("", MEI_NS)
    lint_path.write_bytes(ET.tostring(lint_root, encoding="utf-8", xml_declaration=True))
    lint_rows = musical_lint.lint_mei_path(lint_path, page_mode=True)
    assert any(r["check"] == "exit_clef_conflict" for r in lint_rows)

    from stage0_prepass import normalize_internal_end_barlines
    bar_root = _wrap(
        compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="b1", measure_n="1").measure,
        compile_measure_dsl({"1": ["d4:1"], "2": ["mRest"]}, measure_id="b2", measure_n="2").measure,
    )
    measures = list(bar_root.iter(f"{MEI}measure"))
    measures[0].set("right", "end")
    nxt = measures[1]
    beat2 = next(nxt.iter(f"{MEI}note"))
    ET.SubElement(nxt, f"{MEI}tempo", {"startid": f"#{beat2.get(XML_ID)}"})
    # startid of the only/first note is onset 0, so this SHOULD keep end.
    # Add a rest first so the referenced note is not onset 0.
    layer = nxt.find(f"{MEI}staff/{MEI}layer")
    rest = ET.Element(f"{MEI}rest", {"dur": "2", XML_ID: "r_open"})
    layer.insert(0, rest)
    beat2.set(XML_ID, beat2.get(XML_ID) or "n_beat2")
    tempo = nxt.find(f"{MEI}tempo")
    tempo.set("startid", f"#{beat2.get(XML_ID)}")
    assert normalize_internal_end_barlines(bar_root) == 1
    assert measures[0].get("right") == "dbl"


def _schema_accepts(schema: dict, instance) -> bool:
    def _type_ok(value, expected) -> bool:
        names = expected if isinstance(expected, list) else [expected]
        mapping = {
            "object": dict, "array": list, "string": str, "boolean": bool,
            "null": type(None), "integer": int, "number": (int, float),
        }
        for name in names:
            py = mapping.get(name)
            if py is None:
                continue
            if name == "integer" and type(value) is bool:
                continue
            if name == "number" and type(value) is bool:
                continue
            if isinstance(value, py):
                return True
        return False

    def _match(sch, value) -> bool:
        if not isinstance(sch, dict):
            return True
        if "const" in sch and value != sch["const"]:
            return False
        if "enum" in sch and value not in sch["enum"]:
            return False
        if "type" in sch and not _type_ok(value, sch["type"]):
            return False
        if "minimum" in sch and isinstance(value, (int, float)) and not isinstance(value, bool) and value < sch["minimum"]:
            return False
        if "minLength" in sch and isinstance(value, str) and len(value) < sch["minLength"]:
            return False
        if "minItems" in sch and isinstance(value, list) and len(value) < sch["minItems"]:
            return False
        if "minProperties" in sch and isinstance(value, dict) and len(value) < sch["minProperties"]:
            return False
        if "pattern" in sch and isinstance(value, str) and re.fullmatch(sch["pattern"], value) is None:
            return False
        if "required" in sch and isinstance(value, dict) and any(key not in value for key in sch["required"]):
            return False
        if isinstance(value, dict) and "properties" in sch:
            for key, sub in sch["properties"].items():
                if key in value and not _match(sub, value[key]):
                    return False
            if sch.get("additionalProperties") is False and any(key not in sch["properties"] for key in value):
                return False
        if isinstance(value, list) and "items" in sch:
            if not all(_match(sch["items"], item) for item in value):
                return False
        if "anyOf" in sch and not any(_match(sub, value) for sub in sch["anyOf"]):
            return False
        if "oneOf" in sch and sum(1 for sub in sch["oneOf"] if _match(sub, value)) != 1:
            return False
        if "allOf" in sch and not all(_match(sub, value) for sub in sch["allOf"]):
            return False
        if "not" in sch and _match(sch["not"], value):
            return False
        return True

    return _match(schema, instance)


def test_round3_conservation_ties_breaksec_and_cross_page_guards() -> None:
    a = compile_measure_dsl({"1": ["c4:1", "c4:1"], "2": ["mRest"]}, measure_id="r3a", measure_n="1").measure
    b = compile_measure_dsl({"1": ["c4:1", "c4:1"], "2": ["mRest"]}, measure_id="r3b", measure_n="2").measure
    mei = _wrap(a, b)
    measures = list(mei.iter(f"{MEI}measure"))
    for layer_idx, tid in ((0, "t_l1"), (1, "t_l2")):
        start = measures[0].find(f"{MEI}staff").findall(f"{MEI}layer")[layer_idx].find(f"{MEI}note")
        end = measures[1].find(f"{MEI}staff").findall(f"{MEI}layer")[layer_idx].find(f"{MEI}note")
        ET.SubElement(measures[0], f"{MEI}tie", {
            XML_ID: tid, "startid": f"#{start.get(XML_ID)}", "endid": f"#{end.get(XML_ID)}", "curvedir": "above",
        })
    with pytest.raises(PatchError, match="cross_bar_tie"):
        apply_patch_ops(mei, [{
            "op": "replace_layer_dsl", "measure_id": "r3a", "staff_n": "1", "layer_n": "1", "dsl": "d4:1",
        }])
    with pytest.raises(PatchError, match="tie_curvedir"):
        apply_patch_ops(mei, [{
            "op": "replace_layer_dsl", "measure_id": "r3a", "staff_n": "1", "layer_n": "1",
            "dsl": "c4:1", "allow_drop_controls": ["cross_bar_tie"],
        }])

    beamed = compile_measure_dsl(
        {"1": ["[c4:8 d4:8 | e4:8 f4:8]"], "2": ["mRest"]}, measure_id="r3bs", measure_n="1",
    ).measure
    preview, _ = apply_patch_ops(_wrap(copy.deepcopy(beamed)), [{
        "op": "replace_layer_dsl", "measure_id": "r3bs", "staff_n": "1", "layer_n": "1",
        "dsl": "[c4:8 d4:8 | e4:8 f4:8]",
    }])
    broken = next(n for n in preview.iter(f"{MEI}note") if n.get("breaksec"))
    apply_patch_ops(_wrap(beamed), [
        {"op": "replace_layer_dsl", "measure_id": "r3bs", "staff_n": "1", "layer_n": "1", "dsl": "[c4:8 d4:8 | e4:8 f4:8]"},
        {"op": "set_breaksec", "event_id": broken.get(XML_ID), "breaksec": None},
    ])

    reversed_pages = _two_page_mei()
    sec = reversed_pages.find(f".//{MEI}section")
    measures = [ch for ch in list(sec) if ch.tag == f"{MEI}measure"]
    pb = next(ch for ch in list(sec) if ch.tag == f"{MEI}pb")
    sec.remove(measures[0])
    sec.remove(measures[1])
    sec.insert(list(sec).index(pb), measures[1])
    sec.append(measures[0])
    sid, eid = _edge_ids(reversed_pages)
    # After reversal, first measure is page 2 and second is page 1.
    notes = list(reversed_pages.iter(f"{MEI}measure"))
    start = list(notes[1].find(f"{MEI}staff[@n='1']").iter(f"{MEI}note"))[-1].get(XML_ID)
    end = next(notes[0].find(f"{MEI}staff[@n='1']").iter(f"{MEI}note")).get(XML_ID)
    with pytest.raises(PatchError):
        apply_patch_ops(reversed_pages, [{
            "op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": start, "endid": end,
        }])

    unowned = _two_page_mei()
    for measure in unowned.iter(f"{MEI}measure"):
        measure.attrib.pop("facs", None)
    pb = next(unowned.iter(f"{MEI}pb"))
    unowned.find(f".//{MEI}section").remove(pb)
    sid, eid = _edge_ids(unowned)
    with pytest.raises(PatchError):
        apply_patch_ops(unowned, [{
            "op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid,
        }])

    intervening = _two_page_mei()
    sec = intervening.find(f".//{MEI}section")
    pb = next(ch for ch in list(sec) if ch.tag == f"{MEI}pb")
    sid, eid = _edge_ids(intervening)
    sec.insert(list(sec).index(pb), ET.Element(f"{MEI}measure", {"n": "x"}))
    with pytest.raises(PatchError):
        apply_patch_ops(intervening, [{
            "op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": sid, "endid": eid,
        }])


def test_round3_schema_dsl_beamspan_and_measure_ids() -> None:
    strict = build_ops_json_schema(strict=True)
    workflow = build_ops_workflow_schema(stage="stage3b")
    assert not _schema_accepts(strict, [{"op": "set_dur", "event_id": "n1", "dur": 17}])
    assert _schema_accepts(strict, [{"op": "set_dur", "event_id": "n1", "dur": "4"}])
    validate_op({"op": "set_dur", "event_id": "n1", "dur": "4"})
    with pytest.raises(OpValidationError):
        validate_op({"op": "set_dur", "event_id": "n1", "dur": 17})
    assert not _schema_accepts(strict, [{"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {}}])
    assert not _schema_accepts(strict, [{"op": "remove_tie", "tie_id": "t1", "startid": "n1"}])
    with pytest.raises(OpValidationError):
        validate_op({"op": "remove_tie", "tie_id": "t1", "startid": "n1"})
    for field in (
        "breaksec", "curvedir", "num_visible", "bracket_visible", "num_place",
        "bracket_place", "num_format", "accid", "accid_ges", "right", "left",
        "metcon", "sym", "source", "stem_dir",
    ):
        field_schema = workflow["items"]["properties"][field]
        types = field_schema.get("type")
        assert types is not None and "null" in types, field
    dots_schema = workflow["items"]["properties"]["dots"]
    assert any(sub.get("type") == "null" for sub in dots_schema.get("anyOf", []))
    assert _schema_accepts(workflow, [{"op": "set_breaksec", "event_id": "n1", "breaksec": None}])
    assert _schema_accepts(workflow, [{"op": "set_curvedir", "tie_id": "t1", "curvedir": None}])

    def _has_empty_enum(node) -> bool:
        if isinstance(node, dict):
            if isinstance(node.get("enum"), list) and "" in node["enum"]:
                return True
            return any(_has_empty_enum(v) for v in node.values())
        if isinstance(node, list):
            return any(_has_empty_enum(v) for v in node)
        return False

    assert not _has_empty_enum(build_ops_workflow_schema(stage="stage2"))
    assert not _has_empty_enum(workflow)

    parse_layer_dsl("[c4:8~ c4:8 d4:8]~")
    with pytest.raises(DSLSyntaxError):
        parse_layer_dsl("[tuplet(3:2)[c4:16 d4:16 r:16] | e4:16]")

    beamed = compile_measure_dsl({"1": ["c4:8 d4:8 e4:4 f4:4 g4:4"], "2": ["mRest"]}, measure_id="r3span", measure_n="1")
    mei = _wrap(beamed.measure)
    notes = [n.get(XML_ID) for n in mei.iter(f"{MEI}note")]
    spanned, _ = apply_patch_ops(mei, [{
        "op": "add_beam_span", "startid": notes[-2], "endid": notes[-1],
        "plist": f"{notes[-2]} {notes[-1]}", "beam_span_id": "bs_r3",
    }])
    dup, log = apply_patch_ops(spanned, [{
        "op": "add_beam_span", "startid": notes[-2], "endid": notes[-1],
        "plist": [f"#{notes[-2]}", f"#{notes[-1]}"],
    }])
    assert log[0].get("duplicate") is True
    with pytest.raises(PatchError, match="conflict"):
        apply_patch_ops(spanned, [{
            "op": "add_beam_span", "startid": notes[-2], "endid": notes[-1], "staff_n": "2",
        }])

    m1 = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="id_a", measure_n="1").measure
    m2 = compile_measure_dsl({"1": ["d4:1"], "2": ["mRest"]}, measure_id="id_b", measure_n="2").measure
    root = _wrap(m1, m2)
    ids = [n.get(XML_ID) for n in root.iter(f"{MEI}note")]
    from ai_editorial_loop.patch_ops import _build_indexes
    by_id, parents, _ = _build_indexes(root)
    assert _op_target_measure_ids(
        {"op": "set_cross_staff", "event_ids": ids[:2], "staff_n": "2"}, by_id, parents,
    ) == {"id_a", "id_b"}


def test_round3_stage3_scope_edges_stage0_and_lint(tmp_path: Path) -> None:
    stage3_dir = tmp_path / "stage3_scope"
    stage3_dir.mkdir()
    seeded = [{"from_page": 101, "to_page": 102, "startid": "a", "endid": "b", "staff": "1"}]
    (stage3_dir / "cross_page_ties.json").write_text(json.dumps(seeded), encoding="utf-8")
    batches = [{
        "batch_id": "p105", "stem": "bsb00023110_00105", "mode": "anchored",
        "measures": [{"measure_id": "m105", "measure_n": "1", "system": 1, "findings": []}],
    }]
    s3c.aggregate_adjudications(
        [{"stem": "bsb00023110_00105", "decisions": [{
            "measure_id": "m105", "measure_n": "1", "system": 1,
            "verdict": "false_positive", "confidence": "high", "evidence": "ok", "ops": [],
        }]}],
        batches=batches, total_input_findings=0, stage3_dir=stage3_dir, root=tmp_path,
        audited_stems=["bsb00023110_00105"],
    )
    kept = json.loads((stage3_dir / "cross_page_ties.json").read_text(encoding="utf-8"))
    assert any(rec.get("from_page") == 101 and rec.get("to_page") == 102 for rec in kept)

    batches101 = [{
        "batch_id": "p101", "stem": "bsb00023110_00101", "mode": "anchored",
        "measures": [{"measure_id": "m101", "measure_n": "1", "system": 1, "findings": []}],
    }]
    s3c.aggregate_adjudications(
        [{"stem": "bsb00023110_00101", "decisions": [{
            "measure_id": "m101", "measure_n": "1", "system": 1,
            "verdict": "false_positive", "confidence": "high", "evidence": "ok", "ops": [],
        }]}],
        batches=batches101, total_input_findings=0, stage3_dir=stage3_dir, root=tmp_path,
        audited_stems=["bsb00023110_00101"],
    )
    assert not (stage3_dir / "cross_page_ties.json").exists()

    page_dir = tmp_path / "stage2"
    page_dir.mkdir()
    for stem, mid in (("bsb00023110_00041", "p41"), ("bsb00023110_00043", "p43"), ("bsb00023110_00045", "p45")):
        mei = _wrap(compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id=mid, measure_n="1").measure)
        (page_dir / f"{stem}_stage2.mei").write_bytes(ET.tostring(mei, encoding="utf-8", xml_declaration=True))
    current = page_dir / "bsb00023110_00043_stage2.mei"
    index = {
        "bsb00023110_00043": {
            "ordered": [{"measure_id": "p43", "measure_n": "1", "facs_measure_png": "cur.png"}],
            "by_mid": {"p43": {"measure_id": "p43", "measure_n": "1", "system": 1}},
            "by_mn": {"1": {"measure_id": "p43", "measure_n": "1", "system": 1}},
            "stage2_mei": str(current),
        }
    }
    anchored, _ = s3c.build_adjudication_batches(
        [{"bsb_stem": "bsb00023110_00043", "findings": [{"measure_id": "p43", "measure_n": "1", "system": 1, "category": "tie"}]}],
        index, mode="anchored", strict_bundles=False,
    )
    edges = anchored[0]["measures"][0]["adjacent_page_edge"]
    assert isinstance(edges, list) and {e["relation"] for e in edges} == {"prev", "next"}
    assert {e["edge_measure_id"] for e in edges} == {"p41", "p45"}
    blind, _ = s3c.build_adjudication_batches(
        [{"bsb_stem": "bsb00023110_00043", "findings": [{"measure_id": "p43", "measure_n": "1", "system": 1, "category": "tie"}]}],
        index, mode="blind_comparison", strict_bundles=False,
    )
    assert "adjacent_page_edge" not in blind[0]["measures"][0]

    rest_mei = _wrap(compile_measure_dsl({"1": ["c4:2 r:2"], "2": ["mRest"]}, measure_id="edge_rest", measure_n="1").measure)
    rest_path = tmp_path / "rest_edge.mei"
    rest_path.write_bytes(ET.tostring(rest_mei, encoding="utf-8", xml_declaration=True))
    payload = s3c._edge_measure_notes(rest_path, edge="last")
    assert payload["notes"] == []

    from stage0_prepass import normalize_internal_end_barlines
    ending_root = _wrap(
        compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="e1", measure_n="1").measure,
        compile_measure_dsl({"1": ["d4:1"], "2": ["mRest"]}, measure_id="e2", measure_n="2").measure,
    )
    measures = list(ending_root.iter(f"{MEI}measure"))
    measures[0].set("right", "end")
    sec = ending_root.find(f".//{MEI}section")
    ending = ET.Element(f"{MEI}ending", {"n": "1"})
    sec.remove(measures[1])
    ending.append(measures[1])
    sec.append(ending)
    assert normalize_internal_end_barlines(ending_root) == 1
    assert measures[0].get("right") == "dbl"

    grace_root = _wrap(
        compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="g1", measure_n="1").measure,
        compile_measure_dsl({"1": ["d4:1"], "2": ["mRest"]}, measure_id="g2", measure_n="2").measure,
    )
    gmeas = list(grace_root.iter(f"{MEI}measure"))
    gmeas[0].set("right", "end")
    layer = gmeas[1].find(f"{MEI}staff/{MEI}layer")
    note = next(layer.iter(f"{MEI}note"))
    grp = ET.Element(f"{MEI}graceGrp")
    grp.append(ET.Element(f"{MEI}note", {"pname": "e", "oct": "4", "dur": "8", XML_ID: "grace1"}))
    layer.insert(0, grp)
    ET.SubElement(gmeas[1], f"{MEI}tempo", {"startid": f"#{note.get(XML_ID)}"})
    assert normalize_internal_end_barlines(grace_root) == 0
    assert gmeas[0].get("right") == "end"

    lint_root = _wrap(compile_measure_dsl({"1": ["c4:2 c4:2", "c4:1"], "2": ["mRest"]}, measure_id="lint_g", measure_n="1").measure)
    staff = lint_root.find(f".//{MEI}staff[@n='1']")
    layers = staff.findall(f"{MEI}layer")
    layer0 = layers[0]
    notes = list(layer0.iter(f"{MEI}note"))
    grp = ET.Element(f"{MEI}graceGrp")
    grp.append(ET.Element(f"{MEI}note", {"pname": "b", "oct": "3", "dur": "4", XML_ID: "lg"}))
    layer0.insert(list(layer0).index(notes[1]), grp)
    ET.SubElement(layer0, f"{MEI}clef", {"shape": "F", "line": "4", XML_ID: "clef_f"})
    layers[1].insert(0, ET.Element(f"{MEI}clef", {"shape": "C", "line": "3", XML_ID: "clef_c"}))
    # Move C3 later in time on layer 2 by inserting a half rest first.
    layers[1].insert(0, ET.Element(f"{MEI}rest", {"dur": "2", XML_ID: "lr"}))
    lint_path = tmp_path / "lint_grace.mei"
    lint_path.write_bytes(ET.tostring(lint_root, encoding="utf-8", xml_declaration=True))
    rows = musical_lint.lint_mei_path(lint_path, page_mode=True)
    assert any(r["check"] == "exit_clef_conflict" for r in rows)

    ft_root = _wrap(compile_measure_dsl({"1": ["c4:2 c4:2", "c4:1"], "2": ["mRest"]}, measure_id="lint_ft", measure_n="1").measure)
    staff = ft_root.find(f".//{MEI}staff[@n='1']")
    layers = staff.findall(f"{MEI}layer")
    layer0 = layers[0]
    first = next(layer0.iter(f"{MEI}note"))
    ft = ET.Element(f"{MEI}fTrem")
    ft.append(ET.Element(f"{MEI}note", {"pname": "c", "oct": "4", "dur": "4", XML_ID: "ft1"}))
    ft.append(ET.Element(f"{MEI}note", {"pname": "d", "oct": "4", "dur": "4", XML_ID: "ft2"}))
    layer0.insert(list(layer0).index(first), ft)
    layer0.remove(first)
    ET.SubElement(layer0, f"{MEI}clef", {"shape": "F", "line": "4", XML_ID: "ft_f"})
    layers[1].insert(0, ET.Element(f"{MEI}rest", {"dur": "2", XML_ID: "ft_r"}))
    layers[1].insert(1, ET.Element(f"{MEI}clef", {"shape": "G", "line": "2", XML_ID: "ft_g"}))
    ft_path = tmp_path / "lint_ft.mei"
    ft_path.write_bytes(ET.tostring(ft_root, encoding="utf-8", xml_declaration=True))
    ft_rows = musical_lint.lint_mei_path(ft_path, page_mode=True)
    assert any(r["check"] == "exit_clef_conflict" for r in ft_rows)


def test_review3_edge_cases(tmp_path: Path) -> None:
    strict = build_ops_json_schema(strict=True)
    # 1. set_meter rejects zero/leading-zero count/unit in validator, strict schema, and patch_ops
    for bad_meter in (
        {"op": "set_meter", "count": "4", "unit": "0"},
        {"op": "set_meter", "count": 0, "unit": 4},
        {"op": "set_meter", "count": "04", "unit": "4"},
    ):
        with pytest.raises(OpValidationError):
            validate_op(bad_meter)
        assert not _schema_accepts(strict, [bad_meter])
    assert _schema_accepts(strict, [{"op": "set_meter", "count": "4", "unit": "2"}])
    # Strict schema parity for set_barline, remove_space, set_curvedir, and float add_dir.tstamp
    assert not _schema_accepts(strict, [{"op": "set_barline", "measure_id": "m1"}])
    assert _schema_accepts(strict, [{"op": "set_barline", "measure_id": "m1", "right": "dbl"}])
    assert not _schema_accepts(strict, [{"op": "remove_space", "space_id": "sp1", "staff_n": "1"}])
    assert _schema_accepts(strict, [{"op": "remove_space", "space_id": "sp1"}])
    assert _schema_accepts(strict, [{"op": "add_dir", "measure_id": "m1", "text": "Ped.", "tstamp": 1.5}])
    curvedir_branch = next(
        b for b in strict["items"]["oneOf"] if b["properties"]["op"]["const"] == "set_curvedir"
    )
    assert len(curvedir_branch["allOf"]) == 2

    # 2. set_cross_staff stem_dir=None clears stem.dir; set_meter rejects unit="0"
    m_cs = compile_measure_dsl({"1": ["c4:1"], "2": ["mRest"]}, measure_id="m_cs", measure_n="1").measure
    note = next(m_cs.iter(f"{MEI}note"))
    note.set("stem.dir", "up")
    nid = note.get(XML_ID)
    patched_cs, _ = apply_patch_ops(_wrap(m_cs), [{"op": "set_cross_staff", "event_ids": [nid], "stem_dir": None}])
    assert next(patched_cs.iter(f"{MEI}note")).get("stem.dir") is None
    with pytest.raises(PatchError):
        apply_patch_ops(patched_cs, [{"op": "set_meter", "count": "4", "unit": "0"}])

    # 3. Trailing breaksec before non-timed clef in beam is rejected
    with pytest.raises(DSLSyntaxError):
        parse_layer_dsl("[c4:16 | clef(F4)]")
    parse_layer_dsl("[c4:16 | clef(F4) d4:16]")

    # 4. ID-less primary trailing clef gets deterministic xml:id and mirrors into sibling layer
    m_idless = compile_measure_dsl({"1": ["c4:1", "mRest"], "2": ["mRest"]}, measure_id="m_idless", measure_n="1").measure
    st1 = m_idless.find(f"{MEI}staff[@n='1']")
    lys = st1.findall(f"{MEI}layer")
    ET.SubElement(lys[0], f"{MEI}clef", {"shape": "F", "line": "4"})
    assert sync_measure_clefs(m_idless) == 1
    primary = next(ch for ch in lys[0] if ch.tag == f"{MEI}clef")
    mirror = next(ch for ch in lys[1] if ch.tag == f"{MEI}clef")
    assert primary.get(XML_ID) and mirror.get("sameas") == f"#{primary.get(XML_ID)}"

    # 5. Stage 3b: non-consecutive cross-page seam rejection, proposed_ops retains "op", scoped control escalation
    m_ctrl = compile_measure_dsl({"1": ["c4:1", "d4:1"], "2": ["e4:1"]}, measure_id="m_sc", measure_n="1").measure
    s1_n = next(m_ctrl.find(f"{MEI}staff[@n='1']/{MEI}layer[@n='1']").iter(f"{MEI}note")).get(XML_ID)
    ET.SubElement(m_ctrl, f"{MEI}slur", {XML_ID: "sl_s1", "startid": f"#{s1_n}", "endid": f"#{s1_n}"})
    ET.SubElement(m_ctrl, f"{MEI}dir", {XML_ID: "d_ts", "staff": "1", "tstamp": "1"}).text = "Ped."
    ctrls = cr.index_page_non_dsl_controls(_wrap(m_ctrl))["m_sc"]
    dir_rec = next(c for c in ctrls if c["tag"] == "dir")
    slur_rec = next(c for c in ctrls if c["tag"] == "slur")
    assert dir_rec["auto_preserved"] is True
    assert slur_rec["auto_preserved"] is False and slur_rec["layers"] == ["1.1"]

    s3_dir = tmp_path / "work" / "stage3"
    batches = [{
        "batch_id": "b1",
        "stem": "bsb00023110_00041",
        "measures": [
            {"measure_id": "m_seam", "measure_n": "1", "system": 1, "meter": {"count": "4", "unit": "4"}},
            {"measure_id": "m_prop", "measure_n": "2", "system": 1, "meter": {"count": "4", "unit": "4"}},
            {"measure_id": "m_dir", "measure_n": "3", "system": 1, "meter": {"count": "4", "unit": "4"},
             "stage2_has_non_dsl_controls": True, "stage2_non_dsl_controls": [dir_rec]},
            {"measure_id": "m_slur", "measure_n": "4", "system": 1, "meter": {"count": "4", "unit": "4"},
             "stage2_has_non_dsl_controls": True, "stage2_non_dsl_controls": [slur_rec]},
        ],
    }]
    res = [{
        "batch_id": "b1",
        "stem": "bsb00023110_00041",
        "batch_notes": "review3",
        "decisions": [
            {
                "measure_id": "m_seam", "measure_n": "1", "system": 1,
                "verdict": "confirmed", "confidence": "high", "evidence": "bad seam",
                "layer_duration_check": "ok",
                "ops": [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 43, "startid": "n1", "endid": "n2"}],
            },
            {
                "measure_id": "m_prop", "measure_n": "2", "system": 1,
                "verdict": "confirmed", "confidence": "low", "evidence": "low conf cross tie",
                "layer_duration_check": "ok",
                "ops": [{"op": "add_cross_page_tie", "from_page": 41, "to_page": 42, "startid": "n3", "endid": "n4"}],
            },
            {
                "measure_id": "m_dir", "measure_n": "3", "system": 1,
                "verdict": "confirmed", "confidence": "high", "evidence": "auto-preserved dir",
                "layer_duration_check": "ok",
                "ops": [{"op": "replace_measure_dsl", "measure_id": "m_dir", "staff_dsl": {"1": ["d4:1"], "2": ["mRest"]}}],
            },
            {
                "measure_id": "m_slur", "measure_n": "4", "system": 1,
                "verdict": "confirmed", "confidence": "high", "evidence": "untouched staff 2",
                "layer_duration_check": "ok",
                "ops": [{"op": "replace_layer_dsl", "measure_id": "m_slur", "staff_n": "2", "layer_n": "1", "dsl": "f4:1"}],
            },
        ],
    }]
    summary = s3c.aggregate_adjudications(
        res, batches=batches, total_input_findings=4, stage3_dir=s3_dir, work_pages=[41, 42, 43],
    )
    by_mid = {d["measure_id"]: d for d in summary["decisions"]}
    assert by_mid["m_seam"]["decision_tier"] == "rejected"
    assert by_mid["m_seam"]["escalation_reason"] == "invalid_cross_page_tie_seam"
    assert summary["cross_page_ties"] == []
    assert by_mid["m_dir"]["decision_tier"] == "accepted"
    assert by_mid["m_slur"]["decision_tier"] == "accepted"
    persisted = json.loads((s3_dir / "stage3_adjudications.json").read_text(encoding="utf-8"))
    prop_dec = next(d for d in persisted[0]["decisions"] if d["measure_id"] == "m_prop")
    assert prop_dec["proposed_ops"][0]["op"] == "add_cross_page_tie"
    validate_ops(prop_dec["proposed_ops"], stage="stage3b")
