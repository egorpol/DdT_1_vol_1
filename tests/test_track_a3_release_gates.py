from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict
from pathlib import Path

import pytest

from scripts.build_review_index import format_layout_label
from scripts.fix_rest_placements import optimize_rest_placements
from validation.rules import ID, MEI, NS, duration_disposition_rows, partition_schematron_warnings

ROOT = Path(__file__).resolve().parents[1]
PROFILE = json.loads((ROOT / "validation/profile.json").read_text())
WORKS = json.loads((ROOT / "validation/works.json").read_text())["works"]
FIXTURE = ROOT / "tests/fixtures/publication_profile.mei"
CANVAS = WORKS[0]["primary_canvas_prefix"]
MEI_51_PIS = (
    b'<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" '
    b'type="application/xml" schematypens="http://relaxng.org/ns/structure/1.0"?>',
    b'<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" '
    b'type="application/xml" schematypens="http://purl.oclc.org/dsdl/schematron"?>',
)


@pytest.fixture
def canvas_warning(tmp_path):
    work = {"file": "fixture.mei", "primary_canvas_prefix": CANVAS}
    path = tmp_path / work["file"]
    path.write_bytes(FIXTURE.read_bytes())
    context = f"/Q{{{MEI}}}surface[1]/@Q{{}}corresp"
    row = {
        "category": "schematron", "severity": "warning",
        "check": "mei.sch.7ec8dc892f373e60", "element": "surface", "xml_id": "surface1",
        "file": str(path), "actual": context, "context": context,
        "expected": r"every $i in tokenize(., '\s+') satisfies substring($i,2)=//mei:*/@xml:id",
    }

    def partition(*rows, schema_sha256=PROFILE["schema_sha256"], profile=PROFILE, works=(work,)):
        return partition_schematron_warnings(
            rows, works=works, root_dir=tmp_path, profile=profile, schema_sha256=schema_sha256
        )

    return path, row, partition


def test_waiver_retains_raw_rows_and_matches_relative_or_absolute_paths(canvas_warning):
    path, first, partition = canvas_warning
    second = {**first, "file": path.name, "xml_id": "surface2"}
    original = first.copy()
    waived, unwaived, counts = partition(first, second)
    assert waived == [first, second]
    assert unwaived == []
    assert counts == {"mei_5_1_surface_corresp_iiif_canvas": 2}
    assert first == original


@pytest.mark.parametrize("corresp", [
    "#bogus", "", CANVAS + "25 " + CANVAS + "26", CANVAS + "25a", CANVAS + "99",
    CANVAS + "0", CANVAS + "٢٥",
])
def test_waiver_rejects_live_corresp_without_a_matching_canvas(canvas_warning, corresp):
    path, row, partition = canvas_warning
    tree = ET.parse(path)
    surface = tree.find("m:music/m:facsimile/m:surface", NS)
    surface.set("corresp", corresp)
    tree.write(path, encoding="utf-8")
    assert partition(row) == ([], [row], {})


def test_waiver_requires_a_unique_surface_and_matching_graphic_targets(canvas_warning):
    path, row, partition = canvas_warning
    tree = ET.parse(path)
    facsimile = tree.find("m:music/m:facsimile", NS)
    surface, other_surface = facsimile.findall("m:surface", NS)
    graphic = surface.find("m:graphic", NS)
    original_target = graphic.get("target")
    graphic.set("target", "https://")
    tree.write(path, encoding="utf-8")
    assert partition(row) == ([], [row], {})
    graphic.set("target", original_target)
    second_graphic = ET.SubElement(surface, f"{{{MEI}}}graphic", target="https://example.test/bsb00023110_00026/full")
    tree.write(path, encoding="utf-8")
    assert partition(row) == ([], [row], {})
    surface.remove(second_graphic)
    note = tree.find(".//m:note", NS)
    note.set("corresp", CANVAS + "25")
    tree.write(path, encoding="utf-8")
    for element in ("note", "surface"):
        note_row = {**row, "element": element, "xml_id": note.get(ID)}
        assert partition(note_row) == ([], [note_row], {})
    other_surface.set(ID, surface.get(ID))
    tree.write(path, encoding="utf-8")
    assert partition(row) == ([], [row], {})


