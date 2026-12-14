"""Tests for Stage 0 deterministic pre-pass (layout, layers, meters, 00071 filter, Verovio)."""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import stage0_prepass as s0
from ai_editorial_loop.dsl import MEI, XML_ID
from ai_editorial_loop.render import render_mei_to_svg_pages

CORPUS = ROOT / "01_scheidt_tabulatura_nova_bsb00023110"


def test_parse_page_spec_and_meter_spec():
    assert s0.parse_page_spec("25-30") == [25, 26, 27, 28, 29, 30]
    assert s0.parse_page_spec("30, 25-26, 25") == [25, 26, 30]
    with pytest.raises(ValueError):
        s0.parse_page_spec("30-25")
    assert s0.parse_meter_spec("4/2:cut") == {"count": "4", "unit": "2", "sym": "cut"}
    assert s0.parse_meter_spec("4/4:common") == {"count": "4", "unit": "4", "sym": "common"}
    assert s0.parse_meter_spec(None) is None


def test_00071_spurious_header_box_is_filtered():
    ann71 = CORPUS / "bsb00023110_00071_measure_annotations.xml"
    zones, filtered = s0.load_annotation_zones(ann71, "bsb00023110_00071")
    assert any(z["zone_id"] == "zone_a6a4044aa6c7469483" for z in filtered)
    assert all(z["zone_id"] != "zone_a6a4044aa6c7469483" for z in zones)

    # Also test geometric header-box fallback with an unknown stem!
    zones_unknown, filtered_unknown = s0.load_annotation_zones(ann71, "bsb00023110_99999")
    assert filtered_unknown == []
    systems, geom_filtered = s0.cluster_zones_into_systems(zones_unknown, filter_geometric_header=True)
    assert len(geom_filtered) == 1
    assert geom_filtered[0]["zone_id"] == "zone_a6a4044aa6c7469483"
    assert len(systems) == 7


def test_stage0_pilot_a_00025_and_00026_determinism(tmp_path):
    manifest = s0.run_stage0_on_pages(
        [25, 26],
        corpus_dir=CORPUS,
        out_dir=tmp_path / "stage0",
        render_crops=False,
        run_gate=False,
    )
    assert manifest["page_count"] == 2
    assert manifest["total_measures"] == 84
    assert manifest["total_zone_systems"] == 15
    assert manifest["mismatch_pages"] == []

    p25, p26 = manifest["pages"]
    assert p25["zone_system_count"] == 7
    assert p25["bars_per_system"] == [6, 4, 5, 5, 5, 4, 5]
    assert p25["rebuilt_sb_count"] == 6
    assert p25["opening_meter"] == {"count": "4", "unit": "2", "sym": "cut"}

    # Verify 00025 Stage 0 XML structure
    r25 = ET.parse(p25["stage0_mei"]).getroot()
    sec25 = r25.find(f".//{MEI}section")
    assert len(sec25.findall(f"{MEI}pb")) == 1
    assert len(sec25.findall(f"{MEI}sb")) == 6
    # Zero Staff 2 layers >= 5 remain
    s2_layers = {
        ly.get("n")
        for st in r25.findall(f".//{MEI}staff[@n='2']")
        for ly in st.findall(f"{MEI}layer")
    }
    assert s2_layers <= {"1", "2", "3", "4"}
    # Zero @ppq or @dur.ppq remain, zero form="sym" on meterSig
    assert all("ppq" not in el.attrib and "dur.ppq" not in el.attrib for el in r25.iter())
    for ms in r25.findall(f".//{MEI}meterSig"):
        assert ms.get("form") is None
        assert (ms.get("count"), ms.get("unit"), ms.get("sym")) == ("4", "2", "cut")
    # Verify Verovio renders 1 page / 7 systems cleanly under LC_NUMERIC=C
    svgs, _, _ = render_mei_to_svg_pages(Path(p25["stage0_mei"]))
    assert len(svgs) == 1
    assert svgs[0].count('class="system"') == 7

    # Verify 00026: inherits 4/2 cut for 1. Versus (mm. 1-5), switches to 4/4 common at m. 6 (2. Versus),
    # and places <sb/> BEFORE the mid-section <scoreDef> so System 2 opens cleanly!
    assert p26["zone_system_count"] == 8
    assert p26["bars_per_system"] == [5, 12, 7, 7, 6, 5, 4, 4]
    assert p26["inherited_opening_meter"] is True
    assert p26["opening_meter"] == {"count": "4", "unit": "2", "sym": "cut"}
    assert p26["ending_meter"] == {"count": "4", "unit": "4", "sym": "common"}
    r26 = ET.parse(p26["stage0_mei"]).getroot()
    sec26 = list(r26.find(f".//{MEI}section"))
    sd_idx = next(i for i, el in enumerate(sec26) if el.tag == f"{MEI}scoreDef")
    assert sec26[sd_idx - 1].tag == f"{MEI}sb"
    assert sec26[sd_idx + 1].tag == f"{MEI}measure" and sec26[sd_idx + 1].get("n") == "6"


