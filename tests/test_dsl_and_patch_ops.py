"""Tests for compact per-voice notation DSL compiler and typed JSON patch ops."""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from fractions import Fraction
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
    layer_duration_quarters,
    mei_measure_to_dsl,
    parse_layer_dsl,
)
from ai_editorial_loop.patch_ops import PatchError, apply_patch_file, apply_patch_ops

RNG = etree.RelaxNG(etree.parse(str(ROOT / "schemas/mei-CMN-5.1.rng")))


def _wrap_measures_in_mei(*measures: ET.Element, count: str = "4", unit: str = "2", sym: str = "cut") -> ET.Element:
    ET.register_namespace("", MEI_NS)
    mei = ET.Element(f"{MEI}mei", {"meiversion": "5.1+CMN"})
    head = ET.SubElement(mei, f"{MEI}meiHead")
    fd = ET.SubElement(head, f"{MEI}fileDesc")
    ts = ET.SubElement(fd, f"{MEI}titleStmt")
    ET.SubElement(ts, f"{MEI}title").text = "Test"
    ET.SubElement(fd, f"{MEI}pubStmt")
    music = ET.SubElement(mei, f"{MEI}music")
    body = ET.SubElement(music, f"{MEI}body")
    mdiv = ET.SubElement(body, f"{MEI}mdiv")
    score = ET.SubElement(mdiv, f"{MEI}score")
    sd = ET.SubElement(score, f"{MEI}scoreDef")
    sg = ET.SubElement(sd, f"{MEI}staffGrp")
    for sn, sh, ln in (("1", "G", "2"), ("2", "F", "4")):
        sdef = ET.SubElement(sg, f"{MEI}staffDef", {"n": sn, "lines": "5", "clef.shape": sh, "clef.line": ln})
        ET.SubElement(sdef, f"{MEI}keySig", {"sig": "0"})
        ms = {"count": count, "unit": unit}
        if sym:
            ms["sym"] = sym
        ET.SubElement(sdef, f"{MEI}meterSig", ms)
    sec = ET.SubElement(score, f"{MEI}section")
    for m in measures:
        sec.append(m)
    return mei


