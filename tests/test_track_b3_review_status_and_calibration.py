"""Track B3: hash-bound review status, header sync, and blinded calibration."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.fingerprints import sha256_json  # noqa: E402
from edition_pipeline.review_status import (  # noqa: E402
    ACCEPTANCE_STATES,
    CALIBRATION_STORAGE_PREFIX_BASE,
    PRODUCTION_STORAGE_PREFIX,
    REVIEW_TIERS,
    classify_page_review,
    classify_work_review,
    compute_mei_review_targets,
    format_review_change_text,
    score_calibration_bundle,
    sync_mei_review_change,
    verify_generated_review_headers,
    wilson_ci,
)
import build_review_status as brs  # noqa: E402
import review_calibration as calib  # noqa: E402


TWO_PAGE_MEI = """<?xml version="1.0" encoding="UTF-8"?>
<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" type="application/xml" schematypens="http://relaxng.org/ns/structure/1.0"?>
<mei xmlns="http://www.music-encoding.org/ns/mei">
  <meiHead>
    <fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc>
    <revisionDesc>
      <change isodate="2026-12-12"><changeDesc><p>legacy</p></changeDesc></change>
    </revisionDesc>
  </meiHead>
  <music>
    <facsimile>
      <surface xml:id="s1"><graphic target="bsb00023110_00021.jpg"/></surface>
      <surface xml:id="s2"><graphic target="bsb00023110_00022.jpg"/></surface>
    </facsimile>
    <body><mdiv><score>
      <scoreDef><staffGrp><staffDef n="1" clef.shape="G" clef.line="2"/></staffGrp></scoreDef>
      <section>
        <pb n="1" facs="#s1"/>
        <measure xml:id="m1" n="1" facs="#z1">
          <staff n="1"><layer n="1">
            <note xml:id="n1" pname="c" oct="4" dur="4"/>
            <clef xml:id="c1" shape="C" line="4"/>
            <note xml:id="n1b" pname="d" oct="4" dur="4"/>
          </layer></staff>
        </measure>
        <sb/>
        <measure xml:id="m2" n="2" facs="#z2">
          <staff n="1"><layer n="1">
            <note xml:id="n2" pname="e" oct="4" dur="4"/>
            <tie xml:id="t1" startid="#n2" endid="#n3"/>
          </layer></staff>
        </measure>
        <pb n="2" facs="#s2"/>
        <measure xml:id="m3" n="3" facs="#z3">
          <staff n="1"><layer n="1">
            <note xml:id="n3" pname="e" oct="4" dur="4"/>
          </layer></staff>
        </measure>
      </section>
    </score></mdiv></body>
  </music>