def test_stage0_partial_facs_mismatch_page_00031_still_rebuilds_systems(tmp_path):
    """The prefix-zipped facsimile must not hide a missing bar in system 4."""
    manifest = s0.run_stage0_on_pages(
        [31],
        corpus_dir=CORPUS,
        out_dir=tmp_path / "stage0_31",
        render_crops=False,
        run_gate=False,
    )
    p31 = manifest["pages"][0]
    assert p31["zone_mismatch"] is True
    assert p31["facs_systems_aligned"] is True
    assert p31["unmatched_zone_count"] == 0
    assert p31["alignment_status"] == "aligned_dp"
    assert p31["stage2_ready"] is True
    assert p31["measure_count"] == 38
    assert p31["placeholder_count"] == 1
    zones = [z for system in p31["zone_systems"] for z in system]
    source, continuation = zones[21:23]
    assert source["measure_n"] == source["raw_measure_n"] == "22"
    assert source["omr_merged_source"]
    assert continuation["measure_n"] == "23"
    assert continuation["omr_merged_continuation"]
    assert source["paired_measure_id"] == continuation["measure_id"]
    measures = ET.parse(p31["stage0_mei"]).findall(f".//{MEI}measure")
    assert [m.get("facs") for m in measures] == [f"#{z['zone_id']}" for z in zones]
    assert measures[22].get("type") == "omr-placeholder"
    assert p31["zone_system_count"] == 7
    assert p31["rebuilt_sb_count"] == 6

    svgs, _, _ = render_mei_to_svg_pages(Path(p31["stage0_mei"]))
    assert len(svgs) == 1
    assert svgs[0].count('class="system"') == 7


def test_stage0_initial_meter_override_and_mid_keysig_stripping(tmp_path):
    """--initial-meter overrides misread opening sym='common' on 00031 and strips bogus mid-section keySigs on 00034-35."""
    manifest = s0.run_stage0_on_pages(
        [31, 34, 35],
        corpus_dir=CORPUS,
        out_dir=tmp_path / "stage0_override",
        initial_meter={"count": "4", "unit": "2", "sym": "cut"},
        render_crops=False,
        run_gate=False,
    )
    by_page = {p["bsb_image_number"]: p for p in manifest["pages"]}
    assert by_page[31]["opening_meter"] == {"count": "4", "unit": "2", "sym": "cut"}
    assert by_page[34]["stripped_mid_keysigs"] == 1
    assert by_page[35]["stripped_mid_keysigs"] == 2
    for n in (34, 35):
        sec = ET.parse(by_page[n]["stage0_mei"]).find(f".//{MEI}section")
        assert sec.findall(f"{MEI}scoreDef") == []