def test_dsl_compiles_polyphony_breves_chords_beams_clefs_ties_fermatas_valid_rng():
    res = compile_measure_dsl(
        {
            "1": [
                "r:breve",
                "a3:1~ a3:2 [c#4:8 d4:8 e4:8 f#4:8]~",
            ],
            "2": [
                "mRest@fermata",
            ],
        },
        measure_id="m_test1",
        measure_n="1",
        facs="#zone_test1",
        meter_quarters=Fraction(8),
    )
    assert res.measure.get(XML_ID) == "m_test1"
    assert res.measure.get("facs") == "#zone_test1"
    assert res.layer_durations == {
        ("1", "1"): Fraction(8),
        ("1", "2"): Fraction(8),
        ("2", "1"): Fraction(8),
    }
    # Intra-bar tie a3:1~ a3:2 emitted; outgoing tie on f#4:8~ recorded!
    ties = res.measure.findall(f"{MEI}tie")
    assert len(ties) == 1
    assert len(res.open_ties_out) == 1
    assert res.open_ties_out[0]["pname"] == "f" and res.open_ties_out[0]["oct"] == 4
    assert len(res.measure.findall(f"{MEI}fermata")) == 1

    # Complex measure with chords, mid-bar clefs, 32nds, tuplets, incoming cross-bar tie
    res2 = compile_measure_dsl(
        {
            "1": "(~f#4 a4 d5):2. [g4:16 a4:16 b4:32 c5:32 d5:32 e5:32]",
            "2": "tuplet(3:2)[d3:8 e3:8 f3:8] clef(G2) [g4:8 a4:8] clef(F4) d3:2",
        },
        measure_id="m_test2",
        measure_n="2",
        facs="#zone_test2",
        right="end",
        existing_ids={el.get(XML_ID) for el in res.measure.iter() if el.get(XML_ID)},
        meter_quarters=Fraction(4),
    )
    assert res2.layer_durations[("1", "1")] == Fraction(4)
    assert res2.layer_durations[("2", "1")] == Fraction(4)
    assert len(res2.open_ties_in) == 1
    assert len(res2.measure.findall(f".//{MEI}clef")) == 2

    mei = _wrap_measures_in_mei(res.measure, res2.measure)
    doc = etree.fromstring(ET.tostring(mei, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)

    # Reverse MEI -> DSL round-trip check
    rev = mei_measure_to_dsl(res.measure)
    assert rev["1"][0] == "r:breve"
    assert "c#4:8" in rev["1"][1]
    assert rev["2"][0] == "mRest@fermata"


@pytest.mark.parametrize(
    "bad_dsl",
    [
        "h4:4",          # invalid pitch letter
        "c9:4",          # invalid octave
        "c4:3",          # invalid duration
        "[c4:8 d4:8",    # unclosed beam
        "c4:8]",         # stray ]
        "[]",            # empty beam
        "(c4 e4)",       # chord missing :dur
        "():4",          # empty chord
        "clef(X2)",      # invalid clef
        "tuplet(3:2)",   # tuplet missing [...]
    ],
)
def test_dsl_rejects_malformed_syntax(bad_dsl):
    with pytest.raises(DSLSyntaxError):
        parse_layer_dsl(bad_dsl)


def test_patch_ops_full_suite_and_transactional_rollback(tmp_path):
    res = compile_measure_dsl(
        {
            "1": ["a3:1 d4:2 c4:2"],
            "2": ["mSpace"],
        },
        measure_id="m1",
        measure_n="1",
        facs="#zone1",
        meter_quarters=Fraction(8),
    )
    mei = _wrap_measures_in_mei(res.measure)
    notes = list(mei.findall(f".//{MEI}note"))
    n_a3, n_d4, n_c4 = [n.get(XML_ID) for n in notes]

    ops = [
        {"op": "set_pitch", "note_id": n_c4, "pname": "c", "oct": 4, "accid": "s"},
        {"op": "set_dur", "event_id": n_a3, "dur": "1"},
        {"op": "set_accid", "note_id": n_d4, "accid": "n"},
        {"op": "set_accid", "note_id": n_d4, "accid": None},
        {"op": "insert_breve_rest", "measure_id": "m1", "staff_n": "1", "layer_n": "1", "position": "start"},
        {"op": "move_note_layer", "event_id": n_a3, "target_layer_n": "2"},
        {"op": "move_note_layer", "event_id": n_d4, "target_layer_n": "2"},
        {"op": "move_note_layer", "event_id": n_c4, "target_layer_n": "2"},
        {"op": "replace_with_mrest", "measure_id": "m1", "staff_n": "2"},
        {"op": "set_clef", "target": "measure", "measure_id": "m1", "staff_n": "1", "layer_n": "2", "shape": "C", "line": "3", "before_id": n_d4},
        {"op": "add_tie", "startid": n_d4, "endid": n_c4},
        {"op": "remove_tie", "startid": n_d4, "endid": n_c4},
        {"op": "add_fermata", "measure_id": "m1", "startid": n_c4, "staff_n": "1"},
        {"op": "set_barline", "measure_id": "m1", "right": "end"},
        {"op": "add_editorial_annot", "measure_id": "m1", "label": "omr-correction", "plist": [n_c4], "text": "Restored sharp."},
    ]
    new_root, log = apply_patch_ops(mei, ops)
    assert len(log) == len(ops)
    # Original note IDs and measure @facs preserved!
    ids_after = {el.get(XML_ID) for el in new_root.iter() if el.get(XML_ID)}
    assert {n_a3, n_d4, n_c4, "m1"} <= ids_after
    m1 = new_root.find(f".//{MEI}measure")
    assert m1.get("facs") == "#zone1" and m1.get("right") == "end"
    assert m1.find(f".//{MEI}staff[@n='1']/{MEI}layer[@n='1']/{MEI}rest[@dur='breve']") is not None
    assert m1.find(f".//{MEI}staff[@n='2']/{MEI}layer[@n='1']/{MEI}mRest") is not None

    # Validate patched MEI against official RELAX NG schema!
    doc = etree.fromstring(ET.tostring(new_root, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)

    # Transactional rollback: an invalid 2nd op must NOT mutate original `mei`
    before_xml = ET.tostring(mei, encoding="unicode")
    with pytest.raises(PatchError):
        apply_patch_ops(mei, [
            {"op": "set_pitch", "note_id": n_a3, "pname": "g", "oct": 4},
            {"op": "set_pitch", "note_id": "does_not_exist", "pname": "c", "oct": 4},
        ])
    assert ET.tostring(mei, encoding="unicode") == before_xml

    # Test replace_layer_dsl, replace_measure_dsl, remove_space, delete_event, and file apply
    mei_file = tmp_path / "m1.mei"
    mei_file.write_text(ET.tostring(new_root, encoding="unicode"), encoding="utf-8")
    report = apply_patch_file(
        mei_file,
        [
            {"op": "replace_layer_dsl", "measure_id": "m1", "staff_n": "1", "layer_n": "2", "dsl": "a3:1 d4:2 c#4:2"},
            {"op": "set_meter", "count": "4", "unit": "2", "sym": "cut"},
        ],
        regen_accid_ges=True,
    )
    assert report["ops_applied"] == 2
    assert report["accid_ges"]["unresolved"] == 0
    # Preserved editorial annotation through replace_measure_dsl
    report2 = apply_patch_file(
        mei_file,
        [{"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["r:breve", "a3:1 d4:2 c#4:2"], "2": ["mRest"]}}],
        regen_accid_ges=True,
    )
    assert report2["ops_applied"] == 1
    reloaded = ET.parse(mei_file).getroot()
    assert reloaded.find(f".//{MEI}measure").get("facs") == "#zone1"
    assert len(reloaded.findall(f".//{MEI}annot")) == 1


def test_dsl_extended_syntax_commas_chord_tie_in_flexible_modifiers():
    # Commas without space, leading chord tie, flexible modifier ordering, beam-end fermata
    items = parse_layer_dsl("c4:4,d4:4:up~ ~(c4 e4):2:down@fermata [f4:8 g4:8]@fermata")
    assert len(items) == 4
    assert items[1].stem_dir == "up" and items[1].tie_out is True
    assert all(n.tie_in for n in items[2].notes) and items[2].fermata is True and items[2].stem_dir == "down"
    assert items[3].items[-1].fermata is True

    res = compile_measure_dsl(
        {
            "1": ["c4:4,d4:4:up~ ~(d4 f4):2@fermata"],
            "2": ["[d3:8 e3:8 f3:8 g3:8]@fermata [a3:8 b3:8 c4:8 d4:8]~"],
        },
        measure_id="m_ext",
        measure_n="1",
        meter_quarters=Fraction(4),
    )
    mei = _wrap_measures_in_mei(res.measure, count="4", unit="4", sym="common")
    doc = etree.fromstring(ET.tostring(mei, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)
    # Intra-bar tie d4 -> d4 in chord, plus 2 fermatas, plus outgoing tie on d4:8
    assert len(res.measure.findall(f"{MEI}tie")) == 1
    assert len(res.measure.findall(f"{MEI}fermata")) == 2
    assert len(res.open_ties_out) == 1


def test_iterative_dsl_reedit_preserves_ties_and_fermatas():
    """Regression: applying replace_measure_dsl / replace_layer_dsl twice must NOT wipe new ties/fermatas."""
    res = compile_measure_dsl(
        {"1": ["r:breve", "a3:1 d4:1"], "2": ["mRest"]},
        measure_id="m1",
        measure_n="1",
        facs="#z1",
    )
    mei = _wrap_measures_in_mei(res.measure)

    op_m = {
        "op": "replace_measure_dsl",
        "measure_id": "m1",
        "staff_dsl": {"1": ["r:breve", "a3:2~ a3:2 b3:2 c#4:2@fermata"], "2": ["mRest"]},
    }
    r1, _ = apply_patch_ops(mei, [op_m])
    r2, _ = apply_patch_ops(r1, [op_m])
    for idx, tree in enumerate((r1, r2), start=1):
        m = tree.find(f".//{MEI}measure")
        assert len(m.findall(f"{MEI}tie")) == 1, f"replace_measure_dsl pass {idx} lost <tie>"
        assert len(m.findall(f"{MEI}fermata")) == 1, f"replace_measure_dsl pass {idx} lost <fermata>"

    op_l = {
        "op": "replace_layer_dsl",
        "measure_id": "m1",
        "staff_n": "1",
        "layer_n": "2",
        "dsl": "a3:2~ a3:2 b3:2 c#4:2@fermata",
    }
    l1, _ = apply_patch_ops(r2, [op_l])
    l2, _ = apply_patch_ops(l1, [op_l])
    for idx, tree in enumerate((l1, l2), start=1):
        m = tree.find(f".//{MEI}measure")
        assert len(m.findall(f"{MEI}tie")) == 1, f"replace_layer_dsl pass {idx} lost <tie>"
        assert len(m.findall(f"{MEI}fermata")) == 1, f"replace_layer_dsl pass {idx} lost <fermata>"


def test_cross_bar_tie_reconciliation_across_barlines_and_system_breaks():
    """Regression: cross-bar ties survive batch and single-bar DSL replacements, even across <sb/>."""
    m1 = compile_measure_dsl({"1": ["r:breve", "d4:1 a3:1"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    m2 = compile_measure_dsl({"1": ["r:breve", "a3:2 b3:2 c4:1"], "2": ["mRest"]}, measure_id="m2", measure_n="2").measure
    m3 = compile_measure_dsl({"1": ["r:breve", "c4:1 d4:1"], "2": ["mRest"]}, measure_id="m3", measure_n="3").measure
    mei = _wrap_measures_in_mei(m1, m2, m3)
    # Insert a <sb/> between m2 and m3 to verify cross-system tie linking.
    sec = mei.find(f".//{MEI}section")
    sec.insert(2, ET.Element(f"{MEI}sb", {XML_ID: "sb_mid"}))

    # 1. Replace BOTH m1 (a3:1~) and m2 (~a3:2 ... c4:1~) in one batch, plus m3 (~c4:1 ...) across <sb/>!
    patched, log = apply_patch_ops(
        mei,
        [
            {"op": "replace_measure_dsl", "measure_id": "m1", "staff_dsl": {"1": ["r:breve", "d4:1 a3:1~"], "2": ["mRest"]}},
            {"op": "replace_measure_dsl", "measure_id": "m2", "staff_dsl": {"1": ["r:breve", "~a3:2 b3:2 c4:1~"], "2": ["mRest"]}},
            {"op": "replace_measure_dsl", "measure_id": "m3", "staff_dsl": {"1": ["r:breve", "~c4:1 d4:1"], "2": ["mRest"]}},
        ],
    )
    measures = {m.get(XML_ID): m for m in patched.findall(f".//{MEI}measure")}
    t_m1 = measures["m1"].findall(f"{MEI}tie")
    t_m2 = measures["m2"].findall(f"{MEI}tie")
    assert len(t_m1) == 1
    assert len(t_m2) == 1
    assert t_m1[0].get("startid") == "#m1_s1_l2_n2"
    assert t_m1[0].get("endid") == "#m2_s1_l2_n1"
    assert t_m2[0].get("startid") == "#m2_s1_l2_n3"
    assert t_m2[0].get("endid") == "#m3_s1_l2_n1"
    assert len(log) == 3

    # 2. Replacing ONLY m2 later still preserves/relinks both incoming (from m1) and outgoing (to m3) ties!
    patched2, _ = apply_patch_ops(
        patched,
        [{"op": "replace_measure_dsl", "measure_id": "m2", "staff_dsl": {"1": ["r:breve", "~a3:4 b3:4 c4:2 c4:1~"], "2": ["mRest"]}}],
    )
    measures2 = {m.get(XML_ID): m for m in patched2.findall(f".//{MEI}measure")}
    assert len(measures2["m1"].findall(f"{MEI}tie")) == 1
    assert len(measures2["m2"].findall(f"{MEI}tie")) == 1
    doc = etree.fromstring(ET.tostring(patched2, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)


def test_patch_ops_safety_move_chord_beam_artic_and_layer_order():
    res = compile_measure_dsl(
        {"1": ["[c4:8] (d4 f4):2."], "2": ["mRest"]},
        measure_id="m1",
        measure_n="1",
        meter_quarters=Fraction(4),
    )
    mei = _wrap_measures_in_mei(res.measure, count="4", unit="4", sym="common")
    chord = mei.find(f".//{MEI}chord")
    ET.SubElement(chord, f"{MEI}artic", {XML_ID: "art_bogus", "artic": "acc"})
    beam_note_id = mei.find(f".//{MEI}beam/{MEI}note").get(XML_ID)
    chord_note_id = chord.find(f"{MEI}note").get(XML_ID)

    # 1. Moving <artic> into a layer must be rejected!
    with pytest.raises(PatchError, match="cannot be moved"):
        apply_patch_ops(mei, [{"op": "move_note_layer", "event_id": "art_bogus", "target_layer_n": "2"}])

    # 2. Moving last note out of <beam> cleans up empty <beam>; moving note out of <chord> inherits @dur/@dots!
    patched, _ = apply_patch_ops(
        mei,
        [
            {"op": "move_note_layer", "event_id": beam_note_id, "target_layer_n": "3"},
            {"op": "move_note_layer", "event_id": chord_note_id, "target_layer_n": "2"},
            {"op": "delete_event", "event_id": "art_bogus"},
        ],
    )
    assert all(len(b) > 0 for b in patched.iter(f"{MEI}beam"))
    moved_chord_note = next(n for n in patched.iter(f"{MEI}note") if n.get(XML_ID) == chord_note_id)
    assert moved_chord_note.get("dur") == "2" and moved_chord_note.get("dots") == "1"

    # 3. Layer numeric ordering on replace_layer_dsl and duplicate annot_id rejection
    patched2, _ = apply_patch_ops(
        patched,
        [
            {"op": "replace_layer_dsl", "measure_id": "m1", "staff_n": "1", "layer_n": "2", "dsl": "d4:1"},
            {"op": "add_editorial_annot", "measure_id": "m1", "annot_id": "an_unique", "plist": "m1", "text": "Normalized plist."},
        ],
    )
    s1_layer_ns = [ly.get("n") for ly in patched2.findall(f".//{MEI}staff[@n='1']/{MEI}layer")]
    assert s1_layer_ns == ["1", "2", "3"]
    assert patched2.find(f".//{MEI}annot").get("plist") == "#m1"

    with pytest.raises(PatchError, match="duplicate annot_id"):
        apply_patch_ops(
            patched2,
            [{"op": "add_editorial_annot", "measure_id": "m1", "annot_id": "an_unique", "plist": "#m1", "text": "Dup."}],
        )
    with pytest.raises(PatchError, match="invalid right"):
        apply_patch_ops(
            patched2,
            [{"op": "replace_measure_dsl", "measure_id": "m1", "right": "bogus", "staff_dsl": {"1": "mRest", "2": "mRest"}}],
        )


def test_set_cross_staff_schema_valid_and_safe():
    m1 = compile_measure_dsl(
        {"1": ["d4:1 r:1", "f3:4 [g3:8 a3:8] r:4 d4:1"], "2": ["d3:1 a3:1", "bb2:1 a2:1"]},
        measure_id="m_xst",
        measure_n="8",
    ).measure
    mei = _wrap_measures_in_mei(m1)
    s1_l2 = mei.find(f".//{MEI}staff[@n='1']/{MEI}layer[@n='2']")
    note_ids = [n.get(XML_ID) for n in s1_l2.iter(f"{MEI}note")][:3]
    rest_id = next(r.get(XML_ID) for r in s1_l2.iter(f"{MEI}rest"))

    patched, log = apply_patch_ops(
        mei,
        [
            {"op": "set_cross_staff", "event_ids": note_ids, "staff_n": "2", "stem_dir": "up"},
            {"op": "set_cross_staff", "event_id": rest_id, "staff_n": "2", "ploc": "c", "oloc": 4},
        ],
    )
    assert len(log) == 2
    doc = etree.fromstring(ET.tostring(patched, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)
    by_id = {el.get(XML_ID): el for el in patched.iter() if el.get(XML_ID)}
    for nid in note_ids:
        assert by_id[nid].get("staff") == "2" and by_id[nid].get("stem.dir") == "up"
    assert by_id[rest_id].get("staff") == "2" and by_id[rest_id].get("ploc") == "c" and by_id[rest_id].get("oloc") == "4"

    with pytest.raises(PatchError, match="ploc and oloc"):
        apply_patch_ops(patched, [{"op": "set_cross_staff", "event_id": rest_id, "ploc": "c"}])


def test_dsl_cross_staff_modifier_and_polyphonic_mrest_roundtrip():
    res = compile_measure_dsl(
        {
            "1": ["mRest", "r:4@s2 [g3:8@s2:up f3:8@s2:up] g3:4@s2:up (c4 e4):2@s1:down c4:2"],
            "2": ["mRest", "mRest"],
        },
        measure_id="m_cs_dsl",
        measure_n="1",
    )
    mei = _wrap_measures_in_mei(res.measure)
    doc = etree.fromstring(ET.tostring(mei, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)
    rev = mei_measure_to_dsl(res.measure)
    assert rev["1"][0] == "mRest"
    assert rev["1"][1] == "r:4@s2 [g3:8@s2:up f3:8@s2:up] g3:4@s2:up (c4 e4):2@s1:down c4:2"
    assert rev["2"] == ["mRest", "mRest"]


def test_add_and_remove_slur_ops_valid_rng():
    m1 = compile_measure_dsl(
        {"1": ["[c4:16 d4:16 e4:16 f4:16] g4:2."], "2": ["mRest"]},
        measure_id="m_slur",
        measure_n="1",
    ).measure
    mei = _wrap_measures_in_mei(m1)
    nids = [n.get(XML_ID) for n in mei.find(f".//{MEI}staff[@n='1']").iter(f"{MEI}note")]
    patched, log = apply_patch_ops(
        mei,
        [{"op": "add_slur", "measure_id": "m_slur", "staff_n": "1", "startid": nids[0], "endid": nids[3], "curvedir": "above"}],
    )
    assert len(log) == 1
    slur_id = log[0]["slur_id"]
    doc = etree.fromstring(ET.tostring(patched, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)
    patched2, log2 = apply_patch_ops(patched, [{"op": "remove_slur", "slur_id": slur_id}])
    assert log2[0]["removed"] == [slur_id]
    assert patched2.find(f".//{MEI}slur") is None


def test_midbar_clef_syncs_sameas_to_sibling_layer_and_roundtrips_cleanly():
    """Mid-bar clef in Layer 1 mirrors <clef sameas="#..."/> into Layer 2 at the same beat onset."""
    res = compile_measure_dsl(
        {
            "1": ["mRest"],
            "2": ["e4:4 d4:2 c#4:4 clef(F4) d4:2 a3:2", "a3:1 d3:2 d3:2"],
        },
        measure_id="m_clef_sync",
        measure_n="28",
    )
    mei = _wrap_measures_in_mei(res.measure)
    doc = etree.fromstring(ET.tostring(mei, encoding="unicode").encode("utf-8"))
    assert RNG.validate(doc), str(RNG.error_log)

    st2 = res.measure.find(f"{MEI}staff[@n='2']")
    l1, l2 = st2.findall(f"{MEI}layer")
    c1 = l1.find(f"{MEI}clef")
    c2 = l2.find(f"{MEI}clef")
    assert c1 is not None and c1.get("shape") == "F" and c1.get("line") == "4"
    assert c2 is not None and c2.get("sameas") == f"#{c1.get(XML_ID)}" and c2.get("shape") is None
    # Clef must sit directly between a3:1 and the first d3:2
    assert list(l2).index(c2) == 1

    # Reverse DSL serialization skips sameas-only clefs (no clef(??) artifacts).
    rev = mei_measure_to_dsl(res.measure)
    assert "clef(F4)" in rev["2"][0]
    assert "clef(" not in rev["2"][1]

    # replace_layer_dsl on Layer 2 preserves the mirrored sameas clef automatically.
    patched, _ = apply_patch_ops(
        mei,
        [{"op": "replace_layer_dsl", "measure_id": "m_clef_sync", "staff_n": "2", "layer_n": "2", "dsl": "a3:1 d3:2:down e3:2:down"}],
    )
    l2_after = patched.find(f".//{MEI}staff[@n='2']/{MEI}layer[@n='2']")
    c2_after = l2_after.find(f"{MEI}clef")
    assert c2_after is not None and c2_after.get("sameas") == f"#{c1.get(XML_ID)}"
    assert list(l2_after).index(c2_after) == 1


def test_replace_measure_dsl_metcon_set_preserve_and_clear() -> None:
    m1_init = compile_measure_dsl({"1": ["mRest"], "2": ["mRest"]}, measure_id="m1", measure_n="1").measure
    mei = _wrap_measures_in_mei(m1_init, count="3", unit="4", sym="")
    patched, _ = apply_patch_ops(
        mei,
        [
            {
                "op": "replace_measure_dsl",
                "measure_id": "m1",
                "left": "rptstart",
                "metcon": "false",
                "staff_dsl": {"1": ["r:4", "e4:4"], "2": ["c#4:4", "a3:4"]},
            }
        ],
    )
    m1 = patched.find(f".//{MEI}measure[@n='1']")
    assert m1 is not None
    assert m1.get("metcon") == "false"
    assert m1.get("left") == "rptstart"

    # Omitting metcon preserves existing @metcon="false"
    patched2, _ = apply_patch_ops(
        patched,
        [
            {
                "op": "replace_measure_dsl",
                "measure_id": "m1",
                "staff_dsl": {"1": ["r:4", "e4:4"], "2": ["c#4:4", "a3:4"]},
            }
        ],
    )
    assert patched2.find(f".//{MEI}measure[@n='1']").get("metcon") == "false"

    # Explicit metcon=None clears @metcon
    patched3, _ = apply_patch_ops(
        patched2,
        [
            {
                "op": "replace_measure_dsl",
                "measure_id": "m1",
                "metcon": None,
                "staff_dsl": {"1": ["r:4", "e4:4"], "2": ["c#4:4", "a3:4"]},
            }
        ],
    )
    assert patched3.find(f".//{MEI}measure[@n='1']").get("metcon") is None
