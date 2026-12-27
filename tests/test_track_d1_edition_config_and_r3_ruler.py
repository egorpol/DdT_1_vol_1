from __future__ import annotations

import json
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import stage0_prepass as s0
import stage2_apply_and_gate as s2
from ai_editorial_loop import notehead_geometry as geometry
from ai_editorial_loop.aligner import align_page, normalize_facsimile
from ai_editorial_loop.dsl import MEI, MEI_NS, XML_ID
from ai_editorial_loop.stage2_workflow_common import build_retry_prompt, build_round1_prompt
from apply_review_exports import _compose_zone_overrides_data
from assemble_work_mei import assemble_work
from build_stage3_audit_packet import build_audit_packet
from edition_pipeline import EditionConfig, load_edition_config
from edition_pipeline.work_spec import load_work_spec

CORPUS = s0.DEFAULT_CORPUS_DIR


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _xml(path: Path, root: ET.Element):
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def _make_score(widths: list[list[int]]) -> tuple[ET.Element, ET.Element, list[list[dict]]]:
    root = ET.fromstring(f"""
    <mei xmlns="{MEI_NS}"><music><body><mdiv><score>
      <scoreDef><meterSig count="4" unit="4"/><staffGrp>
        <staffDef n="1" lines="5"><clef shape="C" line="3"/></staffDef>
      </staffGrp></scoreDef><section/>
    </score></mdiv></body></music></mei>
    """)
    section = root.find(f".//{MEI}section")
    systems = []
    number = 1
    for row, sizes in enumerate(widths):
        if row:
            ET.SubElement(section, f"{MEI}sb")
        zones = []
        x = 20
        y = 30 + 180 * row
        for width in sizes:
            zid = f"z{number}"
            measure = ET.SubElement(section, f"{MEI}measure", {XML_ID: f"m{number}", "n": str(number), "facs": f"#{zid}"})
            staff = ET.SubElement(measure, f"{MEI}staff", {"n": "1"})
            layer = ET.SubElement(staff, f"{MEI}layer", {"n": "1"})
            ET.SubElement(layer, f"{MEI}note", {XML_ID: f"note{number}", "dur": "1", "pname": "c", "oct": "4"})
            zones.append({
                "zone_id": zid, "measure_id": f"m{number}", "measure_n": str(number),
                "ulx": x, "uly": y, "lrx": x + width, "lry": y + 100,
                "width": width, "height": 100,
            })
            x += width
            number += 1
        systems.append(zones)
    return root, section, systems


def _annotation(systems: list[list[dict]]) -> ET.Element:
    surface = ET.Element(f"{MEI}surface")
    ET.SubElement(surface, f"{MEI}graphic", {
        "width": str(max(z["lrx"] for system in systems for z in system) + 35),
        "height": str(max(z["lry"] for system in systems for z in system) + 35),
    })
    for system in systems:
        for z in system:
            ET.SubElement(surface, f"{MEI}zone", {XML_ID: z["zone_id"], "type": "measure", **{
                axis: str(z[axis]) for axis in ("ulx", "uly", "lrx", "lry")
            }})
    return surface


def _write_scan(path: Path, annotation: ET.Element, systems: list[list[dict]], *, blank_last: bool = False):
    graphic = annotation.find(f"{MEI}graphic")
    path.parent.mkdir(parents=True, exist_ok=True)
    with Image.new("RGB", (int(graphic.get("width")), int(graphic.get("height"))), "white") as scan:
        draw = ImageDraw.Draw(scan)
        for system in systems[:-1] if blank_last else systems:
            for k in range(5):
                y = system[0]["uly"] + 12 + k * 18
                draw.line((system[0]["ulx"], y, system[-1]["lrx"], y), fill="black", width=2)
        scan.save(path)


