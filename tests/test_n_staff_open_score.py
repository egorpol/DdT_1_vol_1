"""Unit tests for N-staff open-score support (Part I No. 14 Canones aliquot & Part III pedaliter)."""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import assemble_work_mei
import build_site
from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.gate import _infer_staff_roles_from_mei, run_deterministic_gate

MEI = "{http://www.music-encoding.org/ns/mei}"


def _sample_4staff_canon_mei() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>Canon Probe</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile>
      <surface xml:id="surface_bsb00023110_00098" n="1" ulx="0" uly="0" lrx="2400" lry="3400"
               corresp="https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/98">
        <graphic target="https://api.digitale-sammlungen.de/iiif/image/v2/bsb00023110_00098/full/full/0/default.jpg"
                 width="2400" height="3400"/>
        <zone xml:id="z1" type="measure" ulx="100" uly="500" lrx="500" lry="1100"/>
      </surface>
    </facsimile>
    <body>
      <mdiv xml:id="md1">
        <score>
          <scoreDef xml:id="sd1">
            <staffGrp xml:id="sg1" symbol="bracket">
              <staffDef xml:id="sdef1" n="1" lines="5" clef.shape="C" clef.line="1"><keySig sig="0"/><meterSig count="4" unit="2" sym="cut"/></staffDef>
              <staffDef xml:id="sdef2" n="2" lines="5" clef.shape="C" clef.line="3"><keySig sig="0"/><meterSig count="4" unit="2" sym="cut"/></staffDef>
              <staffDef xml:id="sdef3" n="3" lines="5" clef.shape="C" clef.line="4"><keySig sig="0"/><meterSig count="4" unit="2" sym="cut"/></staffDef>
              <staffDef xml:id="sdef4" n="4" lines="5" clef.shape="F" clef.line="4"><keySig sig="0"/><meterSig count="4" unit="2" sym="cut"/></staffDef>
            </staffGrp>
          </scoreDef>
          <section xml:id="sec1">
            <pb xml:id="pb1" n="1" facs="#surface_bsb00023110_00098"/>
            <measure xml:id="m1" n="1" facs="#z1" right="rptend">
              <staff xml:id="st1" n="1"><layer xml:id="l1" n="1"><note xml:id="n1" pname="e" oct="5" dur="breve"/></layer></staff>
              <staff xml:id="st2" n="2"><layer xml:id="l2" n="1"><note xml:id="n2" pname="a" oct="4" dur="breve"/></layer></staff>
              <staff xml:id="st3" n="3"><layer xml:id="l3" n="1"><note xml:id="n3" pname="a" oct="3" dur="breve"><verse n="1"><syl>Va</syl></verse></note></layer></staff>
              <staff xml:id="st4" n="4"><layer xml:id="l4" n="1"><note xml:id="n4" pname="a" oct="2" dur="breve"/></layer></staff>
              <repeatMark staff="3" tstamp="1" func="segno"/>
            </measure>
          </section>
        </score>
      </mdiv>
    </body>
  </music>
</mei>
"""


def test_infer_staff_roles_and_assemble_4staff_canon(tmp_path: Path) -> None:
    src = tmp_path / "part1_14_canon_01_stage3.mei"
    src.write_text(_sample_4staff_canon_mei(), encoding="utf-8")

    roles = _infer_staff_roles_from_mei(src)
    assert roles == {"1": "cantus", "2": "altus", "3": "tenor", "4": "bassus"}

    out = tmp_path / "part1_14_canon_01_corr.mei"
    res = assemble_work_mei.assemble_work(
        work_key="part1_14_canon_01",
        title="1. Canon contrarius in 5. Cantio sacra",
        catalogue="SSWV 115",
        pages=[98],
        stage3_dir=tmp_path,
        out_path=out,
        input_meis=[src],
    )
    assert res["total_measures"] == 1

    root = ET.parse(out).getroot()
    sg = root.find(f".//{MEI}score/{MEI}scoreDef/{MEI}staffGrp")
    assert sg is not None and sg.get("symbol") == "bracket"
    sdefs = sg.findall(f"{MEI}staffDef")
    assert [(s.get("n"), s.get("clef.shape"), s.get("clef.line")) for s in sdefs] == [
        ("1", "C", "1"),
        ("2", "C", "3"),
        ("3", "C", "4"),
        ("4", "F", "4"),
    ]
    instrs = [s.find(f"{MEI}instrDef") for s in sdefs]
    assert [(i.get("midi.channel"), i.get("midi.instrnum")) for i in instrs if i is not None] == [
        ("0", "19"),
        ("1", "19"),
        ("2", "19"),
        ("3", "19"),
    ]
    # repeatMark, verse, syl should all get xml:ids
    for tag in ("repeatMark", "verse", "syl"):
        el = root.find(f".//{MEI}{tag}")
        assert el is not None and el.get("{http://www.w3.org/XML/1998/namespace}id")

    # build_site.extract_work_parts derives 4 labelled voices
    parts = build_site.extract_work_parts(out, roles)
    assert [p["label"] for p in parts] == ["Cantus", "Altus", "Tenor", "Bassus"]
    assert [p["channel"] for p in parts] == [0, 1, 2, 3]

    # Full deterministic gate passes cleanly with 0 blocking errors & 0 non-IIIF warnings
    gate = run_deterministic_gate(out, staff_roles=roles, page_mode=False, expected_pages=1, expected_systems=1)
    assert gate["passed"] is True, gate["blocking_errors"]
    assert gate["blocking_error_count"] == 0
    non_iiif_warnings = [w for w in gate["warnings"] if not (w.get("stage") == "schematron" and w.get("element") == "surface")]
    assert non_iiif_warnings == [], non_iiif_warnings


def test_context_bundle_system_offset_matches_kb_22_23(tmp_path: Path) -> None:
    # Canon 4 starts at page-global system 4 on p. 78 -> system_offset=3 matches kb_22 (1:78:4:4)
    src = tmp_path / "canon4.mei"
    src.write_text(_sample_4staff_canon_mei(), encoding="utf-8")
    zones = [[{"zone_id": f"z{i}", "measure_id": "m1" if i == 1 else ""} for i in range(1, 5)]]
    bundles = build_page_system_bundles(
        src,
        printed_page=78,
        bsb_stem="bsb00023110_00098",
        zone_systems=zones,
        system_offset=3,
    )
    assert len(bundles) == 1
    kb_ids = [k["id"] for k in bundles[0]["kritische_bemerkungen"]]
    assert kb_ids == ["kb_22"]
    assert [k["id"] for k in bundles[0]["measures"][3]["kritische_bemerkungen"]] == ["kb_22"]