def test_waiver_requires_the_pinned_assertion_and_selected_work(canvas_warning):
    _, row, partition = canvas_warning
    for change in ({"expected": row["expected"] + " "}, {"xml_id": ""}, {"context": "/@Q{}sameas"},
                   {"actual": "/@Q{}sameas"}):
        edited_row = {**row, **change}
        assert partition(edited_row) == ([], [edited_row], {})
    assert partition(row, schema_sha256="changed") == ([], [row], {})
    assert partition(row, works=[]) == ([], [row], {})
    unknown = {**PROFILE["schematron_warning_waivers"][0], "predicate": "unknown"}
    profile = {**PROFILE, "schematron_warning_waivers": [unknown]}
    assert partition(row, profile=profile) == ([], [row], {})


@pytest.fixture
def duration_gate(tmp_path):
    work = {"file": "duration.mei"}
    path = tmp_path / work["file"]

    def check(section, *rows, mode="release", ran=True):
        path.write_text(f'<mei xmlns="{MEI}"><music><body><mdiv><score><section>'
                        f'{section}</section></score></mdiv></body></music></mei>')
        findings = [{"file": str(path), "check": "layer_duration_underfull",
                     "expected": "16/16", **row} for row in rows]
        return duration_disposition_rows(work, root_dir=tmp_path, findings=findings, profile=PROFILE,
                                         mode=mode, musical_diagnostics_ran=ran)

    return check


def measure(number, attributes="", *, mrest=False):
    second_event = "<mRest/>" if mrest else '<rest dur="4"/>'
    return (
        f'<measure n="{number}" xml:id="m{number}" {attributes}>'
        f'<staff n="1"><layer n="1" xml:id="m{number}a"><rest dur="4"/></layer></staff>'
        f'<staff n="2"><layer n="1" xml:id="m{number}b">{second_event}</layer></staff>'
        '</measure>'
    )


def durations(number, first, second=None, **fields):
    return [{"xml_id": f"m{number}a", "actual": first, **fields},
            {"xml_id": f"m{number}b", "actual": second if second is not None else first, **fields}]


@pytest.mark.parametrize(("mode", "severity"), [("review", "warning"), ("release", "error")])
def test_normal_measure_mismatch_blocks_release(duration_gate, mode, severity):
    section = measure(1, 'metcon="false"') + measure(2)
    rows = duration_gate(section, {"xml_id": "m2a", "measure_n": "1", "actual": "3/4"}, mode=mode, ran=False)
    assert any((row["check"], row["severity"], row["xml_id"]) ==
               ("ddt.duration_mismatch", severity, "m2a") for row in rows)


def test_stale_metcon_requires_completed_musical_diagnostics(duration_gate):
    section = measure(1, 'metcon="false"')
    assert duration_gate(section, ran=False) == []
    rows = duration_gate(section)
    assert [(row["check"], row["xml_id"]) for row in rows] == [("ddt.metcon_stale", "m1")]


def test_unannotated_partial_measure_requires_a_structure_and_uniform_layers(duration_gate):
    middle = measure(1) + measure(2, 'metcon="false"') + measure(3)
    assert [row["check"] for row in duration_gate(middle, *durations(2, "3/4"))] == ["ddt.metcon_disposition"]
    repeat = measure(1) + measure(2, 'metcon="false" right="rptend"')
    assert [row["check"] for row in duration_gate(repeat, *durations(2, "3/4", "1/2"))] == ["ddt.metcon_disposition"]
    assert duration_gate(repeat, *durations(2, "3/4", "12/16")) == []
    # Unannotated terminal end/rptend bars must be underfull (overfull longas require an encoding-note).
    overfull_end = measure(1) + measure(2, 'metcon="false" right="end"')
    assert [row["check"] for row in duration_gate(
        overfull_end, *durations(2, "32/16", check="layer_duration_overfull")
    )] == ["ddt.metcon_disposition"]
    # Structural <ending> containers block measure-adjacency pairing across them.
    across_ending = (
        measure(0)
        + measure(1, 'metcon="false" right="rptend"')
        + f'<ending n="1">{measure(99)}</ending>'
        + measure(2, 'metcon="false"')
    )
    assert [row["check"] for row in duration_gate(
        across_ending, *durations(1, "1/2"), *durations(2, "1/2")
    )] == ["ddt.metcon_disposition", "ddt.metcon_disposition"]