def test_config_schema_helpers_and_stdlib_import(tmp_path):
    cfg = load_edition_config(ROOT)
    assert cfg == EditionConfig()
    assert cfg.page_stem(33) == "bsb00023110_00033"
    assert cfg.parse_page_number("surface_bsb00023110_00033_stage0") == 33
    assert cfg.image_number_from_printed(cfg.printed_page(33)) == 33
    assert cfg.iiif_canvas_uri(33).endswith("/canvas/33")
    assert cfg.parse_page_number(cfg.iiif_canvas_uri(33)) == 33
    assert cfg.iiif_image_uri(cfg.page_stem(33), 100).endswith("/full/100,/0/default.jpg")
    assert load_edition_config(tmp_path) == cfg
    with pytest.raises(TypeError):
        cfg.defaults.staff_roles["1"] = "changed"
    file = tmp_path / "edition.toml"
    with pytest.raises(FileNotFoundError):
        load_edition_config(tmp_path, file)
    for data in (
        "schema_version = true", "schema_version = 2", "schema_version = 1\n[source]\npage_offset = true",
        "schema_version = 1\n[stage0]\nnot_a_toggle = true",
        "schema_version = 1\n[stage0]\nstrip_generic_labels = 'piano'",
        "schema_version = 1\n[paths]\ncorpus_dir = 42",
    ):
        file.write_text(data, encoding="utf-8")
        with pytest.raises(ValueError):
            load_edition_config(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-S", "-c",
         "import sys; sys.path.insert(0, 'scripts'); import edition_pipeline, build_stage3_audit_packet; "
         "assert not {'edition_pipeline.replay', 'edition_pipeline.finalize'} & sys.modules.keys(); "
         "assert edition_pipeline.load_edition_config().stage0.staff_ruler"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    file.write_text('schema_version = 1\n[source]\nscan_prefix = "bsb99999999"\npage_offset = 0', encoding="utf-8")
    new_edition = load_edition_config(tmp_path).edition
    assert "bsb00023110" not in new_edition.source_label
    assert not new_edition.base_source_urn
    spec = {"work_key": "w", "work_id": "w", "label": "W", "title": "W", "catalogue": "1", "pages": [1]}
    assert load_work_spec(spec, root=tmp_path)["printed_from"] == "1"


def test_band_two_stage0_work_assembly_audit_and_scan(tmp_path):
    (tmp_path / "edition.toml").write_text("""
schema_version = 1
[edition]
id = "DdT_1_vol_2"
title = "Tabulatura Nova II"
display_name = "Band 2"
source_label = "Band 2 printed source"
base_source_id = "src.band2"
base_source_urn = "urn:nbn:de:bvb:12-bsb99999999-0"
[source]
scan_prefix = "bsb99999999"
page_offset = 10
page_digits = 4
iiif_canvas_prefix = "https://example.test/vol2/canvas/"
iiif_image_prefix = "https://example.test/vol2/image/"
image_ext = ".png"
[paths]
corpus_dir = "new_corpus"
img_subdir = "scans"
final_dir = "finished"
[stage0]
strip_hairpins = false
""", encoding="utf-8")
    cfg = load_edition_config(tmp_path)
    stem = "bsb99999999_0011"
    root, section, systems = _make_score([[180, 180], [180, 180]])
    annotation = _annotation(systems)
    ET.SubElement(section.find(f"{MEI}measure"), f"{MEI}hairpin", {
        "staff": "1", "form": "cres", "tstamp": "1", "tstamp2": "0m+3",
    })
    normalize_facsimile(root, annotation, systems, stem, 11, edition_config=cfg)
    corpus = cfg.corpus_path(tmp_path)
    _xml(corpus / f"{stem}_facs_zones.mei", root)
    _xml(corpus / f"{stem}_measure_annotations.xml", annotation)
    scan = cfg.img_path(tmp_path, stem)
    _write_scan(scan, annotation, systems)
    stage0 = tmp_path / "stage0"
    assert s0.main(["--edition-config", str(tmp_path / "edition.toml"), "--pages", "11",
                    "--out", str(stage0), "--skip-renders", "--skip-gate"]) == 0
    rec = _json(stage0 / "stage0_manifest.json")["pages"][0]
    assert (rec["bsb_stem"], rec["printed_page"], rec["alignment_status"]) == (stem, 1, "aligned_exact")
    mei = ET.parse(rec["stage0_mei"]).getroot()
    assert mei.find(f".//{MEI}hairpin") is not None
    assert mei.find(f".//{MEI}surface").get("corresp") == "https://example.test/vol2/canvas/11"
    assert geometry.resolve_scan_for_mei(mei, corpus_root=tmp_path) == scan
    spec = {"work_key": "new_work", "work_id": "new_work", "label": "New", "title": "New Work",
            "catalogue": "SSWV 001", "pages": [11], "stage3_dir": "stage3"}
    with pytest.raises(ValueError, match="> 20"):
        load_work_spec(spec, root=ROOT)
    resolved = load_work_spec(spec, root=tmp_path)
    assert (resolved["page_offset"], resolved["printed_from"]) == (10, "1")
    assert resolved["consulted_sources"] == ["src.band2"]
    assert resolved["primary_canvas_prefix"] == cfg.source.iiif_canvas_prefix
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    shutil.copyfile(rec["stage0_mei"], stage3 / f"{stem}_stage3.mei")
    result_path = tmp_path / cfg.final_mei_rel(resolved["work_key"])
    assemble_work(work_key=resolved["work_key"], title=resolved["title"], catalogue=resolved["catalogue"],
                  pages=resolved["pages"], stage3_dir=stage3, out_path=result_path)
    assembled = result_path.read_text(encoding="utf-8")
    assert "bsb00023110" not in assembled and "01_scheidt_tabulatura_nova_final" not in assembled
    assert 'xml:id="src.band2"' in assembled and 'from="1" to="1"' in assembled
    stage2 = tmp_path / "stage2"
    stage2.mkdir()
    (stage2 / f"{stem}_stage2_report.json").write_text(json.dumps({
        "final_summary": {"bundles_json": rec["bundles_json"]},
    }), encoding="utf-8")
    packet = build_audit_packet(11, stage2, stage3)
    assert packet.name == "stage3_audit_packet_0011.md"
    assert f"{stem} (p. 1," in packet.read_text(encoding="utf-8")


def test_ruler_clef_plan_with_leading_trailing_mixed_and_linked_clefs():
    root = ET.fromstring(f"""
    <score xmlns="{MEI_NS}">
      <scoreDef><staffGrp><staffDef n="1" clef.shape="C" clef.line="3"/></staffGrp></scoreDef>
      <section>
        <measure xml:id="single"><staff n="1"><layer><note dur="4"/></layer></staff></measure>
        <measure xml:id="trailing"><staff n="1"><layer><note dur="4"/><clef xml:id="bass" shape="F" line="4"/></layer></staff></measure>
        <measure xml:id="inherits"><staff n="1"><layer><note dur="4"/></layer></staff></measure>
        <measure xml:id="leading"><staff n="1"><layer n="1"><clef xml:id="treble" shape="G" line="2"/><note dur="4"/></layer>
          <layer n="2"><clef sameas="#treble"/><note dur="4"/></layer></staff></measure>
        <measure xml:id="mixed"><staff n="1"><layer><chord dur="4"/><clef sameas="#bass"/><note dur="4"/></layer></staff></measure>
        <scoreDef><staffGrp><staffDef n="1"><clef shape="C" line="4"/></staffDef></staffGrp></scoreDef>
        <measure xml:id="reset"><staff n="1"><layer><note dur="4"/></layer></staff></measure>
      </section>
    </score>""")
    assert geometry.plan_page_ruler_clefs(root) == {
        "single": ({1: ("C", 3)}, []), "trailing": ({1: ("C", 3)}, []),
        "inherits": ({1: ("F", 4)}, []), "leading": ({1: ("G", 2)}, []),
        "mixed": ({1: ("G", 2)}, [1]), "reset": ({1: ("C", 4)}, []),
    }
    assert geometry.plan_measure_ruler_clefs(root, "leading") == ({1: ("G", 2)}, [], {"1": "F4"})


def test_pitchless_overlay_keeps_warped_lines_and_page_fallback(tmp_path, monkeypatch):
    root, section, systems = _make_score([[200, 200], [200]])
    ET.SubElement(section.find(f".//{MEI}layer"), f"{MEI}clef", {"shape": "F", "line": "4"})
    ET.SubElement(section.find(f".//{MEI}layer"), f"{MEI}note", {"dur": "4"})
    mei = tmp_path / "stage0.mei"
    _xml(mei, root)
    image = tmp_path / "scan.png"
    _write_scan(image, _annotation(systems), systems, blank_last=True)
    with Image.open(image) as scan:
        page = geometry.load_page(scan, systems)
        ruled = np.asarray(geometry.render_staff_ruler_overlay(scan, page, "m1"))
        pitchless = np.asarray(geometry.render_staff_ruler_overlay(scan, page, "m1", pitchless_staves={1}))
        neutral = np.asarray(geometry.render_staff_ruler_overlay(scan, page, "m1", neutral=True))
    np.testing.assert_array_equal(pitchless, neutral)
    assert (pitchless[:, :, 2] > pitchless[:, :, 0]).any()
    assert np.any(ruled[:, :35] != pitchless[:, :35])
    np.testing.assert_array_equal(ruled[:, 35:], pitchless[:, 35:])
    rendered = geometry.render_page_staff_ruler_crops(image, mei, systems, tmp_path / "ruler")
    assert rendered["rendered_count"] == 2
    assert rendered["mixed_clef_measures"] == {"m1": [1]}
    assert rendered["fallback_measure_ids"] == ["m3"]

    def fail_geometry(*args, **kwargs):
        raise ValueError("unusable geometry")

    monkeypatch.setattr(geometry, "load_page", fail_geometry)
    crops = {"measure_pngs": {"m1": "unruled.png"}}
    s0.add_staff_ruler_crops(crops, image, mei, systems, tmp_path / "failed", prefix="fail",
                             stage0=EditionConfig().stage0, enabled=True)
    assert crops["measure_pngs"] == crops["unruled_measure_pngs"] == {"m1": "unruled.png"}
    assert crops["ruler_measure_pngs"] == {}
    assert crops["staff_ruler"]["error"] == "unusable geometry"
    assert crops["staff_ruler"]["fallback_measure_ids"] == ["m1", "m2", "m3"]


def test_real_stage0_default_ruler_retry_and_blind_audit(tmp_path, monkeypatch):
    if not (CORPUS / "img/bsb00023110_00033.jpg").is_file():
        pytest.skip("Band 1 scans unavailable")
    real_renderer = geometry.render_page_staff_ruler_crops
    sources = []

    def spy(img, mei, *args, **kwargs):
        sources.append(mei)
        return real_renderer(img, mei, *args, **kwargs)

    monkeypatch.setattr(geometry, "render_page_staff_ruler_crops", spy)
    out = tmp_path / "stage0"
    rec = s0.run_stage0_on_pages([33], out_dir=out, run_gate=False)["pages"][0]
    stem = rec["bsb_stem"]
    assert sources == [Path(rec["stage0_mei"])]
    facs = rec["facs_crops"]
    assert facs["staff_ruler"]["source"] == "stage0_mei"
    assert facs["staff_ruler"]["fallback_measure_ids"] == []
    assert len(facs["measure_pngs"]) == len(facs["ruler_measure_pngs"]) == len(facs["unruled_measure_pngs"]) == 30
    bundles = _json(Path(rec["bundles_json"]))
    crops = bundles[0]["measures"][0]["crops"]
    assert crops["facs_measure_has_ruler"] is True
    assert Path(crops["facs_measure_unruled_png"]).is_file()
    assert Path(crops["facs_measure_png"]).is_file()
    assert "pitchless blue lines on mixed-clef staves" in build_round1_prompt(bundles[0])

    stage2 = tmp_path / "stage2"
    edits = tmp_path / "edits.json"
    edits.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["stage2_apply_and_gate.py", "--page", "33", "--stage0-dir", str(out),
                                    "--base-mei", rec["stage0_mei"], "--system-edits-json", str(edits),
                                    "--out-mei", str(stage2 / f"{stem}_iter2.mei"),
                                    "--out-dir", str(stage2), "--round-label", "iter2"])
    assert s2.main() == 0
    retry_path = stage2 / f"{stem}_iter2_bundles.json"
    retry = _json(retry_path)[0]
    retry_crops = retry["measures"][0]["crops"]
    assert retry_crops["facs_measure_png"] == crops["facs_measure_png"]
    assert retry_crops["facs_measure_unruled_png"] == crops["facs_measure_unruled_png"]
    assert retry_crops["facs_measure_has_ruler"] is True
    assert crops["facs_measure_png"] in build_retry_prompt(retry, ["test retry"], 2)

    (stage2 / f"{stem}_stage2_report.json").write_text(json.dumps({
        "final_summary": {"bundles_json": str(retry_path)},
    }), encoding="utf-8")
    stage3 = tmp_path / "stage3"
    packet = build_audit_packet(33, stage2, stage3).read_text(encoding="utf-8")
    assert crops["facs_measure_unruled_png"] in packet and crops["facs_measure_png"] not in packet
    ruled_packet = build_audit_packet(33, stage2, stage3, use_ruler_crops=True).read_text(encoding="utf-8")
    assert crops["facs_measure_png"] in ruled_packet

    opt_out = tmp_path / "opt_out"
    assert s0.main(["--pages", "33", "--out", str(opt_out), "--no-staff-ruler", "--skip-gate"]) == 0
    plain = _json(opt_out / "stage0_manifest.json")["pages"][0]
    assert len(sources) == 1
    assert plain["facs_crops"]["staff_ruler"] == {"enabled": False}
    assert plain["facs_crops"]["measure_pngs"] == plain["facs_crops"]["unruled_measure_pngs"]
    plain_bundle = _json(Path(plain["bundles_json"]))[0]
    assert plain_bundle["measures"][0]["crops"]["facs_measure_has_ruler"] is False
    assert "warped blue staff-line" not in build_round1_prompt(plain_bundle)


