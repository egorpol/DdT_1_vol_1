"""Track A2 regressions against the published Band 1 files and local autosave."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import apply_verification_packet as applier
import build_verification_packet as builder
import review_server
from ai_editorial_loop import notehead_geometry as ng, patch_ops
from ai_editorial_loop.dsl import MEI, XML_ID
from test_notehead_geometry import _make_synthetic_page
from test_review_server_and_bundle import http_requests
from validation import rules

AUDIT = ROOT / "validation/runs/band1_position_audit.json"
OPUS = ROOT / "process_reviews/reviews/opus_5_6_max_review.md"
MANIFEST = json.loads((ROOT / "validation/works.json").read_text())
PROFILE = json.loads((ROOT / "validation/profile.json").read_text())
PRE_REMEDIATION_COMMIT = "da0e0df"
PRINT_CLAIMS = {
    "ann_part1_14_canon_09_2", "ann_part1_14_canon_11_2", "annot_p91_m27_breve_pitch",
    "annot_p91_m32_breve_pitch", "annot_p143_m31_clef_slip", "annot_p178_m35_octave",
    "annot_p186_m4_third_low",
}
SAMPLE_PRINT_CLAIM_TEXT = (
    "Final measure holds a diplomatic longa (dur='long', 16 quarters) in 4/2 cut time (metcon='false'). "
    "The 1892 DdT longa punches on Staves 1–2 sit slightly misaligned vertically."
)


@pytest.fixture(scope="module")
def pre_remediation_root(tmp_path_factory):
    """Materialize the pre-remediation Band 1 baseline (da0e0df) for packet/applier regressions."""
    check = subprocess.run(
        ["git", "cat-file", "-e", f"{PRE_REMEDIATION_COMMIT}^{{commit}}"],
        cwd=ROOT, capture_output=True,
    )
    if check.returncode != 0:
        pytest.skip(f"Pre-remediation commit {PRE_REMEDIATION_COMMIT} is not available in git history")
    archive = subprocess.run(
        [
            "git", "archive", "--format=tar", PRE_REMEDIATION_COMMIT,
            "validation/works.json", "validation/editorial-works.json", "validation/profile.json",
            PROFILE["schema"], "README.md", "CHANGELOG.md", "01_scheidt_tabulatura_nova_final",
        ],
        cwd=ROOT, check=True, capture_output=True,
    )
    out = tmp_path_factory.mktemp("pre_a2_corpus")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tf:
        tf.extractall(out, filter="data")
    return out


def element(root, xid):
    return next(e for e in root.iter() if e.get(XML_ID) == xid)


def print_rows(work, root=ROOT, profile=PROFILE, mode="review", manifest=MANIFEST):
    return [row for row in rules.edition_rows(work, root_dir=root, profile=profile, manifest=manifest, mode=mode)
            if row["check"] == "ddt.print_claim_evidence"]


def test_print_claim_guard_on_every_band1_encoding_note(pre_remediation_root):
    assert len(MANIFEST["works"]) == 57
    # Remediated live Band 1 corpus: strict guard active, 0 unverified print claims.
    assert PROFILE["reject_unverified_print_claims_on_review"] is True
    live_count = sum(len(ET.parse(ROOT / w["file"]).findall(
        f".//{MEI}music//{MEI}annot[@type='editorial'][@label='encoding-note']")) for w in MANIFEST["works"])
    assert live_count == 67
    assert [row for work in MANIFEST["works"] for row in print_rows(work)] == []
    assert [row for work in MANIFEST["works"] for row in print_rows(work, mode="release")] == []

    # Pre-remediation baseline (da0e0df): 74 encoding notes -> exact 7/7 hits, 0/67 FPs.
    pre_manifest = json.loads((pre_remediation_root / "validation/works.json").read_text())
    pre_profile = json.loads((pre_remediation_root / "validation/profile.json").read_text())
    pre_count = sum(len(ET.parse(pre_remediation_root / w["file"]).findall(
        f".//{MEI}music//{MEI}annot[@type='editorial'][@label='encoding-note']")) for w in pre_manifest["works"])
    assert pre_count == 74
    hits = [
        row for work in pre_manifest["works"]
        for row in print_rows(work, root=pre_remediation_root, profile=pre_profile, manifest=pre_manifest)
    ]
    assert len(hits) == 7
    assert {row["xml_id"] for row in hits} == PRINT_CLAIMS
    assert {row["severity"] for row in hits} == {"warning"}


def test_band1_live_remediation_ledger_and_invariants():
    ledger = json.loads((ROOT / "validation/remediation/band1_a2_ops.json").read_text())
    positions = json.loads((ROOT / "validation/remediation/band1_position_decisions.json").read_text())
    assert len(ledger["works"]) == 31
    assert sum(len(w["ops"]) for w in ledger["works"]) == 183
    assert sum(len(w["decisions_applied"]) for w in ledger["works"]) == 92
    assert len(positions["decisions"]) == 92
    assert Counter(d["decision"] for d in positions["decisions"]) == {
        "corrected": 82,
        "dismissed_false_alarm": 10,
    }
    spotcheck_verdict = json.loads((ROOT / "validation/remediation/clean991_spotcheck_verdict.json").read_text())
    assert spotcheck_verdict["passed"] is True
    assert spotcheck_verdict["total"] == 120
    assert spotcheck_verdict["discrepancies"] == 0
    for row in ledger["works"]:
        digest = hashlib.sha256((ROOT / row["mei_file"]).read_bytes()).hexdigest()
        assert row["sha256_after"] == digest, f"Live MEI drifted from ledger sha256_after: {row['work_key']}"
    for name in ("works", "editorial-works"):
        manifest = json.loads((ROOT / f"validation/{name}.json").read_text())
        for work in manifest["works"]:
            if work["key"] in applier.REOPEN:
                assert work["editorial_status"] == applier.REOPENED_STATUS
                assert not {"review", "page_reviews"} & work.keys()
    reopened = (ROOT / next(w["file"] for w in MANIFEST["works"] if w["key"] == applier.REOPEN_103)).read_text()
    assert "0 issues, 0 XML edits" not in reopened
    assert applier.REOPENED_NOTE in reopened
    changelog = (ROOT / "CHANGELOG.md").read_text()
    assert all(claim not in changelog for _, claim in applier.CHANGELOG_CLAIMS.values())
    assert applier.CHANGELOG_BULLET in changelog


def test_print_claim_guard_responsibility_hash_thresholds(tmp_path):
    work = next(w for w in MANIFEST["works"] if w["catalogue"] == "SSWV 123")
    target = tmp_path / work["file"]
    target.parent.mkdir()
    mei = ET.parse(ROOT / work["file"]).getroot()
    aid = "ann_part1_14_canon_09_2"
    annot = element(mei, aid)
    annot.text = SAMPLE_PRINT_CLAIM_TEXT
    annot.set("resp", "#resp.ai_loop")
    raw = ET.tostring(mei, encoding="utf-8", xml_declaration=True)
    target.write_bytes(raw)
    warn_profile = {**PROFILE, "reject_unverified_print_claims_on_review": False}
    assert print_rows(work, tmp_path, warn_profile, mode="review")[0]["severity"] == "warning"
    assert print_rows(work, tmp_path, warn_profile, mode="release")[0]["severity"] == "error"
    assert print_rows(work, tmp_path, {**PROFILE, "reject_unverified_print_claims_on_review": True})[0]["severity"] == "error"
    digest = hashlib.sha256(raw).hexdigest()
    human = {"reviewer": "Human", "date": "2020-01-01", "input_sha256": digest}
    assert not print_rows({**work, "annotation_reviews": {aid: human}}, tmp_path, warn_profile)
    assert print_rows({**work, "annotation_reviews": {aid: {**human, "input_sha256": "stale"}}}, tmp_path, warn_profile)
    ev = {"input_sha256": digest, "verified": True, "measured_position": 4.0}
    assert not print_rows({**work, "annotation_optical_evidence": {aid: ev}}, tmp_path, warn_profile)
    for bad in (True, "4.0", float("nan"), float("inf"), None):
        assert print_rows({**work, "annotation_optical_evidence": {aid: {**ev, "measured_position": bad}}}, tmp_path, warn_profile)
    mei = ET.fromstring(raw)
    for resp, expected in (("#resp.camat", True), ("#missing", True), ("#resp.ai_loop #resp.editor", False)):
        element(mei, aid).set("resp", resp)
        target.write_bytes(ET.tostring(mei))
        assert bool(print_rows(work, tmp_path, warn_profile)) is expected


@pytest.mark.parametrize("saying", [
    "The 1892 breve is engraved too high.",
    "The longa sits slightly low.",
    "The print misaligned the notes vertically. The notes are misaligned vertically.",
    "The bass was printed a diatonic step higher than expected.",
    "The printed part has a clef-position slip.",
    "The note is engraved in space 2 rather than on line 3.",
    "The note is printed on pitch C3 instead of D3.",
    "one line lower than intended",
    "Misprint in DdT 1892: the d4 should read e4",
    "printed an octave below",
    "sits a step below",
    "The print shows a4 where counterpoint requires b4",
    "engraved high",
    "engraved low",
    "Pitch error in the 1892 print",
])
def test_print_claim_detection_examples(saying):
    root = ET.fromstring(f'<mei xmlns="{MEI[1:-1]}"><music><annot type="editorial" label="encoding-note">'
                         f'{saying}</annot></music></mei>')
    assert len(list(rules.unverified_print_claims(root, {}, ""))) == 1


@pytest.mark.parametrize("saying", [
    "half-rest sits slightly high",
    "Inverted whole-rest hangs too low",
    "sitting half-rest punch on the ledger line",
    "half-rest is printed one line lower than intended",
])
def test_rest_placement_does_not_make_a_pitch_claim(saying):
    root = ET.fromstring(f'<mei xmlns="{MEI[1:-1]}"><music><annot type="editorial" label="encoding-note">'
                         f'{saying}</annot></music></mei>')
    assert not list(rules.unverified_print_claims(root, {}, ""))
    annotation = root.find(f".//{MEI}annot")
    annotation.text += ", while the print shows a4 where counterpoint requires b4."
    assert list(rules.unverified_print_claims(root, {}, "")) == [annotation]


def test_annotation_ops_normalize_fields_and_rollback():
    work = next(w for w in MANIFEST["works"] if w["catalogue"] == "SSWV 123")
    root = ET.parse(ROOT / work["file"]).getroot()
    aid = "ann_part1_14_canon_09_2"
    annot = element(root, aid)
    annot.set("source", "#src.ddt1892")
    ET.SubElement(annot, f"{MEI}rend").text = "Old markup"
    old = ET.tostring(root)
    op = dict(op="update_editorial_annot", annot_id=aid, text=" Diplomatic longa. ",
              plist=["bar", "#note"], source=None, resp=" #resp.editor ", label="encoding-note")
    updated, log = patch_ops.apply_patch_ops(root, [op])
    new_annot = element(updated, aid)
    assert log[0] == {**op, "text": "Diplomatic longa.", "plist": "#bar #note", "resp": "#resp.editor"}
    assert new_annot.text == "Diplomatic longa." and len(new_annot) == 0
    assert "source" not in new_annot.attrib
    deleted, log = patch_ops.apply_patch_ops(updated, [{"op": "remove_editorial_annot", "annot_id": aid}])
    assert log == [{"op": "remove_editorial_annot", "annot_id": aid}]
    assert not any(a.get(XML_ID) == aid for a in deleted.iter(f"{MEI}annot"))
    for bad in ({"text": ""}, {"plist": []}, {"label": ""}, {"resp": "#src.ddt1892"}, {"resp": "resp.editor"}):
        with pytest.raises(patch_ops.PatchError):
            patch_ops.apply_patch_ops(root, [op, {**op, **bad}])
        assert ET.tostring(root) == old
    for invalid in ({"annot_id": "resp.editor"}, {"annot_id": "missing"}, {"annot_id": aid}):
        with pytest.raises(patch_ops.PatchError):
            patch_ops.apply_patch_ops(root, [{"op": "update_editorial_annot", **invalid}])


@pytest.fixture
def two_surface_page(tmp_path, monkeypatch):
    scan, _, path, templates = _make_synthetic_page(tmp_path, tilt_px=2.0)
    root = ET.parse(path).getroot()
    section = root.find(f".//{MEI}section")
    facsimile = root.find(f".//{MEI}facsimile")
    surface = facsimile.find(f"{MEI}surface")
    surface2 = copy.deepcopy(surface)
    surface2.set(XML_ID, "surf2")
    for zone in surface2.iter(f"{MEI}zone"):
        zone.set(XML_ID, "p2_" + zone.get(XML_ID))
    facsimile.append(surface2)
    original_bars = list(section.findall(f"{MEI}measure"))
    ET.SubElement(section, f"{MEI}pb", {"facs": "#surf2", "n": "2"})
    for bar in original_bars:
        new_bar = copy.deepcopy(bar)
        for node in new_bar.iter():
            if node.get(XML_ID):
                node.set(XML_ID, "p2_" + node.get(XML_ID))
        new_bar.set("n", str(int(bar.get("n")) + 2))
        new_bar.set("facs", "#p2_" + bar.get("facs")[1:])
        section.append(new_bar)
    real_load = ng.load_page_for_mei
    loaded = []

    def load(mei, *, surface_index=1, **kwargs):
        loaded.append(surface_index)
        kwargs["scan_path"] = scan
        return real_load(mei, surface_index=surface_index, templates=templates, **kwargs)

    monkeypatch.setattr(ng, "load_page_for_mei", load)
    return root, path, loaded


def test_second_surface_gate_only_loads_edited_page_and_holds_bad_bar(tmp_path, two_surface_page):
    root, path, loaded = two_surface_page
    element(root, "p2_n7").set("pname", "f")
    path.write_text(patch_ops.serialize_mei_with_pis(root))
    out = tmp_path / "out.mei"
    result = patch_ops.apply_patch_file(path, [
        {"op": "set_pitch", "note_id": "p2_n1", "pname": "e", "oct": 4},
        {"op": "set_pitch", "note_id": "p2_n7", "pname": "d", "oct": 3},
    ], mei_out=out, position_gate=True, strip_ppq=False, regen_accid_ges=False)
    assert loaded == [2]
    assert result["ops_applied"] == 1
    gate = result["position_gate"]
    assert gate["held_measure_ids"] == ["p2_m1"]
    assert set(gate["changed_measure_ids"]) == {"p2_m1", "p2_m2"}
    assert {d["surface_index"] for d in gate["details"]} == {2}
    assert json.loads((tmp_path / "position_holds.json").read_text())["holds"][0]["measure_id"] == "p2_m1"
    result_root = ET.parse(out).getroot()
    assert element(result_root, "p2_n1").get("pname") == "g"
    assert element(result_root, "p2_n7").get("pname") == "d"


@pytest.mark.parametrize("reset_clef", [False, True])
def test_second_surface_clef_edits_gate_downstream_bars_until_reset(tmp_path, two_surface_page, reset_clef):
    root, path, loaded = two_surface_page
    mid = element(root, "p2_m1")
    mid.set("facs", "#p2_z1 #z1")
    assert patch_ops.measure_surface_indices(root)["p2_m1"] == 2
    if reset_clef:
        section = root.find(f".//{MEI}section")
        score_def = ET.fromstring(f'<scoreDef xmlns="{MEI[1:-1]}"><staffGrp>'
                                 '<staffDef n="1" clef.shape="G" clef.line="2"/></staffGrp></scoreDef>')
        section.insert(list(section).index(element(root, "p2_m2")), score_def)
    path.write_text(patch_ops.serialize_mei_with_pis(root))
    out = tmp_path / "clef.mei"
    result = patch_ops.apply_patch_file(
        path, [{"op": "set_clef", "measure_id": "p2_m1", "staff_n": "1", "shape": "F",
                "line": "4", "after_id": "p2_n1"}],
        mei_out=out, position_gate=True, strip_ppq=False, regen_accid_ges=False,
    )
    expected = {"p2_m1"} if reset_clef else {"p2_m1", "p2_m2"}
    gate = result["position_gate"]
    assert loaded == [2]
    assert set(gate["changed_measure_ids"]) == set(gate["held_measure_ids"]) == expected
    assert all(detail["shifted_note_count"] > 0 for detail in gate["details"])
    assert result["ops_applied"] == 0
    assert element(ET.parse(out).getroot(), "p2_m1").find(f".//{MEI}clef") is None


def test_multi_surface_gate_rejects_shared_zones(tmp_path, two_surface_page):
    root, path, loaded = two_surface_page
    path.write_text(patch_ops.serialize_mei_with_pis(root))
    out = tmp_path / "out.mei"
    with pytest.raises(patch_ops.PatchError, match="position_zones"):
        patch_ops.apply_patch_file(path, [], mei_out=out, position_gate=True, position_zones=[])
    assert not out.exists() and not loaded


def test_packet_api_path_origin_json_and_atomic_upserts(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    runs = root / "validation/runs"
    runs.mkdir(parents=True)
    (runs / "escape").symlink_to(tmp_path, target_is_directory=True)
    (runs / "file_escape").mkdir()
    (runs / "file_escape/decisions.json").symlink_to(tmp_path / "outside.json")
    route = "/api/packet-state?packet=band1_a2"
    state_path = runs / "band1_a2/decisions.json"
    with http_requests(root, runs / "local_review_state.json") as (request, port):
        local = {"Origin": f"http://127.0.0.1:{port}"}
        assert request("GET", route) == (200, {"ok": True, "server": True, "packet": "band1_a2",
                                              "state_file": str(state_path), "decisions": {}})
        assert not state_path.exists()
        for query in ("", "packet=", "packet=a&packet=", "packet=..", "packet=a%2Fb", "packet=a%5Cb",
                      "packet=-bad", "packet=" + "a" * 65, "packet=escape", "packet=file_escape"):
            assert request("GET", "/api/packet-state?" + query)[0] == 400
        for headers in ({}, {"Origin": "https://evil.example"}, {"Origin": f"http://localhost:{port + 1}"}):
            assert request("POST", route, body={"decisions": {}}, headers=headers)[0] == 403
        for raw in (b'{"decisions":{"a":{"score":NaN}}}', b'{"decisions":{"a":{"score":Infinity}}}',
                    b'{"decisions":{"a":{"score":1e999}}}', b'{"decisions":[]}', b'[]', b'{"item_id":"a","decision":[]}', b'{'):
            assert request("POST", route, raw=raw, headers=local)[0] == 400
        assert request("POST", route, headers={**local, "Content-Length": str(review_server.MAX_BODY_BYTES + 1)})[0] == 413
        initial = {"initial": {"status": "deferred", "human_note": "Vérifié"}}
        assert request("POST", route, body={"decisions": initial}, headers=local)[1]["decision_count"] == 1

        def upsert(i):
            return request("POST", route, body={"item_id": f"bar{i}", "decision": {"status": "deferred"}}, headers=local)[0]

        with ThreadPoolExecutor(max_workers=5) as pool:
            assert list(pool.map(upsert, range(16))) == [200] * 16
        assert len(request("GET", route)[1]["decisions"]) == 17
        before = state_path.read_bytes()
        replace = review_server.os.replace

        def fail(src, dst):
            if dst == state_path:
                raise OSError("simulated atomic write failure")
            return replace(src, dst)

        monkeypatch.setattr(review_server.os, "replace", fail)
        assert request("POST", route, body={"decisions": {}}, headers=local)[0] == 500
        assert state_path.read_bytes() == before
        assert not list(state_path.parent.glob(".decisions-*"))


@pytest.fixture(scope="module")
def packet(tmp_path_factory, pre_remediation_root):
    if not AUDIT.is_file() or not OPUS.is_file():
        pytest.skip("Linked Band 1 position audit and Opus review are required")
    out = tmp_path_factory.mktemp("a2") / "band1_a2_verification"
    data = builder.build_packet(AUDIT, OPUS, out, root=pre_remediation_root, render_assets=False)
    return out / "packet.json", data


def pick(data, cat, n):
    return next(item for item in data["items"] if item["catalogue"] == f"SSWV {cat}" and item["measure_n"] == str(n))


def test_packet_complete_and_deterministic_data_contract(packet):
    path, data = packet
    items = data["items"]
    assert len({i["item_id"] for i in items}) == 238
    assert Counter(i["category"] for i in items) == {"opus_79": 79, "opus_107_m181": 1, "false_annot_only": 2, "cv_extra": 156}
    assert sum(i["in_corrected_work"] and i["priority"] for i in items) == 6
    assert sum(i["has_target_annot"] for i in items) == 9
    assert sum(i["cv_flagged"] and i["category"] == "opus_79" for i in items) == 77
    extras = [i for i in items if i["category"] == "cv_extra"]
    assert all(not i["proposed_note_edits"] for i in extras)
    assert all(i["cv_result"]["flagged_notes"] and all(
        "score" in note and "best_pitch_label" in note for note in i["cv_result"]["flagged_notes"]) for i in extras)
    assert any(note["best_pitch_label"] for i in extras for note in i["cv_result"]["flagged_notes"])
    assert {e["note_id"] for i in items if i["priority"] for e in i["proposed_note_edits"] if e["written_accid"]} == {
        "t1w34eu0_s2_l1_n1", "w9aijz0_s2_l1_n6", "rg2twkr_s2_l1_n7"}
    assert pick(data, 102, 241)["proposed_note_edits"][0]["proposed_pname"] == "g"
    assert pick(data, 107, 181)["proposed_layer_dsl"][0]["dsl"] == "g3:4:up d3:4:up c3:2:up"
    assert len(pick(data, 156, 118)["proposed_measure_dsl"]["2"]) == 2
    assert pick(data, 156, 201)["proposed_layer_dsl"][0]["dsl"] == "f#3:breve"
    assert pick(data, 125, 17)["proposed_note_edits"][0]["tied_in"]
    assert len(pick(data, 137, 76)["proposed_note_edits"]) == 9
    assert pick(data, 137, 76)["key_sig"] == {"sig": "0"}
    assert pick(data, 137, 76)["active_clefs"]["entering"]["2"]["shape"] == "C"
    assert pick(data, 137, 76)["active_clefs"]["exiting"]["2"]["shape"] == "F"
    assert pick(data, 145, 35)["key_sig"] == {"sig": "1f"}
    assert '"schema_version": 1' in path.read_text()
    assert (path.parent / "index.html").stat().st_size


def test_verovio_slices_preserve_scoped_staff_styles_and_render_work_once(tmp_path, packet, pre_remediation_root, monkeypatch):
    _, data = packet
    bars = [pick(data, 137, n) for n in (73, 76)]
    (tmp_path / "svgs").mkdir()
    render = builder.render_mei_to_svg_pages
    calls = []

    def counted(path):
        calls.append(path)
        return render(path)

    monkeypatch.setattr(builder, "render_mei_to_svg_pages", counted)
    work = pre_remediation_root / bars[0]["mei_file"]
    builder._svg_assets(work, bars, tmp_path)
    assert calls == [work]
    for bar in bars:
        svg = ET.parse(tmp_path / bar["assets"]["verovio_svg"]).getroot()
        svg_ns = builder.SVG
        assert svg.get("id") and f"#{svg.get('id')} g." in svg.findtext(f"{svg_ns}style")
        systems = svg.findall(f".//{svg_ns}g[@class='system']")
        assert len(systems) == 1
        assert systems[0].find(f".//{svg_ns}g[@id='{bar['measure_id']}']") is not None
        assert svg.find(f"{svg_ns}rect[@data-measure='{bar['measure_id']}']") is not None


def corpus_copy(tmp_path, source_root, *, cats=None):
    source_manifest = json.loads((source_root / "validation/works.json").read_text())
    for filename in ("validation/works.json", "validation/editorial-works.json", "validation/profile.json",
                     PROFILE["schema"], "README.md", "CHANGELOG.md"):
        target = tmp_path / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_root / filename, target)
    for work in source_manifest["works"]:
        if cats is None or int(work["catalogue"].split()[1]) in cats:
            target = tmp_path / work["file"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_root / work["file"], target)


def save_decisions(tmp_path, data, selected):
    path = tmp_path / "decisions.json"
    path.write_text(json.dumps({"schema_version": 1, "packet": data["packet"],
                                "decisions": {item["item_id"]: decision for item, decision in selected}}))
    return path


CONFIRMED = {"status": "apply_fix", "accidentals_verified": True,
             "human_note": "Compared with the print", "decided_utc": "2026-12-24T11:00:00Z"}


def test_real_works_apply_dry_run_and_publish_with_reopen_and_changelog(tmp_path, packet, pre_remediation_root):
    packet_path, data = packet
    corpus_copy(tmp_path, pre_remediation_root)
    pairs = [(102, 241), (107, 181), (123, 12), (125, 16), (125, 17), (127, 95), (127, 100),
             (137, 76), (137, 163), (145, 35), (147, 74), (156, 118), (156, 201)]
    selected = [(pick(data, cat, bar), CONFIRMED) for cat, bar in pairs]
    decisions_path = save_decisions(tmp_path, data, selected)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    flags = dict(root=tmp_path, reopen_102_103=True, update_changelog=True, strict_print_guard=True,
                 allow_optical_override=True)
    dry = applier.apply_packet(packet_path, decisions_path, dry_run=True, **flags)
    assert dry["ok"], dry["errors"]
    assert dry["annotations"] == 9 and dry["ops"] > 30
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = applier.apply_packet(packet_path, decisions_path, **flags)
    assert result["ok"], result["errors"]
    assert [w["sha256_after"] for w in dry["works"]] == [w["sha256_after"] for w in result["works"]]

    def mei(cat, bar):
        return ET.parse(tmp_path / pick(data, cat, bar)["mei_file"]).getroot()

    first = pick(data, 102, 241)["proposed_note_edits"][0]
    assert element(mei(102, 241), first["note_id"]).get("pname") == "g"
    allemande = mei(137, 76)
    note = element(allemande, "rg2twkr_s2_l1_n7")
    assert (note.get("pname"), applier._written(note)) == ("b", "f")
    assert not {"annot_p143_m31_clef_slip", "annot_p146_m16_dot"} & {a.get(XML_ID) for a in allemande.iter()}
    longa = element(mei(123, 12), "ann_part1_14_canon_09_2")
    assert (longa.text, longa.get("resp")) == (builder.LONGA_TEXT, "#resp.editor")
    final_bars = mei(156, 118)
    m118 = element(final_bars, builder.STRUCTURAL["SSWV 156", "118"])
    assert [len(st.findall(f"{MEI}layer")) for st in m118.findall(f"{MEI}staff")] == [2, 2]
    pairs = {(tie.get("startid"), tie.get("endid")) for tie in final_bars.iter(f"{MEI}tie")}
    assert ("#u1g3xsf_s1_l1_n1", "#" + m118.get(XML_ID) + "_s1_l1_n1") in pairs
    m201 = element(final_bars, "p16o66v")
    layer = m201.find(f"{MEI}staff[@n='2']/{MEI}layer[@n='1']")
    assert [(n.get("pname"), applier._written(n)) for n in layer.iter(f"{MEI}note")] == [("f", "s")]
    m181 = element(mei(107, 181), "b1yaojbb")
    layer = m181.find(f"{MEI}staff[@n='2']/{MEI}layer[@n='1']")
    assert [(n.get("pname"), n.get("dur")) for n in layer.iter(f"{MEI}note")] == [("g", "4"), ("d", "4"), ("c", "2")]
    assert not m181.findall(f".//{MEI}annot[@{XML_ID}='annot_p64_m13_space']")
    assert not applier.tie_pitch_issues(mei(125, 17))

    for name in ("works", "editorial-works"):
        manifest = json.loads((tmp_path / f"validation/{name}.json").read_text())
        for work in manifest["works"]:
            if work["key"] in applier.REOPEN:
                assert work["editorial_status"] == applier.REOPENED_STATUS
                assert not {"review", "page_reviews"} & work.keys()
                assert work["reopened_note"]
        assert "SSWV 102–103 pp. 5–15" not in manifest["scope"]
        assert "SSWV 102–107" in manifest["scope"]
    reopened = (tmp_path / next(w["file"] for w in MANIFEST["works"] if w["key"] == applier.REOPEN_103)).read_text()
    assert "0 issues, 0 XML edits" not in reopened
    assert applier.REOPENED_NOTE in reopened
    readme = (tmp_path / "README.md").read_text()
    assert all(f"`{key}`" in readme for key in applier.REOPEN)
    assert all(applier.REOPENED_STATUS in row for row in readme.splitlines() if any(f"`{key}`" in row for key in applier.REOPEN))
    changelog = (tmp_path / "CHANGELOG.md").read_text()
    assert all(claim not in changelog for _, claim in applier.CHANGELOG_CLAIMS.values())
    assert applier.CHANGELOG_BULLET in changelog
    assert json.loads((tmp_path / "validation/profile.json").read_text())["reject_unverified_print_claims_on_review"] is True

    ledger_path = tmp_path / "validation/remediation/band1_a2_ops.json"
    ledger = json.loads(ledger_path.read_text())
    row = next(w for w in ledger["works"] if w["work_key"] == pick(data, 137, 76)["work_key"])
    assert row["sha256_before"] == hashlib.sha256(before[tmp_path / row["mei_file"]]).hexdigest()
    assert row["sha256_after"] == hashlib.sha256((tmp_path / row["mei_file"]).read_bytes()).hexdigest()
    assert {"op": "remove_editorial_annot", "annot_id": "annot_p143_m31_clef_slip"} in row["ops"]
    assert row["decisions_applied"][pick(data, 137, 76)["item_id"]]["accidentals_verified"] is True
    position_records = ng._load_position_decisions(tmp_path / "validation/remediation/band1_position_decisions.json")
    bar = pick(data, 137, 76)
    assert position_records[bar["bsb_stem"], bar["measure_id"]]["decision"] == "corrected"
    retry = applier.apply_packet(packet_path, decisions_path, allow_optical_override=True, root=tmp_path)
    assert retry["ok"] and retry["ops"] == 0


def test_applier_refuses_unconfirmed_accidentals_and_mismatched_tie(tmp_path, packet, pre_remediation_root):
    packet_path, data = packet
    corpus_copy(tmp_path, pre_remediation_root, cats={125})
    item = pick(data, 125, 17)
    target = tmp_path / item["mei_file"]
    before = target.read_bytes()
    decisions = save_decisions(tmp_path, data, [(item, {**CONFIRMED, "accidentals_verified": False})])
    result = applier.apply_packet(packet_path, decisions, root=tmp_path, dry_run=True)
    assert not result["ok"] and "accidentals_verified=true" in result["errors"][0]
    decisions = save_decisions(tmp_path, data, [(item, CONFIRMED)])
    result = applier.apply_packet(packet_path, decisions, root=tmp_path)
    assert not result["ok"]
    assert all(n in result["errors"][0] for n in ("jxx6owt_s3_l1_n2", "w1j78elc_s3_l1_n1"))
    assert target.read_bytes() == before
    assert not (tmp_path / "validation/remediation").exists()


@pytest.mark.parametrize("kind", ["layer", "measure"])
def test_dsl_replacement_cannot_silently_drop_cross_bar_tie(tmp_path, packet, pre_remediation_root, kind):
    packet_path, data = packet
    corpus_copy(tmp_path, pre_remediation_root, cats={125})
    item = pick(data, 125, 17)
    target = tmp_path / item["mei_file"]
    before = target.read_bytes()
    if kind == "layer":
        replacement = {"custom_layer_dsl": [{"staff_n": "3", "layer_n": "1", "dsl": "e3:long"}]}
    else:
        measure = {**item["editable_dsl"], "3": ["e3:long"]}
        replacement = {"custom_measure_dsl": measure}
    decision = {**CONFIRMED, "status": "apply_custom", **replacement}
    decisions_path = save_decisions(tmp_path, data, [(item, decision)])
    result = applier.apply_packet(packet_path, decisions_path, root=tmp_path, allow_optical_override=True)
    assert not result["ok"]
    assert result["works"][0]["tie_issues"] == ["Dropped cross-bar tie: jxx6owt_s3_l1_n2 -> w1j78elc_s3_l1_n1"]
    assert target.read_bytes() == before
    assert not (tmp_path / "validation/remediation").exists()


def test_cross_bar_tie_guard_allows_rekeyed_note_in_the_same_replaced_voice(packet, pre_remediation_root):
    _, data = packet
    item = pick(data, 125, 17)
    original = ET.parse(pre_remediation_root / item["mei_file"]).getroot()
    rekeyed = copy.deepcopy(original)
    old_id = "w1j78elc_s3_l1_n1"
    element(rekeyed, old_id).set(XML_ID, "recompiled_longa")
    for tie in rekeyed.iter(f"{MEI}tie"):
        if tie.get("endid") == f"#{old_id}":
            tie.set("endid", "#recompiled_longa")
    ops = [{"op": "replace_layer_dsl", "measure_id": item["measure_id"], "staff_n": "3", "layer_n": "1"}]
    assert not applier._dropped_cross_bar_ties(original, rekeyed, ops)
    # A new tie between different pitches cannot stand in for the old link
    # merely because both edited endpoints belong to the same voice.
    before_item = pick(data, 125, 16)
    ops.append({**ops[0], "measure_id": before_item["measure_id"]})
    element(rekeyed, "recompiled_longa").set("pname", "f")
    element(rekeyed, "jxx6owt_s3_l1_n2").set("pname", "f")
    assert applier._dropped_cross_bar_ties(original, rekeyed, ops) == [
        "Dropped cross-bar tie: jxx6owt_s3_l1_n2 -> w1j78elc_s3_l1_n1"
    ]


def test_real_optical_gate_and_accidental_pipeline_agree_in_dry_run_and_apply(tmp_path, packet, pre_remediation_root):
    packet_path, data = packet
    corpus_copy(tmp_path, pre_remediation_root, cats={102, 156})
    good, held = pick(data, 102, 241), pick(data, 156, 147)
    assert (good["surface_index"], held["surface_index"], held["measure_id"]) == (6, 4, "n140c836")
    scan_dir = ROOT / "01_scheidt_tabulatura_nova_bsb00023110/img"
    if not all((scan_dir / f"{item['bsb_stem']}.jpg").is_file() for item in (good, held)):
        pytest.skip("Linked BSB scans are required for unstubbed optical verification")

    def snapshot():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    decisions_path = save_decisions(tmp_path, data, [(good, CONFIRMED), (held, CONFIRMED)])
    original = snapshot()
    for dry_run in (True, False):
        result = applier.apply_packet(packet_path, decisions_path, root=tmp_path, dry_run=dry_run,
                                      allow_optical_override=False)
        assert not result["ok"] and "Optical gate held n140c836" in result["errors"][0]
        won, blocked = result["works"]
        assert won["position_gate"]["decision"] == "accept"
        assert won["position_gate"]["details"][0]["surface_index"] == 6
        assert blocked["position_gate"]["held_measure_ids"] == ["n140c836"]
        assert blocked["position_gate"]["details"][0]["surface_index"] == 4
        assert snapshot() == original

    decisions_path = save_decisions(tmp_path, data, [(good, CONFIRMED), (held, {**CONFIRMED, "optical_override": True})])
    original = snapshot()
    dry = applier.apply_packet(packet_path, decisions_path, root=tmp_path, dry_run=True, allow_optical_override=False)
    assert dry["ok"], dry["errors"]
    assert snapshot() == original
    applied = applier.apply_packet(packet_path, decisions_path, root=tmp_path, allow_optical_override=False)
    assert applied["ok"], applied["errors"]
    for preview, published in zip(dry["works"], applied["works"]):
        output = (tmp_path / published["mei_file"]).read_bytes()
        assert preview["sha256_after"] == published["sha256_after"] == hashlib.sha256(output).hexdigest()
        assert published["sha256_before"] != published["sha256_after"]


@pytest.mark.parametrize(("initial", "expected"), [(1, "0"), (2, "1"), (3, "2")])
def test_changelog_annotation_count_inflection(initial, expected):
    aid = "annot_p178_m35_octave"
    filename, claim = applier.CHANGELOG_CLAIMS[aid]
    original = f"### Changed\n\n- `{filename}`{claim}; `{initial}` `encoding-note` annotations.\n"
    revised = applier._changelog_update(original.encode(), {aid}).decode().splitlines()[-1]
    suffix = "annotation" if expected == "1" else "annotations"
    assert revised == f"- `{filename}`; `{expected}` `encoding-note` {suffix}."


def test_applier_optical_hold_requires_override_for_that_measure(tmp_path, packet, pre_remediation_root, monkeypatch):
    packet_path, data = packet
    corpus_copy(tmp_path, pre_remediation_root, cats={102})
    item = pick(data, 102, 241)
    target = tmp_path / item["mei_file"]
    original = target.read_bytes()
    decisions_path = save_decisions(tmp_path, data, [(item, CONFIRMED)])
    monkeypatch.setattr(ng, "load_page_for_mei", lambda *_args, **_kw: None)
    held = applier.apply_packet(packet_path, decisions_path, root=tmp_path)
    assert not held["ok"] and "Optical gate held" in held["errors"][0]
    assert target.read_bytes() == original
    decisions_path = save_decisions(tmp_path, data, [(item, {**CONFIRMED, "optical_override": True})])
    applied = applier.apply_packet(packet_path, decisions_path, root=tmp_path)
    assert applied["ok"], applied["errors"]
    assert target.read_bytes() != original


def test_strict_guard_requires_other_work_claims_to_be_resolved(tmp_path, packet, pre_remediation_root):
    packet_path, data = packet
    corpus_copy(tmp_path, pre_remediation_root)
    item = pick(data, 123, 12)
    decisions_path = save_decisions(tmp_path, data, [(item, CONFIRMED)])
    result = applier.apply_packet(packet_path, decisions_path, root=tmp_path, strict_print_guard=True)
    assert not result["ok"]
    assert "ann_part1_14_canon_09_2" not in result["errors"][0]
    assert "annot_p178_m35_octave" in result["errors"][0]
    assert (tmp_path / item["mei_file"]).read_bytes() == (pre_remediation_root / item["mei_file"]).read_bytes()
    assert json.loads((tmp_path / "validation/profile.json").read_text())["reject_unverified_print_claims_on_review"] is False


def test_custom_accidental_and_keep_decisions_have_distinct_resolutions(tmp_path, packet, pre_remediation_root):
    packet_path, data = packet
    corpus_copy(tmp_path, pre_remediation_root, cats={123, 137})
    custom, verified, dismissed = pick(data, 137, 76), pick(data, 123, 12), pick(data, 137, 73)
    selected = [
        (custom, {**CONFIRMED, "status": "apply_custom",
                  "note_edits": [{"note_id": "rg2twkr_s2_l1_n7", "pname": "b", "oct": 3, "accid_mode": "n"}]}),
        (verified, {"status": "keep_published",
                    "annot_actions": [{"annot_id": "ann_part1_14_canon_09_2", "action": "keep_human"}]}),
        (dismissed, {"status": "keep_published"}),
    ]
    decision_path = save_decisions(tmp_path, data, selected)
    result = applier.apply_packet(packet_path, decision_path, root=tmp_path, allow_optical_override=True)
    assert result["ok"], result["errors"]
    note = element(ET.parse(tmp_path / custom["mei_file"]).getroot(), "rg2twkr_s2_l1_n7")
    assert (note.get("pname"), applier._written(note)) == ("b", "n")
    position_records = ng._load_position_decisions(tmp_path / "validation/remediation/band1_position_decisions.json")
    assert [position_records[i["bsb_stem"], i["measure_id"]]["decision"] for i, _ in selected] == [
        "corrected", "verified_print", "dismissed_false_alarm",
    ]


def test_review_server_packets_dir_and_blocks_spotcheck_key(tmp_path):
    root = tmp_path / "bench"
    (root / "cv_extra_packet").mkdir(parents=True)
    (root / "spotcheck").mkdir(parents=True)
    (root / "spotcheck" / "spotcheck_key.json").write_text('{"secret": true}\n', encoding="utf-8")
    (root / "spotcheck" / "review.html").write_text("<html>ok</html>\n", encoding="utf-8")
    store = review_server.PacketStateStore(root, "cv_extra_packet", packets_dir=root)
    assert store.path == (root / "cv_extra_packet" / "decisions.json").resolve()
    result = store.update({"item_id": "bar_1", "decision": {"status": "keep_published"}})
    assert result["decision_count"] == 1
    assert store.read() == {"bar_1": {"status": "keep_published"}}
    assert review_server._path_contains_calibration_key("/spotcheck/spotcheck_key.json") is True
    assert review_server._path_contains_calibration_key("/spotcheck/review.html") is False
    with pytest.raises(ValueError, match="packets_dir"):
        review_server.create_server(root=root, packets_dir=tmp_path, port=0)