</mei>
"""


def test_stdlib_purity():
    proc = subprocess.run(
        [
            sys.executable, "-S", "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import edition_pipeline, edition_pipeline.review_status; "
            "assert 'edition_pipeline.replay' not in sys.modules; print('STDLIB_OK')",
        ],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    # python3 -S is the hard gate; venv python -S still proves no site packages needed.
    proc2 = subprocess.run(
        [
            "python3", "-S", "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import edition_pipeline, edition_pipeline.review_status; "
            "assert 'edition_pipeline.replay' not in sys.modules; print('STDLIB_OK')",
        ],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert "STDLIB_OK" in proc2.stdout
    assert REVIEW_TIERS[0] == "ai-audited"
    assert "changed_since_review" in ACCEPTANCE_STATES
    assert PRODUCTION_STORAGE_PREFIX == "ddt-01-review-v2:"
    assert CALIBRATION_STORAGE_PREFIX_BASE == "ddt-01-calibration-v1:"
    assert proc.returncode == 0 or proc2.returncode == 0


def test_measure_hash_adversarial_invariants(tmp_path: Path):
    path = tmp_path / "t.mei"
    path.write_text(TWO_PAGE_MEI, encoding="utf-8")
    base = compute_mei_review_targets(path)
    assert set(base["measure_target_hashes"]) == {"m1", "m2", "m3"}
    assert base["total_pages"] == 2
    assert base["pages"][0]["systems"][0]["measure_ids"] == ["m1"]

    path.write_text(TWO_PAGE_MEI.replace('xml:id="n2" pname="e"', 'xml:id="n2" pname="f"'), encoding="utf-8")
    pitched = compute_mei_review_targets(path)
    assert pitched["measure_target_hashes"]["m1"] == base["measure_target_hashes"]["m1"]
    assert pitched["measure_target_hashes"]["m2"] != base["measure_target_hashes"]["m2"]
    assert pitched["pages"][0]["system_target_hashes"]["2"] != base["pages"][0]["system_target_hashes"]["2"]

    path.write_text(TWO_PAGE_MEI.replace('<clef xml:id="c1" shape="C" line="4"/>', '<clef xml:id="c1" shape="F" line="4"/>'), encoding="utf-8")
    clef = compute_mei_review_targets(path)
    assert clef["measure_target_hashes"]["m3"] != base["measure_target_hashes"]["m3"]

    path.write_text(TWO_PAGE_MEI.replace('xml:id="m2" n="2" facs="#z2"', 'xml:id="m2" n="2" facs="#z9"'), encoding="utf-8")
    facs = compute_mei_review_targets(path)
    assert facs["measure_target_hashes"]["m2"] == base["measure_target_hashes"]["m2"]

    path.write_text(TWO_PAGE_MEI.replace('endid="#n3"', 'endid="#n1b"'), encoding="utf-8")
    tied = compute_mei_review_targets(path)
    assert tied["measure_target_hashes"]["m2"] != base["measure_target_hashes"]["m2"]

    path.write_text(TWO_PAGE_MEI.replace("<title>t</title>", "<title>changed</title>"), encoding="utf-8")
    headed = compute_mei_review_targets(path)
    assert headed["music_sha256"] == base["music_sha256"]
    assert headed["mei_sha256"] != base["mei_sha256"]


def test_acceptance_contract_zero_extrapolation_and_bulk_cap():
    page = classify_page_review(
        total_bars=4,
        total_systems=2,
        system_grades={"1": {"grade": "pass"}, "2": {"grade": "pass"}},
    )
    assert page["bars_graded"] == 0
    assert page["bars_passed_manual"] == 0
    assert page["acceptance_state"] == "system_reviewed"
    assert page["review_tier"] == "human-sampled"

    bulk = classify_page_review(
        total_bars=2,
        total_systems=1,
        grades={
            "m1": {"grade": "pass", "grading_method": "bulk_pass"},
            "m2": {"grade": "pass", "grading_method": "bulk_pass"},
        },
    )
    assert bulk["bars_passed_bulk"] == 2
    assert bulk["bars_passed_manual"] == 0
    assert bulk["bulk_only_unverified"] is True
    assert bulk["review_tier"] != "human-proofread"
    assert bulk["review_tier"] != "human-sampled"
    assert bulk["acceptance_state"] == "partially_reviewed"

    unresolved = classify_page_review(
        total_bars=1, total_systems=1,
        grades={"m1": {"grade": "pass", "note": "check"}},
    )
    assert unresolved["acceptance_state"] == "reviewed_with_unresolved_notes"
    resolved = classify_page_review(
        total_bars=1, total_systems=1,
        grades={"m1": {"grade": "pass", "note": "check", "note_resolved": True}},
    )
    assert resolved["acceptance_state"] == "bar_reviewed"
    assert resolved["review_tier"] == "human-proofread"

    stale = classify_page_review(
        total_bars=1, total_systems=1,
        grades={"m1": {"grade": "pass", "target_sha256": "old"}},
        measure_target_hashes={"m1": "new"},
        mei_sha256="abc",
    )
    assert stale["stale_bars"] == 1
    assert stale["bars_passed"] == 0
    assert stale["acceptance_state"] == "changed_since_review"


def test_legacy_corrected_is_human_sampled_never_proofread():
    work = {
        "key": "w",
        "editorial_status": "corrected",
        "review": {"input_sha256": "deadbeef", "reviewer": "Egor Polyakov", "checks": {"musical_comparison": True}},
    }
    pages = [classify_page_review(
        total_bars=6, total_systems=1,
        tracked_review={"status": "pass", "systems_passed": 1, "issues": 0, "mei_edits": 0, "reviewer": "Egor Polyakov"},
        work_hash_bound=True, work_corrected=True, mei_sha256="deadbeef",
    )]
    status = classify_work_review(work, pages=pages, mei_sha256="deadbeef", music_sha256="music")
    assert status["review_tier"] == "human-sampled"
    assert status["acceptance_state"] == "editorially_approved"
    assert status["granularity"] == "system"
    text = format_review_change_text({**status, "music_sha256": "0123456789abffff"})
    assert "human-verified" not in text
    assert "0 issues" not in text
    assert "music_sha256=0123456789ab" in text


def test_wilson_ci_and_calibration_score():
    assert wilson_ci(0, 0) == (0.0, 0.0)
    low, high = wilson_ci(8, 10)
    assert 0.0 <= low < 0.8 < high <= 1.0
    key = {
        "run_id": "demo",
        "planted": [
            {"measure_id": "m1", "system": 1, "error_type": "pitch_step", "clef_group": "c_clef", "work_key": "w"},
            {"measure_id": "m2", "system": 1, "error_type": "tie", "clef_group": "g_f_clef", "work_key": "w"},
        ],
        "works": [{"work_key": "w", "unplanted_measure_ids": ["m3"]}],
    }
    key["key_sha256"] = sha256_json({k: v for k, v in key.items() if k != "key_sha256"})
    bundle = {"entries": {"ddt-01-calibration-v1:demo:page": {
        "grades": {
            "m1": {"grade": "minor"},
            "m3": {"grade": "pass", "seconds": 2.0, "grading_method": "manual"},
        },
        "meta": {"unit_id": "w_corr"},
    }}}
    summary = score_calibration_bundle(key, bundle, reveal=False)
    assert summary["planted_count"] == 2
    assert summary["detected_count"] == 1
    assert "items" not in summary
    revealed = score_calibration_bundle(key, bundle, reveal=True)
    assert len(revealed["items"]) == 2


def test_header_sync_preserves_music_and_legacy_headers_are_ignored(tmp_path: Path):
    mei = tmp_path / "work.mei"
    mei.write_text(TWO_PAGE_MEI, encoding="utf-8")
    before_music = TWO_PAGE_MEI[TWO_PAGE_MEI.index("<music"):]
    targets = compute_mei_review_targets(mei)
    status = {
        "key": "demo",
        "review_tier": "ai-audited",
        "acceptance_state": "unreviewed",
        "bars_passed_manual": 0,
        "bars_passed_bulk": 0,
        "total_bars": targets["total_bars"],
        "systems_passed": 0,
        "total_systems": targets["total_systems"],
        "seconds_total": 0,
        "reviewers": [],
        "music_sha256": targets["music_sha256"],
        "mei_sha256": targets["mei_sha256"],
        "file": "work.mei",
    }
    dry = sync_mei_review_change(mei, status, dry_run=True, date_iso="2026-12-25")
    assert dry["dry_run"] is True
    assert mei.read_text(encoding="utf-8") == TWO_PAGE_MEI
    sync_mei_review_change(mei, status, date_iso="2026-12-25")
    updated = mei.read_text(encoding="utf-8")
    assert updated[updated.index("<music"):] == before_music
    assert 'type="review-status"' in updated
    assert "<?xml-model" in updated
    errors = verify_generated_review_headers(tmp_path, [status])
    assert errors == []
    # Legacy-only header is ignored.
    mei.write_text(TWO_PAGE_MEI, encoding="utf-8")
    assert verify_generated_review_headers(tmp_path, [status]) == []


def test_calibration_generate_no_render_and_score(tmp_path: Path):
    src = ROOT / "01_scheidt_tabulatura_nova_final" / "part1_14_canon_02_corr.mei"
    orig_bytes = src.read_bytes()
    work_dir = tmp_path / "repo"
    mei_dir = work_dir / "mei_src"
    mei_dir.mkdir(parents=True)
    dest = mei_dir / src.name
    dest.write_bytes(orig_bytes)
    manifest = work_dir / "editorial-works.json"
    manifest.write_text(json.dumps({"works": [{"key": "part1_14_canon_02", "file": str(dest.relative_to(work_dir))}]}), encoding="utf-8")
    out_dir = tmp_path / "cal"
    key = calib.generate_calibration(
        run_id="unitcal",
        count=5,
        seed=20261225,
        works=["part1_14_canon_02"],
        manifest=manifest,
        out_dir=out_dir,
        root=work_dir,
        render=False,
    )
    assert (out_dir / "calibration_key.json").is_file()
    assert key["planted"]
    assert dest.read_bytes() == orig_bytes
    assert (out_dir / "mei" / src.name).read_bytes() != orig_bytes
    # Source corpus file must be byte-identical to pre-run snapshot.
    assert src.read_bytes() == orig_bytes
    planted = key["planted"][0]
    bundle = {
        "format_version": 1,
        "kind": "review-workbench-bundle",
        "entries": {
            "ddt-01-calibration-v1:unitcal:x": {
                "grades": {planted["measure_id"]: {"grade": "major", "seconds": 3.2, "grading_method": "manual"}},
                "meta": {"unit_id": "part1_14_canon_02_corr"},
            }
        },
    }
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    summary = calib.score_calibration(
        key_path=out_dir / "calibration_key.json", bundle_path=bundle_path, out_path=tmp_path / "sum.json", reveal=False,
    )
    assert summary["detected_count"] >= 1
    assert "measure_id" not in json.dumps({k: v for k, v in summary.items() if k != "items"})


def test_calibration_refuses_protected_out_dir(tmp_path: Path):
    with pytest.raises(SystemExit):
        calib.generate_calibration(
            run_id="bad",
            count=1,
            seed=1,
            manifest=ROOT / "validation" / "editorial-works.json",
            out_dir=ROOT / "01_scheidt_tabulatura_nova_final",
            root=ROOT,
            render=False,
        )


def test_live_corpus_review_status_counts():
    status = brs.build_corpus_review_status(ROOT)
    assert status["total_works"] == 57
    assert status["total_pages"] == 215
    assert status["total_systems"] == 1539
    assert status["total_bars"] == 7957
    assert status["tiers"]["human-sampled"] == 10
    assert status["tiers"]["ai-audited"] == 47
    assert status["tiers"]["human-proofread"] == 0
    assert status["tiers"]["position-checked"] == 0
    blob = json.dumps(status)
    assert "validation/runs/" not in blob
    assert "/home/" not in blob
    assert "measure_target_hashes" not in blob
    for work in status["works"]:
        assert work.get("work_key") == work.get("key")
        assert "measure_targets_sha256" in work
        assert "bars_passed" in work


def test_h1_unknown_and_unhashed_targets_cannot_earn_proofread():
    unknown = classify_page_review(
        total_bars=2, total_systems=1,
        grades={
            "m1": {"grade": "pass", "target_sha256": "h1", "grading_method": "manual"},
            "gone": {"grade": "pass", "target_sha256": "hx", "grading_method": "manual"},
        },
        measure_target_hashes={"m1": "h1", "m2": "h2"},
        mei_sha256="abc",
    )
    assert unknown["stale_bars"] == 1
    assert unknown["bars_passed"] == 1
    assert unknown["acceptance_state"] == "changed_since_review"
    assert unknown["review_tier"] != "human-proofread"

    unhashed = classify_page_review(
        total_bars=2, total_systems=1,
        grades={
            "m1": {"grade": "pass", "grading_method": "manual"},
            "m2": {"grade": "pass", "grading_method": "manual"},
        },
        measure_target_hashes={"m1": "h1", "m2": "h2"},
        mei_sha256="abc",
        bundle_mei_sha256="abc",
    )
    assert unhashed["bars_passed_manual"] == 2
    assert unhashed["acceptance_state"] != "bar_reviewed"
    assert unhashed["review_tier"] != "human-proofread"


def test_m4_stale_major_still_counts_issues_and_notes():
    stale = classify_page_review(
        total_bars=1, total_systems=1,
        grades={"m1": {"grade": "major", "note": "wrong pitch", "target_sha256": "old"}},
        measure_target_hashes={"m1": "new"},
        mei_sha256="abc",
    )
    assert stale["stale_bars"] == 1
    assert stale["issues_count"] == 1
    assert stale["unresolved_notes_count"] == 1
    assert stale["bars_passed"] == 0
    assert stale["has_stale_targets"] is True


def test_h5_release_approved_requires_named_checks_reviewer_and_date():
    pages = [classify_page_review(
        total_bars=1, total_systems=1,
        system_grades={"1": {"grade": "pass"}},
    )]
    work = {
        "key": "w",
        "editorial_status": "finalized",
        "review": {
            "reviewer": "Egor Polyakov",
            "date": "2026-12-12",
            "input_sha256": "deadbeef",
            "checks": {"any": True},
        },
    }
    bad = classify_work_review(work, pages=pages, mei_sha256="deadbeef", music_sha256="m")
    assert bad["acceptance_state"] != "release_approved"
    work["review"]["checks"] = {
        "musical_comparison": True,
        "source_metadata": True,
        "staff_roles": True,
        "annotations": True,
    }
    good = classify_work_review(work, pages=pages, mei_sha256="deadbeef", music_sha256="m")
    assert good["acceptance_state"] == "release_approved"
    assert good["review_tier"] == "human-sampled"
    proof_pages = [classify_page_review(
        total_bars=1, total_systems=1,
        grades={"m1": {"grade": "pass", "grading_method": "manual"}},
    )]
    proof = classify_work_review(work, pages=proof_pages, mei_sha256="deadbeef", music_sha256="m")
    assert proof["acceptance_state"] == "release_approved"
    assert proof["review_tier"] == "human-proofread"


def test_work_telemetry_reviewer_median_and_position_bulk():
    pages = [
        {
            "acceptance_state": "partially_reviewed",
            "review_tier": "human-sampled",
            "total_bars": 2,
            "total_systems": 1,
            "bars_passed_manual": 2,
            "bars_passed_bulk": 0,
            "systems_passed": 0,
            "seconds_total": 6,
            "manual_bar_seconds": [1.0, 5.0],
            "reviewers": [],
            "sampled_measure_ids": ["m1", "m2"],
            "unresolved_notes_count": 0,
            "issues_count": 0,
            "pending_edits_count": 0,
            "has_stale_targets": False,
        },
        {
            "acceptance_state": "partially_reviewed",
            "review_tier": "human-sampled",
            "total_bars": 1,
            "total_systems": 1,
            "bars_passed_manual": 1,
            "bars_passed_bulk": 0,
            "systems_passed": 0,
            "seconds_total": 9,
            "manual_bar_seconds": [9.0],
            "reviewers": [],
            "sampled_measure_ids": ["m3"],
            "unresolved_notes_count": 0,
            "issues_count": 0,
            "pending_edits_count": 0,
            "has_stale_targets": False,
        },
    ]
    work = {"key": "w", "editorial_status": "ai-audited-pending-human-review", "review": {"reviewer": "Ada"}}
    status = classify_work_review(work, pages=pages, mei_sha256="x", music_sha256="y")
    assert status["median_seconds_per_bar"] == 5.0
    assert "Ada" in status["reviewers"]
    assert status["bars_passed"] == 3
    bulk_pages = [classify_page_review(
        total_bars=1, total_systems=1,
        grades={"m1": {"grade": "pass", "grading_method": "bulk_pass"}},
        position_checked=True,
    )]
    bulk = classify_work_review(
        {"key": "w", "editorial_status": "ai-audited-pending-human-review"},
        pages=bulk_pages, mei_sha256="x", music_sha256="y",
        position_receipt={"unresolved_flag_count": 0, "input_sha256": "x"},
    )
    assert bulk["review_tier"] == "position-checked"


def test_legacy_corrected_blockers_do_not_inflate_systems():
    page = classify_page_review(
        total_bars=2, total_systems=1,
        grades={"m1": {"grade": "major", "note": "fix"}},
        tracked_review={"status": "pass", "systems_passed": 1, "issues": 0, "mei_edits": 0},
        work_hash_bound=True, work_corrected=True, mei_sha256="deadbeef",
    )
    assert page["systems_passed"] == 0
    assert page["acceptance_state"] == "reviewed_with_unresolved_notes"
    work = classify_work_review(
        {"key": "w", "editorial_status": "corrected", "review": {"input_sha256": "deadbeef"}},
        pages=[page], mei_sha256="deadbeef", music_sha256="m",
    )
    assert work["acceptance_state"] != "editorially_approved"


def test_h6_production_and_calibration_prefix_isolation():
    from edition_pipeline.review_status import build_corpus_review_status
    with pytest.raises(ValueError):
        build_corpus_review_status(ROOT, bundle={"entries": {"ddt-01-calibration-v1:demo:x": {"grades": {}}}})
    key = {"run_id": "demo", "planted": [], "works": []}
    key["key_sha256"] = sha256_json({k: v for k, v in key.items() if k != "key_sha256"})
    with pytest.raises(ValueError):
        score_calibration_bundle(key, {"entries": {"ddt-01-review-v2:page": {"grades": {}}}})
    tampered = dict(key)
    tampered["key_sha256"] = "0" * 64
    with pytest.raises(ValueError):
        score_calibration_bundle(tampered, {"entries": {}})


def test_h6_cross_work_system_grades_do_not_credit():
    key = {
        "run_id": "demo",
        "planted": [{
            "measure_id": "mA", "system": 1, "error_type": "tie",
            "clef_group": "g_f_clef", "work_key": "workA", "surface_index": 1,
        }],
        "works": [],
    }
    key["key_sha256"] = sha256_json({k: v for k, v in key.items() if k != "key_sha256"})
    bundle = {"entries": {
        "ddt-01-calibration-v1:demo:b": {
            "system_grades": {"1": {"grade": "major"}},
            "meta": {"unit_id": "workB_corr", "surface_index": 1},
        }
    }}
    summary = score_calibration_bundle(key, bundle)
    assert summary["detected_count"] == 0
    bundle["entries"]["ddt-01-calibration-v1:demo:a"] = {
        "measure_mei_edits": {"mA": "<measure/>"},
        "meta": {"unit_id": "workA_corr", "surface_index": 1},
    }
    summary = score_calibration_bundle(key, bundle)
    assert summary["detected_count"] == 1


def test_header_sync_refuses_stale_and_preserves_crlf_comments_and_self_closing(tmp_path: Path):
    mei = tmp_path / "work.mei"
    text = TWO_PAGE_MEI.replace("<revisionDesc>\n      <change isodate=\"2026-12-12\"><changeDesc><p>legacy</p></changeDesc></change>\n    </revisionDesc>", "<revisionDesc/>")
    text = text.replace("\n", "\r\n")
    mei.write_bytes(text.encode("utf-8"))
    targets = compute_mei_review_targets(mei)
    status = {
        "key": "demo",
        "work_key": "demo",
        "review_tier": "ai-audited",
        "acceptance_state": "unreviewed",
        "bars_passed_manual": 0,
        "bars_passed_bulk": 0,
        "total_bars": targets["total_bars"],
        "systems_passed": 0,
        "total_systems": targets["total_systems"],
        "seconds_total": 0,
        "reviewers": [],
        "music_sha256": targets["music_sha256"],
        "mei_sha256": targets["mei_sha256"],
        "file": "work.mei",
    }
    with pytest.raises(ValueError):
        sync_mei_review_change(mei, {**status, "mei_sha256": "0" * 64}, dry_run=True)
    manifest = tmp_path / "works.json"
    manifest.write_text(json.dumps({"works": [{"key": "demo", "review": {"input_sha256": "old"}}]}), encoding="utf-8")
    with pytest.raises(ValueError):
        sync_mei_review_change(mei, status, manifest_paths=[manifest], dry_run=True)
    before_music = text[text.index("<music"):text.index("</music>") + len("</music>")]
    sync_mei_review_change(mei, status, date_iso="2026-12-25")
    updated = mei.read_bytes()
    assert b"\r\n" in updated
    decoded = updated.decode("utf-8")
    assert decoded[decoded.index("<music"):decoded.index("</music>") + len("</music>")] == before_music
    assert "<revisionDesc/>" not in decoded
    assert 'type="review-status"' in decoded
    commented = TWO_PAGE_MEI.replace(
        "<meiHead>",
        "<meiHead>\n    <!-- <revisionDesc><change type=\"review-status\">spoof</change></revisionDesc> -->",
    )
    mei.write_text(commented, encoding="utf-8")
    targets = compute_mei_review_targets(mei)
    status["mei_sha256"] = targets["mei_sha256"]
    status["music_sha256"] = targets["music_sha256"]
    sync_mei_review_change(mei, status, date_iso="2026-12-25")
    after = mei.read_text(encoding="utf-8")
    assert "<!-- <revisionDesc>" in after
    import xml.etree.ElementTree as ET
    parsed = ET.fromstring(after.encode("utf-8"))
    generated = [
        node for node in parsed.iter()
        if isinstance(node.tag, str) and node.tag.rsplit("}", 1)[-1] == "change" and node.get("type") == "review-status"
    ]
    assert len(generated) == 1


def test_calibration_count_and_blinding_without_render(tmp_path: Path):
    src = ROOT / "01_scheidt_tabulatura_nova_final" / "part1_14_canon_02_corr.mei"
    work_dir = tmp_path / "repo"
    mei_dir = work_dir / "mei_src"
    mei_dir.mkdir(parents=True)
    dest = mei_dir / src.name
    dest.write_bytes(src.read_bytes())
    manifest = work_dir / "editorial-works.json"
    manifest.write_text(json.dumps({"works": [{"key": "part1_14_canon_02", "file": str(dest.relative_to(work_dir))}]}), encoding="utf-8")
    with pytest.raises(SystemExit):
        calib.generate_calibration(
            run_id="badcount", count=0, seed=1, works=["part1_14_canon_02"],
            manifest=manifest, out_dir=tmp_path / "zero", root=work_dir, render=False,
        )
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / "keep.txt").write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit):
        calib.generate_calibration(
            run_id="occupied", count=1, seed=1, works=["part1_14_canon_02"],
            manifest=manifest, out_dir=occupied, root=work_dir, render=False,
        )
    out_dir = tmp_path / "calblind"
    key = calib.generate_calibration(
        run_id="blind", count=3, seed=7, works=["part1_14_canon_02"],
        manifest=manifest, out_dir=out_dir, root=work_dir, render=False,
    )
    assert len(key["planted"]) == 3
    mutated = (out_dir / "mei" / src.name).read_text(encoding="utf-8")
    assert "_rest" not in mutated
    import xml.etree.ElementTree as ET
    root = ET.parse(out_dir / "mei" / src.name).getroot()
    ns = "{http://www.music-encoding.org/ns/mei}"
    xml_id = "{http://www.w3.org/XML/1998/namespace}id"
    for tie in root.iter(f"{ns}tie"):
        assert tie.get(xml_id)
    for rest in root.iter(f"{ns}rest"):
        xid = rest.get(xml_id) or ""
        assert not xid.endswith("_rest")
    for note in root.iter(f"{ns}note"):
        assert "accid" not in note.attrib


def test_live_rendered_calibration_short_work(tmp_path: Path):
    src = ROOT / "01_scheidt_tabulatura_nova_final" / "part1_14_canon_02_corr.mei"
    work_dir = tmp_path / "repo"
    mei_dir = work_dir / "mei_src"
    mei_dir.mkdir(parents=True)
    dest = mei_dir / src.name
    dest.write_bytes(src.read_bytes())
    manifest = work_dir / "editorial-works.json"
    manifest.write_text(json.dumps({"works": [{"key": "part1_14_canon_02", "file": str(dest.relative_to(work_dir))}]}), encoding="utf-8")
    out_dir = tmp_path / "calrender"
    key = calib.generate_calibration(
        run_id="rend", count=2, seed=11, works=["part1_14_canon_02"],
        manifest=manifest, out_dir=out_dir, root=work_dir, render=True,
    )
    html_files = list((out_dir / "workbench").glob("*.html"))
    assert html_files
    html = html_files[0].read_text(encoding="utf-8")
    import re
    meta_match = re.search(r"window\.__REVIEW_META__\s*=\s*(\{.*?\});", html, re.S)
    assert meta_match
    meta = json.loads(meta_match.group(1))
    assert meta["calibration_mode"] is True
    assert meta["has_position_data"] is False
    assert meta["storage_prefix"] == "ddt-01-calibration-v1:rend:"
    assert meta["api_path"] == "/api/calibration-state?run=rend"
    for spoiler in ("calibration_key", "planted", "error_type"):
        assert spoiler not in html
    assert "Gate: PASSED" not in html
    assert "Gate clean" not in html
    svgs = [p for p in (out_dir / "renders").rglob("*.svg") if p.stat().st_size > 0]
    assert svgs, "Expected at least one non-empty rendered Verovio SVG"
    mutated = (out_dir / "mei" / src.name).read_text(encoding="utf-8")
    assert "_rest" not in mutated
    planted = key["planted"][0]
    bundle = {
        "entries": {
            "ddt-01-calibration-v1:rend:x": {
                "system_mei_edits": {str(planted["system"]): "<measure/>"},
                "meta": {
                    "unit_id": "part1_14_canon_02_corr",
                    "surface_index": planted.get("surface_index"),
                },
            }
        }
    }
    summary = calib.score_calibration_bundle(key, bundle) if hasattr(calib, "score_calibration_bundle") else None
    from edition_pipeline.review_status import score_calibration_bundle as score
    summary = score(key, bundle)
    assert summary["detected_count"] >= 1


CLEF_OVERRIDE_MEI = """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile><surface xml:id="s1"><graphic target="bsb00023110_00021.jpg"/></surface></facsimile>
    <body><mdiv><score>
      <scoreDef meter.count="4" meter.unit="4" key.sig="0">
        <staffGrp>
          <staffDef n="1" clef.shape="G" clef.line="2" meter.count="3" meter.unit="4" key.sig="1f"/>
        </staffGrp>
      </scoreDef>
      <section>
        <pb n="1" facs="#s1"/>
        <measure xml:id="m1" n="1"><staff n="1"><layer n="1"><note xml:id="n1" pname="c" oct="4" dur="4"/></layer></staff></measure>
        <scoreDef><staffGrp><staffDef n="1" clef.shape="C" clef.line="4"/></staffGrp></scoreDef>
        <measure xml:id="m2" n="2"><staff n="1"><layer n="1"><note xml:id="n2" pname="d" oct="4" dur="4"/></layer></staff></measure>
      </section>
    </score></mdiv></body>
  </music>