@pytest.mark.parametrize(("page", "reason"), [
    (46, "zone_override_merged_into:zone_485bff1825ee46838b"),
    (71, "manual_zone_override_delete"),
    (94, "manual_zone_override_delete"),
])
def test_tracked_zone_filters(page, reason):
    stem = load_edition_config(ROOT).page_stem(page)
    _, filtered = s0.load_annotation_zones(CORPUS / f"{stem}_measure_annotations.xml", stem)
    assert [row["reason"] for row in filtered] == [reason] * (2 if page == 94 else 1)


def test_zone_override_validation_and_review_export_preservation(tmp_path):
    _, _, systems = _make_score([[200, 200]])
    annotation = tmp_path / "zones.xml"
    _xml(annotation, _annotation(systems))
    for override in (
        {"unknown": {"action": "delete"}}, {"z1": {"action": "unknown"}},
        {"z1": {"action": "merge_into", "target": "unknown"}},
        {"z1": {"action": "merge_into", "target": "z1"}},
        {"z1": {"action": "merge_into", "target": "z2"}, "z2": {"action": "delete"}},
        {"z1": {"action": "merge_into", "target": "z2"}, "z2": {"action": "merge_into", "target": "z1"}},
        {"z1": {"action": "add"}}, {"new": {"action": "add", "ulx": 10, "uly": 1, "lrx": 5, "lry": 10}},
    ):
        with pytest.raises(ValueError):
            s0.load_annotation_zones(annotation, "scan", zone_overrides=override)
    merged, filtered = s0.load_annotation_zones(annotation, "scan", zone_overrides={
        "z2": {"action": "merge_into", "target": "z1"},
        "z1": {"action": "update", "ulx": 1, "uly": 10, "lrx": 300, "lry": 200},
    })
    assert len(merged) == 1 and merged[0]["lrx"] == 300
    assert filtered[0]["zone_id"] == "z2"
    for loader in (s0.load_zone_overrides, s0.load_alignment_overrides):
        with pytest.raises(FileNotFoundError):
            loader(tmp_path / "missing.json")
        assert loader(root=tmp_path) == {}

    source = ROOT / "validation/zone_overrides.json"
    tracked = s0.load_zone_overrides(source)
    entry = tracked["bsb00023110_00046"]["zone_7382aa8473b5427689"]
    composed = _compose_zone_overrides_data(source, bsb_stem="bsb00023110_00046", zone_edits={
        "another": {"action": "delete"},
    })
    assert composed["pages"]["bsb00023110_00046"]["zone_7382aa8473b5427689"] == entry
    assert entry["action"] == "merge_into" and entry["note"]
    stem = "bsb00023110_00112"
    kept, _ = s0.load_annotation_zones(CORPUS / f"{stem}_measure_annotations.xml", stem)
    for zid, override in tracked[stem].items():
        zone = next(z for z in kept if z["zone_id"] == zid)
        assert all(zone[key] == override[key] for key in ("ulx", "uly", "lrx", "lry"))