def test_annotated_invisible_split_requires_an_exact_sum(duration_gate):
    note = '<annot type="editorial" label="encoding-note" plist="#m10 #m1 #m2"/>'
    first = measure(1, 'metcon="false" right="invis"')
    second = measure(2, 'metcon="false"')
    between = '<sb/><pb/>' + note + '<scoreDef><staffGrp><staffDef n="1"/></staffGrp></scoreDef>'
    rows = duration_gate(first + between + second, *durations(1, "8/16"), *durations(2, "4/16"))
    assert [row["check"] for row in rows] == ["ddt.metcon_disposition"]
    assert duration_gate(first + between + second, *durations(1, "1/2"), *durations(2, "8/16")) == []
    second_with_mrest = measure(2, 'metcon="false"', mrest=True)
    assert duration_gate(first + between + second_with_mrest,
                         *durations(1, "1/2"), *durations(2, "1/2", "1/4")) == []

    meter_change = '<scoreDef><meterSig count="3" unit="4"/></scoreDef>'
    assert duration_gate(first + between + meter_change + second,
                         *durations(1, "1/2"), *durations(2, "1/4", expected="3/4")) == []
    # A restated same-meter <scoreDef> must NOT bypass the exact-sum check.
    same_meter_restate = '<scoreDef><meterSig count="4" unit="4"/></scoreDef>'
    assert [row["check"] for row in duration_gate(
        first + between + same_meter_restate + second, *durations(1, "8/16"), *durations(2, "4/16")
    )] == ["ddt.metcon_disposition"]
    rows = duration_gate(first + between + meter_change + measure(2), *durations(1, "1/2"))
    assert [row["check"] for row in rows] == ["ddt.metcon_disposition"]


def test_duration_location_falls_back_to_unique_measure_and_layer(duration_gate):
    row = {"measure_n": "1", "xml_id": "unmatched", "staff_n": "1", "layer_n": "1", "actual": "1/2"}
    opening = measure(1, 'metcon="false"', mrest=True)
    assert duration_gate(opening, row) == []
    ordinary = measure(2).replace('n="2" xml:id="m2"', 'n="1" xml:id="m2"')
    assert [item["check"] for item in duration_gate(opening + ordinary, row, ran=False)] == [
        "ddt.duration_mismatch", "ddt.metcon_disposition",
    ]


def test_band_1_duration_findings_have_valid_dispositions():
    from camat.check_mei_consistency import check_mei_files

    findings = [asdict(finding) for finding in check_mei_files(
        [ROOT / work["file"] for work in WORKS], root_dir=ROOT, document_mode="standalone",
    ) if finding.check in {"layer_duration_underfull", "layer_duration_overfull"}]
    assert len(findings) == 141
    rows = [row for work in WORKS for row in duration_disposition_rows(
        work, root_dir=ROOT, findings=findings, profile=PROFILE, mode="release", musical_diagnostics_ran=True,
    )]
    assert rows == []


@pytest.mark.parametrize("manifest", ["works.json", "editorial-works.json"])
def test_band_1_manifest_metadata_and_schema_prologs(manifest):
    works = json.loads((ROOT / "validation" / manifest).read_text())["works"]
    assert len(works) == 57
    assert any(work["key"] == "part3_12_a_solis_ortus_cardine" and work["catalogue"] == "SSWV 150" for work in works)
    assert all("final_file" not in work for work in works)
    labels = {}
    for work in works:
        raw = (ROOT / work["file"]).read_bytes()
        prolog = re.split(rb"<mei(?=[\s>])", raw, maxsplit=1)[0]
        assert all(pi in re.findall(rb"<\?xml-model\s+.*?\?>", prolog, re.S) for pi in MEI_51_PIS), work["key"]
        if work["catalogue"] in {"SSWV 157", "SSWV 158"}:
            labels[work["catalogue"]] = format_layout_label(work["staff_roles"])
    assert labels == {"SSWV 157": "3 staves · organ (pedaliter)", "SSWV 158": "3 staves · organ (pedaliter)"}


@pytest.mark.parametrize("with_pis", [True, False])
def test_optimize_rest_placements_writes_separate_schema_pi_lines(tmp_path, with_pis):
    raw = FIXTURE.read_bytes()
    declaration, _, body = raw.partition(MEI_51_PIS[0] + b"\n" + MEI_51_PIS[1])
    model_pis = b"".join(MEI_51_PIS) if with_pis else b""
    path = tmp_path / "rest_placements.mei"
    path.write_bytes(declaration + model_pis + body)
    optimized, _ = optimize_rest_placements(path, horizontal=False, vertical=False)
    lines = optimized.splitlines()
    assert lines[0] == b'<?xml version="1.0" encoding="UTF-8"?>'
    assert tuple(lines[1:3]) == MEI_51_PIS
    assert lines[3].startswith(b"<mei ")
    assert optimized.endswith(b"</mei>\n")