</mei>
"""


def test_h4_later_clef_only_scoredef_keeps_staff_meter_and_key(tmp_path: Path):
    mei = tmp_path / "clef.mei"
    mei.write_text(CLEF_OVERRIDE_MEI, encoding="utf-8")
    first = compute_mei_review_targets(mei)
    mutated = CLEF_OVERRIDE_MEI.replace(
        '<scoreDef><staffGrp><staffDef n="1" clef.shape="C" clef.line="4"/></staffGrp></scoreDef>',
        '<scoreDef meter.count="4" meter.unit="4" key.sig="0"><staffGrp><staffDef n="1" clef.shape="C" clef.line="4"/></staffGrp></scoreDef>',
    )
    mei.write_text(mutated, encoding="utf-8")
    second = compute_mei_review_targets(mei)
    assert first["measure_target_hashes"]["m2"] != second["measure_target_hashes"]["m2"]


def test_h5_exact_work_identity_and_system_page_required():
    key = {
        "run_id": "demo",
        "planted": [{
            "measure_id": "m1", "system": 1, "error_type": "pitch_step",
            "clef_group": "g_f_clef", "work_key": "test", "surface_index": 1, "printed_page": 10,
        }],
        "works": [{"work_key": "test", "unplanted_measure_ids": ["m2"]}],
    }
    key["key_sha256"] = sha256_json({k: v for k, v in key.items() if k != "key_sha256"})
    spoof = {"entries": {"ddt-01-calibration-v1:demo:page": {
        "grades": {"m1": {"grade": "minor"}},
        "meta": {"edited_mei_rel": "mei/long_test_corr.mei", "unit_id": "long_test_corr"},
    }}}
    assert score_calibration_bundle(key, spoof)["detected_count"] == 0
    system_no_page = {"entries": {"ddt-01-calibration-v1:demo:page": {
        "system_grades": {"1": {"grade": "major"}},
        "meta": {"unit_id": "test_corr"},
    }}}
    assert score_calibration_bundle(key, system_no_page)["detected_count"] == 0
    system_page = {"entries": {"ddt-01-calibration-v1:demo:page": {
        "system_grades": {"1": {"grade": "major"}},
        "meta": {"unit_id": "test_corr", "surface_index": 1},
    }}}
    assert score_calibration_bundle(key, system_page)["detected_count"] == 1


def test_m6_median_includes_minor_major_and_note_only_issues():
    page = classify_page_review(
        total_bars=3, total_systems=1,
        grades={
            "m1": {"grade": "pass", "seconds": 2.0, "grading_method": "manual"},
            "m2": {"grade": "minor", "seconds": 8.0, "grading_method": "manual"},
            "m3": {"grade": "pass", "note": "check", "seconds": 4.0, "grading_method": "manual"},
        },
    )
    assert page["median_seconds_per_bar"] == 4.0
    assert page["issues_count"] == len(page["issues"])
    assert page["issues_count"] >= 2


def test_m9_false_alarm_dedupes_and_counts_unplanted_edits():
    key = {
        "run_id": "demo",
        "planted": [{"measure_id": "m1", "system": 1, "error_type": "tie", "clef_group": "g_f_clef", "work_key": "w"}],
        "works": [{"work_key": "w", "unplanted_measure_ids": ["m2", "m3", "m4"]}],
    }
    key["key_sha256"] = sha256_json({k: v for k, v in key.items() if k != "key_sha256"})
    bundle = {"entries": {
        "ddt-01-calibration-v1:demo:a": {
            "saved_utc": "2026-12-01T00:00:00Z",
            "grades": {
                "m2": {"grade": "minor"},
                "m3": {"grade": "pass", "grading_method": "bulk_pass"},
            },
            "meta": {"unit_id": "w_corr", "surface_index": 1},
        },
        "ddt-01-calibration-v1:demo:b": {
            "saved_utc": "2026-12-02T00:00:00Z",
            "grades": {
                "m2": {"grade": "minor"},
                "m3": {"grade": "pass", "grading_method": "bulk_pass"},
            },
            "measure_mei_edits": {"m4": "<measure/>"},
            "meta": {"unit_id": "w_corr", "surface_index": 1},
        },
    }}
    summary = score_calibration_bundle(key, bundle)
    assert summary["false_alarm_count"] == 2
    assert summary["reviewed_unplanted_bars"] == 2


def test_m8_unknown_works_key_is_rejected(tmp_path: Path):
    manifest = tmp_path / "editorial-works.json"
    manifest.write_text(json.dumps({"works": [{"key": "part1_14_canon_02", "file": "x.mei"}]}), encoding="utf-8")
    with pytest.raises(SystemExit, match="Unknown --works key"):
        calib.generate_calibration(
            run_id="badworks", count=1, seed=1, works=["no_such_work"],
            manifest=manifest, out_dir=tmp_path / "cal", root=tmp_path, render=False,
        )


def test_m7_cross_bar_tie_uses_note_clef(tmp_path: Path):
    mei = tmp_path / "tie.mei"
    mei.write_text(TWO_PAGE_MEI, encoding="utf-8")
    cands = calib._collect_candidates(mei, "demo")
    deletes = [c for c in cands if c.get("error_type") == "tie" and c.get("mode") == "delete"]
    assert deletes
    assert deletes[0]["clef_group"] == "c_clef"


def test_m3_verify_reports_json_byte_drift(tmp_path: Path):
    from edition_pipeline.review_status import verify_corpus_review_status
    status = brs.build_corpus_review_status(ROOT)
    out = tmp_path / "review_status.json"
    drifted = json.loads(json.dumps(status))
    drifted["schema_version"] = True
    out.write_text(json.dumps(drifted), encoding="utf-8")
    report = verify_corpus_review_status(ROOT, out)
    assert report["ok"] is False
    assert any("bytes differ" in err or "schema_version" in err or "type drifted" in err for err in report["errors"])


def test_review3_score_calibration_dedupes_catch_rate_and_scopes_unplanted_per_work():
    key = {
        "run_id": "demo",
        "planted": [{
            "measure_id": "m1", "system": 1, "error_type": "pitch_step",
            "clef_group": "g_f_clef", "work_key": "workA", "surface_index": 1, "printed_page": 1,
        }],
        "works": [
            {"work_key": "workA", "unplanted_measure_ids": ["m2"]},
            {"work_key": "workB", "unplanted_measure_ids": ["m1", "m3"]},
        ],
    }
    key["key_sha256"] = sha256_json({k: v for k, v in key.items() if k != "key_sha256"})
    # Older snapshot flagged planted m1 in workA, newer snapshot cleared m1 back to pass.
    bundle = {"entries": {
        "ddt-01-calibration-v1:demo:old": {
            "saved_utc": "2026-12-01T10:00:00Z",
            "grades": {"m1": {"grade": "major", "grading_method": "manual"}},
            "meta": {"unit_id": "workA_corr", "surface_index": 1, "printed_page": 1},
        },
        "ddt-01-calibration-v1:demo:new": {
            "saved_utc": "2026-12-02T10:00:00Z",
            "grades": {"m1": {"grade": "pass", "grading_method": "manual"}},
            "meta": {"unit_id": "workA_corr", "surface_index": 1, "printed_page": 1},
        },
    }}
    cleared = score_calibration_bundle(key, bundle)
    assert cleared["detected_count"] == 0
    assert cleared["wilson_ci_95_nominal"] is True
    assert cleared["bar_level_catch_rate"] == 0.0
    assert len(cleared["bar_level_wilson_ci_95"]) == 2
    # Flagging planted m1 in workA must NOT count as a false alarm against workB's unplanted m1.
    flagged_bundle = {"entries": {
        "ddt-01-calibration-v1:demo:a": {
            "saved_utc": "2026-12-03T10:00:00Z",
            "grades": {"m1": {"grade": "major", "grading_method": "manual"}},
            "meta": {"unit_id": "workA_corr", "surface_index": 1, "printed_page": 1},
        },
    }}
    flagged = score_calibration_bundle(key, flagged_bundle)
    assert flagged["detected_count"] == 1
    assert flagged["false_alarm_count"] == 0
    assert flagged["reviewed_unplanted_bars"] == 0


def test_review3_bundle_pages_rejects_conflicting_surface_and_picks_latest_utc():
    from edition_pipeline.review_status import _bundle_pages_for_work, resolve_surface_index_strict
    pages = [
        {"surface_index": 1, "surface_id": "s1", "bsb_stem": "bsb00023110_00021", "printed_page": 1},
        {"surface_index": 2, "surface_id": "s2", "bsb_stem": "bsb00023110_00022", "printed_page": 2},
    ]
    with pytest.raises(ValueError, match="conflicts"):
        resolve_surface_index_strict(
            {"surface_index": 1, "bsb_stem": "bsb00023110_00022"},
            pages,
        )
    bundle = {"entries": {
        "ddt-01-review-v2:z_newer": {
            "saved_utc": "2026-12-05T12:00:00Z",
            "grades": {"m1": {"grade": "pass"}},
            "meta": {"unit_id": "w_corr", "surface_index": 1},
        },
        "ddt-01-review-v2:a_older": {
            "saved_utc": "2026-12-01T12:00:00Z",
            "grades": {"m1": {"grade": "major"}},
            "meta": {"unit_id": "w_corr", "surface_index": 1},
        },
    }}
    matched = _bundle_pages_for_work(bundle, "w", pages=pages)
    assert matched[1]["grades"]["m1"]["grade"] == "pass"


def test_review3_manifest_duplicate_keys_and_windows_paths_rejected():
    from edition_pipeline.review_status import _assert_tracked_output_safe, _manifest_consistency_errors
    errs = _manifest_consistency_errors(
        {"works": [{"key": "a", "file": "a.mei", "editorial_status": "corrected", "review": None}]},
        {"works": [
            {"key": "a", "file": "a.mei", "editorial_status": "corrected", "review": None},
            {"key": "a", "file": "a.mei", "editorial_status": "corrected", "review": None},
        ]},
    )
    assert any("duplicate work keys in validation/works.json" in e for e in errs)
    with pytest.raises(ValueError, match="forbidden path"):
        _assert_tracked_output_safe({"path": r"C:\Users\egor\secret.mei"})
    with pytest.raises(ValueError, match="forbidden path"):
        _assert_tracked_output_safe({"path": r"validation\runs\local_review_state.json"})


def test_review3_calibration_nested_container_referenced_chord_and_symlink_out_dir(tmp_path: Path):
    import xml.etree.ElementTree as ET
    nested_xml = ET.fromstring(
        '<layer xmlns="http://www.music-encoding.org/ns/mei">'
        '  <beam xml:id="b1">'
        '    <tuplet xml:id="t1"><note xml:id="n1" pname="c" oct="4" dur="8"/><note xml:id="n2" pname="d" oct="4" dur="8"/></tuplet>'
        '    <note xml:id="n3" pname="e" oct="4" dur="8"/>'
        '  </beam>'
        '</layer>'
    )
    events = calib._timed_events(nested_xml)
    assert [e["el"].get("{http://www.w3.org/XML/1998/namespace}id") for e in events] == ["n1", "n2", "n3"]
    assert events[0]["container"] is events[1]["container"]
    assert events[1]["container"] is not events[2]["container"]

    tied_chord_mei = tmp_path / "tied_chord.mei"
    tied_chord_mei.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile><surface xml:id="s1"><graphic target="bsb00023110_00021.jpg"/></surface></facsimile>
    <body><mdiv><score>
      <scoreDef><staffGrp><staffDef n="1" clef.shape="G" clef.line="2"/></staffGrp></scoreDef>
      <section>
        <pb n="1" facs="#s1"/>
        <measure xml:id="m1" n="1">
          <staff n="1"><layer n="1">
            <chord xml:id="c1" dur="4">
              <note xml:id="n1" pname="c" oct="4"/>
              <note xml:id="n2" pname="e" oct="4"/>
            </chord>
            <note xml:id="n3" pname="c" oct="4" dur="4"/>
          </layer></staff>
          <tie xml:id="t1" startid="#n1" endid="#n3"/>
        </measure>
      </section>
    </score></mdiv></body>
  </music>
</mei>
""",
        encoding="utf-8",
    )
    cands = calib._collect_candidates(tied_chord_mei, "demo")
    missing_note_ids = {c["note_id"] for c in cands if c["error_type"] == "missing_note"}
    assert "n1" not in missing_note_ids
    assert "n3" not in missing_note_ids
    assert "n2" in missing_note_ids

    repo = tmp_path / "repo"
    (repo / "validation" / "runs" / "calibration").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = repo / "validation" / "runs" / "calibration" / "escape"
    link.symlink_to(outside)
    with pytest.raises(SystemExit, match="symlink"):
        calib._refuse_out_dir(link / "sub", repo)