def test_tracked_alignment_overrides_are_ready_and_structural_overrides_validate(tmp_path):
    tracked = s0.load_alignment_overrides()
    pages = [70, 74, 84, 88, 94, 112, 122, 127, 167, 190, 215, 243]
    structural = {122: "23", 127: "31", 190: "11", 243: "23"}
    assert len(tracked) == len(pages)
    manifest = s0.run_stage0_on_pages(pages, out_dir=tmp_path / "stage0", render_crops=False, run_gate=False)
    for rec in manifest["pages"]:
        number = rec["bsb_image_number"]
        assert rec["stage2_ready"] is True
        if number in structural:
            assert rec["alignment_status"] == "aligned_exact"
            assert tracked[rec["bsb_stem"]]["drop_scoredefs_before"] == [structural[number]]
            assert set(tracked[rec["bsb_stem"]]) == {"drop_scoredefs_before", "note"}
        else:
            assert rec["alignment_status"] == "aligned_override"
        if number in structural or number == 112:
            sec = ET.parse(rec["stage0_mei"]).find(f".//{MEI}section")
            before = set()
            next_measure = None
            for el in reversed(list(sec)):
                if el.tag == f"{MEI}measure":
                    next_measure = el.get("n")
                if el.tag == f"{MEI}scoreDef":
                    before.add(next_measure)
            forbidden = {structural[number]} if number in structural else {"16", "31"}
            assert not before & forbidden

    path = tmp_path / "override.json"
    for entry in ({"typo": 1}, {"drop_raw_measures": []}, {"zone_alignments": []}):
        path.write_text(json.dumps({"scan": entry}), encoding="utf-8")
        with pytest.raises(ValueError):
            s0.load_alignment_overrides(path)
    stem = "bsb00023110_00122"
    for entry in ({"drop_scoredefs_before": ["999"]}, {"opening_clefs": {"999": "C3"}},
                  {"opening_clefs": {"1": "X7"}}):
        with pytest.raises(ValueError):
            s0.run_stage0_on_pages([122], out_dir=tmp_path / "bad", render_crops=False, run_gate=False,
                                  alignment_overrides={stem: entry})