def test_stage0_midpage_meter_override_propagates_to_next_page(tmp_path):
    """--meter-override 36:22=4/2:cut fixes 2. Versus on 00036 and propagates 4/2 cut into 00037 mm. 1-14."""
    overrides = s0.parse_meter_overrides(["36:22=4/2:cut"])
    assert overrides == {36: {"22": {"count": "4", "unit": "2", "sym": "cut"}}}
    manifest = s0.run_stage0_on_pages(
        [36, 37],
        corpus_dir=CORPUS,
        out_dir=tmp_path / "stage0_sswv104",
        meter_overrides=overrides,
        render_crops=False,
        run_gate=False,
    )
    p36, p37 = manifest["pages"]
    assert p36["opening_meter"] == {"count": "4", "unit": "2", "sym": "cut"}
    assert p36["ending_meter"] == {"count": "4", "unit": "2", "sym": "cut"}
    assert p36["stripped_mid_keysigs"] == 1
    assert p37["inherited_opening_meter"] is True
    assert p37["opening_meter"] == {"count": "4", "unit": "2", "sym": "cut"}
    assert p37["ending_meter"] == {"count": "4", "unit": "4", "sym": "common"}


def test_00046_split_measure_zone_merges_and_aligns_dp(tmp_path):
    """BSB split zone on p. 26 Sys 6 m. 4 merges cleanly so 00046 aligns 44 raw -> 45 zones via DP."""
    ann46 = CORPUS / "bsb00023110_00046_measure_annotations.xml"
    zones, filtered = s0.load_annotation_zones(ann46, "bsb00023110_00046")
    assert len(zones) == 45
    assert any(z["zone_id"] == "zone_7382aa8473b5427689" for z in filtered)
    merged = next(z for z in zones if z["zone_id"] == "zone_485bff1825ee46838b")
    assert (merged["ulx"], merged["lrx"]) == (2137, 2816)

    manifest = s0.run_stage0_on_pages(
        [46],
        corpus_dir=CORPUS,
        out_dir=tmp_path / "stage0_46",
        initial_meter={"count": "4", "unit": "4", "sym": "common"},
        render_crops=False,
        run_gate=False,
    )
    p46 = manifest["pages"][0]
    assert p46["alignment_status"] == "aligned_dp"
    assert p46["stage2_ready"] is True
    assert p46["bars_per_system"] == [7, 7, 4, 4, 4, 4, 5, 10]
    assert p46["placeholder_count"] == 1
    sys5 = p46["zone_systems"][4]
    assert sys5[2]["omr_merged_source"] is True
    assert sys5[3]["omr_merged_continuation"] is True


def test_stage0_key_sig_override_and_hairpin_stripping(tmp_path):
    """--key-sig 1f fixes OMR-missed opening flats on 00053-00054 and strips bogus hairpins on 00056."""
    import assemble_work_mei as awm

    manifest = s0.run_stage0_on_pages(
        [53, 56],
        corpus_dir=CORPUS,
        out_dir=tmp_path / "stage0_sswv106",
        initial_meter={"count": "4", "unit": "4", "sym": "common"},
        key_sig="1f",
        render_crops=False,
        run_gate=False,
    )
    by_page = {p["bsb_image_number"]: p for p in manifest["pages"]}
    p53 = by_page[53]
    p56 = by_page[56]

    assert p53["opening_key_sig"] == "1f"
    assert p53["stripped_mid_keysigs"] == 1
    r53 = ET.parse(p53["stage0_mei"]).getroot()
    assert [k.get("sig") for k in r53.findall(f".//{MEI}keySig")] == ["1f", "1f"]
    assert awm._extract_opening_key_sig(r53) == "1f"

    assert p56["opening_key_sig"] == "1f"
    assert p56["stripped_hairpins"] == 8
    r56 = ET.parse(p56["stage0_mei"]).getroot()
    assert r56.findall(f".//{MEI}hairpin") == []