@pytest.mark.parametrize(("mutation", "reason"), [
    ("cyclic", "exact_system_break_mismatch"),
    ("reverse", "exact_closing_barline_misaligned"),
    ("closing", "exact_closing_barline_misaligned"),
    ("empty", "exact_high_empty_measure_fraction"),
    ("width", "exact_width_density_mismatch"),
    ("phantom", "exact_beaten_by_dp"),
])
def test_exact_alignment_content_controls(mutation, reason):
    widths = [[480, 480, 480] for _ in range(4)]
    if mutation == "phantom":
        widths[0][-1] = 200
    root, sec, zones = _make_score(widths)
    measures = sec.findall(f"{MEI}measure")
    measures[-1].set("right", "end")
    if mutation == "phantom":
        for i in (5, 8):
            measures[i].set("right", "dbl")
        sec.insert(list(sec).index(measures[3]), ET.Element(f"{MEI}scoreDef"))
    normalize_facsimile(root, _annotation(zones), zones, "bsb00023110_00033", 33)
    assert align_page(root, sec, zones).status == "aligned_exact"
    links = [m.get("facs") for m in measures]
    if mutation == "cyclic":
        sec[:] = list(sec)[-1:] + list(sec)[:-1]
    elif mutation == "reverse":
        rev = iter(reversed(measures))
        sec[:] = [next(rev) if el.tag == f"{MEI}measure" else el for el in sec]
    elif mutation == "closing":
        measures[1].set("right", "dbl")
    elif mutation == "empty":
        for m in measures[:5]:
            m.find(f".//{MEI}layer").clear()
    elif mutation == "width":
        for row in zones:
            row[1]["width"] = 80
    else:
        # A short last bar is missing and a later detection creates an empty extra bar.
        sec.remove(measures[2])
        phantom = ET.Element(f"{MEI}measure", {XML_ID: "phantom", "n": "0"})
        sec.insert(list(sec).index(measures[10]), phantom)
    for m, link in zip(sec.findall(f"{MEI}measure"), links):
        m.set("facs", link)
    result = align_page(root, sec, zones)
    assert result.status != "aligned_exact"
    assert reason in result.reasons
    if mutation in {"closing", "reverse"}:
        assert result.status == "needs_review"


def test_band_one_exact_corpus_keeps_165_exact_alignments_and_detects_cyclic_shifts():
    checked = caught = rev_caught = 0
    for path in sorted(CORPUS.glob("*_facs_zones.mei")):
        stem = path.name.removesuffix("_facs_zones.mei")
        ann = path.with_name(f"{stem}_measure_annotations.xml")
        if not ann.is_file():
            continue
        zones, _ = s0.load_annotation_zones(ann, stem)
        systems, _ = s0.cluster_zones_into_systems(zones)
        root = ET.parse(path).getroot()
        sec = root.find(f".//{MEI}section")
        expected = [f"#{z['zone_id']}" for system in systems for z in system]
        if expected and [m.get("facs") for m in sec.findall(f"{MEI}measure")] == expected:
            assert align_page(root, sec, systems).status == "aligned_exact", stem
            checked += 1
            # Cyclic +1 shift
            r_rot = ET.parse(path).getroot()
            s_rot = r_rot.find(f".//{MEI}section")
            m_rot = s_rot.findall(f"{MEI}measure")
            rotated = iter(m_rot[-1:] + m_rot[:-1])
            s_rot[:] = [next(rotated) if node.tag == f"{MEI}measure" else node for node in s_rot]
            for measure, facs in zip(s_rot.findall(f"{MEI}measure"), expected):
                measure.set("facs", facs)
            caught += align_page(r_rot, s_rot, systems).status != "aligned_exact"
            # Reverse measure order (continuation-page hole regression)
            r_rev = ET.parse(path).getroot()
            s_rev = r_rev.find(f".//{MEI}section")
            m_rev = s_rev.findall(f"{MEI}measure")
            rev_iter = iter(reversed(m_rev))
            s_rev[:] = [next(rev_iter) if node.tag == f"{MEI}measure" else node for node in s_rev]
            for measure, facs in zip(s_rev.findall(f"{MEI}measure"), expected):
                measure.set("facs", facs)
            al_rev = align_page(r_rev, s_rev, systems)
            rev_caught += al_rev.status != "aligned_exact"
            if stem == "bsb00023110_00033":
                assert al_rev.status == "needs_review"
                assert "exact_width_density_reversed" in al_rev.reasons
    assert checked == 165
    assert caught >= 155
    assert rev_caught >= 155


def test_stage3_visual_audit_build_slices_uses_edition_page_offset(tmp_path):
    """Band 2 edition.toml page_offset governs Stage 3 slice printed pages and unit recovery."""
    import ast
    import math
    import re as re_mod

    src = (ROOT / "scripts/workflows/stage3_visual_audit.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="stage3_visual_audit.py")
    fn_nodes = {
        node.name: node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in {"parse_system_numbers", "build_slices"}
    }
    assert set(fn_nodes) == {"parse_system_numbers", "build_slices"}
    fn_src = "\n\n".join(ast.get_source_segment(src, fn_nodes[name]) or "" for name in ("parse_system_numbers", "build_slices"))

    b2 = tmp_path / "band2"
    stage3_dir = b2 / "validation/runs/w1/stage3"
    stage3_dir.mkdir(parents=True)
    (b2 / "edition.toml").write_text(
        'schema_version = 1\n[source]\nscan_prefix = "bsb99988877"\npage_digits = 5\npage_offset = 10\n',
        encoding="utf-8",
    )
    (stage3_dir / "stage3_audit_packet_00015.md").write_text(
        "# Blind Stage 3 Visual Audit Packet — bsb99988877_00015 (p. 5, 2 systems, 6 measures)\n\n"
        "## System 1 (3 measures)\n\n## System 2 (3 measures)\n",
        encoding="utf-8",
    )
    (stage3_dir / "stage3_audit_packet_unit_a.md").write_text(
        "# Blind Stage 3 Visual Audit Packet — unit_a (p. 5, 2 systems, 6 measures)\n\n"
        "## System 1 (3 measures)\n\n## System 2 (3 measures)\n",
        encoding="utf-8",
    )
    cfg = load_edition_config(b2)
    ns = {
        "re": re_mod, "math": math, "EDITION_CONFIG": cfg, "STAGE3_DIR": stage3_dir,
        "EXPLICIT_SLICES": [{"page": 15, "systems": [1, 2]}], "UNITS": [], "PAGES": [],
    }
    exec(compile(fn_src, "stage3_visual_audit.py", "exec"), ns)
    explicit = ns["build_slices"]()
    assert explicit == [{"page": 15, "unit": None, "printed_page": 5, "systems": [1, 2], "label": "p.5 Sys 1-2"}]

    ns.update(EXPLICIT_SLICES=[], UNITS=["unit_a"], PAGES=[])
    unit_slices = ns["build_slices"]()
    assert unit_slices == [{"page": 15, "unit": "unit_a", "printed_page": 5, "systems": [1, 2], "label": "unit_a Sys 1-2"}]

    ns.update(EXPLICIT_SLICES=[], UNITS=[], PAGES=[15])
    page_slices = ns["build_slices"]()
    assert page_slices == [{"page": 15, "printed_page": 5, "systems": [1, 2], "label": "p.5 Sys 1-2"}]


def test_audit_hardening_overrides_malformed_tuplet_and_band1_prompts():
    from ai_editorial_loop import notehead_geometry as ng
    from ai_editorial_loop import stage2_workflow_common as s2c
    from ai_editorial_loop import stage3_adjudication_common as s3c

    # Band 1 prompts stay byte-faithful with zero unresolved template tokens.
    expected_hdr = "Samuel Scheidt's Tabulatura Nova (DdT Vol. 1, ed. Max Seiffert, 1892, BSB bsb00023110)"
    for prompt in (s2c.STANDING_INSTRUCTIONS, s3c.ADJUDICATOR_INSTRUCTIONS, s3c.BLIND_ADJUDICATOR_INSTRUCTIONS):
        assert expected_hdr in prompt
        assert "@COMPOSER@" not in prompt and "{source_label}" not in prompt

    # Non-boolean flags, non-string notes, and blank drop_scoredefs_before entries fail loudly.
    for bad in (
        {"drop_leading_scoredefs": "false"},
        {"allow_drop_closing_barlines": 1},
        {"drop_scoredefs_before": ["  "]},
        {"note": 123},
    ):
        with pytest.raises(ValueError):
            s0._validate_alignment_entry("bsb00023110_00122", bad)

    # Malformed OMR tuplet attributes must not crash page ruler clef planning.
    bad_tuplet_xml = (
        '<mei xmlns="http://www.music-encoding.org/ns/mei">'
        "<music><body><mdiv><score>"
        '<scoreDef><staffGrp><staffDef n="1" lines="5" clef.shape="G" clef.line="2"/></staffGrp></scoreDef>'
        '<section><measure xml:id="m_bad_tup" n="1"><staff n="1"><layer n="1">'
        '<tuplet num="bad" numbase="0"><note xml:id="n1" pname="c" oct="4" dur="4"/></tuplet>'
        '<clef xml:id="c1" shape="C" line="3"/><note xml:id="n2" pname="d" oct="4" dur="4"/>'
        "</layer></staff></measure></section>"
        "</score></mdiv></body></music></mei>"
    )
    clefs, mixed, entering = ng.plan_measure_ruler_clefs(ET.fromstring(bad_tuplet_xml), "m_bad_tup")
    assert entering == {"1": "G2"}
    assert clefs[1] == ("G", 2)
    assert mixed == [1]
