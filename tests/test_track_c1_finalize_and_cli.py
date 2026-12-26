"""Track C1: transactional finalization, work specs, docs, and edition CLI."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.documentation import (  # noqa: E402
    check_docs,
    render_changelog_stub,
    render_handoff_status,
    render_readme_tables,
    replace_marked_block,
    upsert_changelog_stub,
)
from edition_pipeline.receipts import verify_finalization_receipt  # noqa: E402
from edition_pipeline.work_spec import load_work_spec, validate_cross_page_ties  # noqa: E402
from test_pipeline_optimizations import write_stage2_round  # noqa: E402

MEI = "{http://www.music-encoding.org/ns/mei}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"


def _run_stdlib(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["python3", "-S", "-c", code],
        cwd=str(ROOT), capture_output=True, text=True,
    )


def test_python3_dash_s_stdlib_purity():
    proc = _run_stdlib(
        "import sys; sys.path.insert(0, 'scripts'); "
        "import edition_pipeline, edition_pipeline.site_catalog, edition_pipeline.work_spec, "
        "edition_pipeline.documentation, edition_pipeline.receipts, edition_pipeline.review_status, edition_cli; "
        "assert 'edition_pipeline.replay' not in sys.modules; "
        "assert 'edition_pipeline.finalize' not in sys.modules; "
        "assert 'verovio' not in sys.modules and 'PIL' not in sys.modules and 'lxml' not in sys.modules; "
        "print('STDLIB_OK')"
    )
    assert proc.returncode == 0, proc.stderr
    assert "STDLIB_OK" in proc.stdout
    for cmd in (
        ["python3", "-S", "scripts/edition_cli.py", "status", "--work", "part1_08_courante"],
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "measure", "part1_08_courante", "--measure", "1"],
        ["python3", "-S", "scripts/edition_cli.py", "docs", "summary"],
        ["python3", "-S", "scripts/edition_cli.py", "verify-plan"],
    ):
        cli = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
        assert cli.returncode == 0, cli.stderr
        payload = json.loads(cli.stdout)
        assert payload.get("ok") is True


def _page_mei(*, page: int, notes: list[dict], extra_ids: list[tuple[str, str]] | None = None) -> str:
    measures = []
    for idx, spec in enumerate(notes, start=1):
        nid = spec["id"]
        staff_attr = f' staff="{spec["staff"]}"' if spec.get("staff") else ""
        accid = f' accid="{spec["accid"]}"' if spec.get("accid") else ""
        if spec.get("chord"):
            body = (
                f'<chord xml:id="{nid}" dur="4"{staff_attr}>'
                + "".join(
                    f'<note xml:id="{nid}_n{i}" pname="{p}" oct="{o}" dur="4"/>'
                    for i, (p, o) in enumerate(spec["chord"], start=1)
                )
                + "</chord>"
            )
        else:
            body = f'<note xml:id="{nid}" pname="{spec["pname"]}" oct="{spec["oct"]}" dur="4"{staff_attr}{accid}/>'
        measures.append(
            f'<measure xml:id="m{page}_{idx}" n="{idx}" facs="#z{page}_{idx}">'
            f'<staff n="1"><layer n="1">{body if spec.get("on_staff", "1") == "1" else ""}</layer></staff>'
            f'<staff n="2"><layer n="1">{body if spec.get("on_staff", "1") == "2" else "<rest dur=\"4\"/>"}</layer></staff>'
            f"</measure>"
        )
    zones = "".join(
        f'<zone xml:id="z{page}_{idx}" type="measure" ulx="10" uly="{10+idx*20}" lrx="100" lry="{30+idx*20}"/>'
        for idx in range(1, len(notes) + 1)
    )
    extra = ""
    if extra_ids:
        extra = "".join(f'<note xml:id="{a}" pname="c" oct="4" dur="4"/>' for a, _b in extra_ids)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile>
      <surface xml:id="surface_{page}" n="1" ulx="0" uly="0" lrx="200" lry="200"
               corresp="https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/{page}">
        <graphic target="https://api.digitale-sammlungen.de/iiif/image/v2/bsb00023110_{page:05d}/full/full/0/default.jpg"
                 width="200" height="200"/>
        {zones}
      </surface>
    </facsimile>
    <body><mdiv><score>
      <scoreDef>
        <staffGrp symbol="brace">
          <staffDef n="1" lines="5" clef.shape="G" clef.line="2"><keySig sig="0"/><meterSig count="4" unit="4"/></staffDef>
          <staffDef n="2" lines="5" clef.shape="F" clef.line="4"><keySig sig="0"/><meterSig count="4" unit="4"/></staffDef>
        </staffGrp>
      </scoreDef>
      <section>
        {''.join(measures)}
        {extra}
      </section>
    </score></mdiv></body>
  </music>
</mei>
"""


def test_cross_page_ties_single_pass_remap_and_accid_ges(tmp_path):
    import assemble_work_mei as awm

    p1 = tmp_path / "bsb00023110_00041_stage3.mei"
    p2 = tmp_path / "bsb00023110_00042_stage3.mei"
    p1.write_text(_page_mei(page=41, notes=[
        {"id": "n_shared", "pname": "f", "oct": "4", "accid": "s"},
        {"id": "n_end", "pname": "g", "oct": "4"},
        {"id": "c_end", "chord": [("c", "4"), ("e", "4")]},
        {"id": "n_cross", "pname": "c", "oct": "3", "staff": "2", "on_staff": "1"},
    ]), encoding="utf-8")
    # Force colliding xml:id n_shared on page 2 so uniquify remaps it.
    p2.write_text(_page_mei(page=42, notes=[
        {"id": "n_shared", "pname": "g", "oct": "4"},
        {"id": "c_start", "chord": [("c", "4"), ("e", "4")]},
        {"id": "n_cross2", "pname": "c", "oct": "3", "staff": "2", "on_staff": "1"},
    ]), encoding="utf-8")
    # Put the tied start notes into the LAST measure of page 1 by rewriting: last notes already last measures.
    ties = [
        {"from_page": 41, "to_page": 42, "startid": "n_end", "endid": "n_shared", "staff": "1"},
        {"from_page": 41, "to_page": 42, "startid": "c_end", "endid": "c_start"},
        {"from_page": 41, "to_page": 42, "startid": "n_cross", "endid": "n_cross2", "staff": "2"},
    ]
    # n_end is not last measure. Rebuild pages so tied notes sit on the seam.
    p1.write_text(_page_mei(page=41, notes=[
        {"id": "n_shared", "pname": "c", "oct": "4"},
        {"id": "n_end", "pname": "g", "oct": "4", "accid": "s"},
    ]), encoding="utf-8")
    p2.write_text(_page_mei(page=42, notes=[
        {"id": "n_shared", "pname": "g", "oct": "4"},
        {"id": "n_later", "pname": "a", "oct": "4"},
    ]), encoding="utf-8")
    out = tmp_path / "work.mei"
    res = awm.assemble_work(
        work_key="tie_probe", title="Tie", catalogue="SSWV 0", pages=[41, 42],
        stage3_dir=tmp_path, out_path=out, input_meis=[p1, p2],
        cross_page_ties=[{"from_page": 41, "to_page": 42, "startid": "#n_end", "endid": "n_shared"}],
        assembly_date="2026-12-25",
    )
    assert res["cross_page_ties"] == 1
    root = ET.parse(out).getroot()
    ties_el = root.findall(f".//{MEI}tie")
    assert len(ties_el) == 1
    tie = ties_el[0]
    start = tie.get("startid")[1:]
    end = tie.get("endid")[1:]
    ids = {el.get(XML_ID) for el in root.iter() if el.get(XML_ID)}
    assert start in ids and end in ids
    start_el = next(el for el in root.iter() if el.get(XML_ID) == start)
    end_el = next(el for el in root.iter() if el.get(XML_ID) == end)
    assert start_el.get("accid") == "s"
    assert end_el.get("accid.ges") == "s"
    measure = None
    for m in root.findall(f".//{MEI}measure"):
        if any(t is tie or t.get(XML_ID) == tie.get(XML_ID) for t in m):
            measure = m
    parent_map = {c: p for p in root.iter() for c in p}
    parent = parent_map[tie]
    assert parent.tag.endswith("measure")
    # start note lives in that same ending measure of page A
    assert any(el.get(XML_ID) == start for el in parent.iter())


def test_cross_page_chord_and_cross_staff(tmp_path):
    import assemble_work_mei as awm

    p1 = tmp_path / "a.mei"
    p2 = tmp_path / "b.mei"
    p1.write_text(_page_mei(page=51, notes=[
        {"id": "c_end", "chord": [("f", "4"), ("a", "4")]},
    ]), encoding="utf-8")
    # Mark the F in the ending chord as F-sharp so CAMAT can propagate through note-level ties.
    p1.write_text(p1.read_text(encoding="utf-8").replace(
        '<note xml:id="c_end_n1" pname="f" oct="4" dur="4"/>',
        '<note xml:id="c_end_n1" pname="f" oct="4" dur="4"><accid accid="s"/></note>',
    ), encoding="utf-8")
    p2.write_text(_page_mei(page=52, notes=[
        {"id": "c_start", "chord": [("f", "4"), ("a", "4")]},
    ]), encoding="utf-8")
    out = tmp_path / "chords.mei"
    awm.assemble_work(
        work_key="chord_probe", title="C", catalogue="SSWV 0", pages=[51, 52],
        stage3_dir=tmp_path, out_path=out, input_meis=[p1, p2],
        cross_page_ties=[{"from_page": 51, "to_page": 52, "startid": "c_end", "endid": "c_start"}],
        assembly_date="2026-12-25",
    )
    chord_root = ET.parse(out).getroot()
    chord_ties = chord_root.findall(f".//{MEI}tie")
    assert len(chord_ties) == 2
    dest_f = next(
        el for el in chord_root.iter()
        if el.get(XML_ID) and str(el.get(XML_ID)).startswith("c_start") and el.get("pname") == "f"
    )
    assert dest_f.get("accid.ges") == "s"
    assert all(
        (tie.get("startid") or "").lstrip("#").startswith("c_end_n")
        and (tie.get("endid") or "").lstrip("#").startswith("c_start")
        for tie in chord_ties
    )
    p1.write_text(_page_mei(page=51, notes=[
        {"id": "n_cross", "pname": "c", "oct": "3", "staff": "2", "on_staff": "1"},
    ]), encoding="utf-8")
    p2.write_text(_page_mei(page=52, notes=[
        {"id": "n_cross2", "pname": "c", "oct": "3", "on_staff": "2"},
    ]), encoding="utf-8")
    out2 = tmp_path / "cross.mei"
    res = awm.assemble_work(
        work_key="cross_probe", title="C", catalogue="SSWV 0", pages=[51, 52],
        stage3_dir=tmp_path, out_path=out2, input_meis=[p1, p2],
        cross_page_ties=[{"from_page": 51, "to_page": 52, "startid": "n_cross", "endid": "n_cross2", "staff": "2"}],
        assembly_date="2026-12-25",
    )
    assert res["cross_page_tie_ids"]


def test_cross_page_tie_negative_cases(tmp_path):
    import assemble_work_mei as awm

    p1 = tmp_path / "a.mei"
    p2 = tmp_path / "b.mei"
    p3 = tmp_path / "c.mei"
    p1.write_text(_page_mei(page=61, notes=[
        {"id": "n1", "pname": "c", "oct": "4"},
        {"id": "n2", "pname": "d", "oct": "4"},
    ]), encoding="utf-8")
    p2.write_text(_page_mei(page=62, notes=[
        {"id": "n3", "pname": "e", "oct": "4"},
        {"id": "n4", "pname": "d", "oct": "4"},
    ]), encoding="utf-8")
    p3.write_text(_page_mei(page=63, notes=[{"id": "n5", "pname": "d", "oct": "4"}]), encoding="utf-8")

    with pytest.raises(ValueError, match="consecutive"):
        validate_cross_page_ties(
            [{"from_page": 61, "to_page": 63, "startid": "n2", "endid": "n5"}],
            pages=[61, 62, 63],
        )
    with pytest.raises(ValueError, match="last measure"):
        awm.assemble_work(
            work_key="neg", title="N", catalogue="SSWV 0", pages=[61, 62],
            stage3_dir=tmp_path, out_path=tmp_path / "n1.mei", input_meis=[p1, p2],
            cross_page_ties=[{"from_page": 61, "to_page": 62, "startid": "n1", "endid": "n3"}],
            assembly_date="2026-12-25",
        )
    with pytest.raises(ValueError, match="pitch mismatch"):
        awm.assemble_work(
            work_key="neg", title="N", catalogue="SSWV 0", pages=[61, 62],
            stage3_dir=tmp_path, out_path=tmp_path / "n2.mei", input_meis=[p1, p2],
            cross_page_ties=[{"from_page": 61, "to_page": 62, "startid": "n2", "endid": "n3"}],
            assembly_date="2026-12-25",
        )
    staff_a = tmp_path / "staff_a.mei"
    staff_b = tmp_path / "staff_b.mei"
    staff_a.write_text(_page_mei(page=61, notes=[{"id": "n2", "pname": "d", "oct": "4"}]), encoding="utf-8")
    staff_b.write_text(_page_mei(page=62, notes=[{"id": "n4", "pname": "d", "oct": "4", "on_staff": "2"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="staff"):
        awm.assemble_work(
            work_key="neg", title="N", catalogue="SSWV 0", pages=[61, 62],
            stage3_dir=tmp_path, out_path=tmp_path / "n3.mei", input_meis=[staff_a, staff_b],
            cross_page_ties=[{"from_page": 61, "to_page": 62, "startid": "n2", "endid": "n4"}],
            assembly_date="2026-12-25",
        )
    dup = tmp_path / "dup.mei"
    text = _page_mei(page=61, notes=[{"id": "same", "pname": "c", "oct": "4"}])
    text = text.replace('xml:id="m61_1"', 'xml:id="same"')
    dup.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate xml:id"):
        awm.assemble_work(
            work_key="neg", title="N", catalogue="SSWV 0", pages=[61],
            stage3_dir=tmp_path, out_path=tmp_path / "n4.mei", input_meis=[dup],
            assembly_date="2026-12-25",
        )
    with pytest.raises(ValueError, match="Duplicate cross-page tie id"):
        validate_cross_page_ties(
            [
                {"id": "t1", "from_page": 61, "to_page": 62, "startid": "a", "endid": "b"},
                {"id": "t1", "from_page": 61, "to_page": 62, "startid": "c", "endid": "d"},
            ],
            pages=[61, 62],
        )
    with pytest.raises(ValueError, match="Duplicate cross-page tie endpoints"):
        validate_cross_page_ties(
            [
                {"from_page": 61, "to_page": 62, "startid": "a", "endid": "b"},
                {"from_page": 61, "to_page": 62, "startid": "a", "endid": "b"},
            ],
            pages=[61, 62],
        )
    spec = tmp_path / "work_spec.json"
    spec.write_text(json.dumps({
        "work_key": "k", "work_id": "k", "label": "L", "title": "T", "catalogue": "SSWV 1",
        "pages": [61, 62], "stage3_dir": str(tmp_path),
        "cross_page_ties": [], "cross_page_ties_file": "cross_page_ties.json",
    }), encoding="utf-8")
    (tmp_path / "cross_page_ties.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="not both"):
        load_work_spec(spec)


def _stage_fake_repo(tmp_path: Path) -> tuple[Path, dict, Path, bytes]:
    real_s3 = ROOT / "validation/runs/part1_08_courante/stage3/bsb00023110_00076_stage3.mei"
    if not real_s3.is_file():
        pytest.skip("Real Part I Courante Stage 3 MEI not present")
    fake_root = tmp_path / "repo"
    (fake_root / "scripts").mkdir(parents=True)
    (fake_root / "validation").mkdir()
    (fake_root / "site").mkdir()
    (fake_root / "01_scheidt_tabulatura_nova_final").mkdir()
    s3_dir = fake_root / "stage3"
    s3_dir.mkdir()
    raw = real_s3.read_bytes()
    (s3_dir / "bsb00023110_00076_stage3.mei").write_bytes(raw)
    shutil.copyfile(ROOT / "scripts/build_site.py", fake_root / "scripts/build_site.py")
    for site_file in ("index.html", "viewer.css", "viewer.js", "player.js", "sound-choice.js", "tempo-map.js"):
        shutil.copyfile(ROOT / "site" / site_file, fake_root / "site" / site_file)
    empty = {"format_version": 1, "review_only": True, "works": []}
    (fake_root / "validation/editorial-works.json").write_text(json.dumps(empty, indent=2), encoding="utf-8")
    (fake_root / "validation/works.json").write_text(json.dumps(empty, indent=2), encoding="utf-8")
    spec = {
        "work_key": "part2_99_courante_smoke",
        "work_id": "part2_99",
        "label": "Part II, No. 99",
        "title": "Courante (Smoke Test)",
        "catalogue": "SSWV 999",
        "pages": [76],
        "stage3_dir": str(s3_dir),
        "staff_roles": {"1": "organ_upper", "2": "organ_lower"},
        "assembly_date": "2026-12-25",
    }
    stage0 = fake_root / "stage0.mei"
    stage0.write_bytes(raw)
    s2_dir = fake_root / "stage2"
    unit = "bsb00023110_00076"
    round_output, summary = write_stage2_round(fake_root, s2_dir, unit, stage0, raw)
    from ai_editorial_loop import stage2_workflow_common as s2c
    s2c.finalize_page_stage2(
        s2_dir, bsb_stem=unit, unit_stem=unit, page_num=76, stage0_mei=stage0, model="test",
        root=fake_root, current_mei=round_output, history=[summary], last_summary=summary,
        active_systems=[], noop_stopped_systems=set(),
    )
    return fake_root, spec, s3_dir, raw


def test_finalize_e2e_receipt_and_idempotent(tmp_path):
    from edition_pipeline.finalize import finalize_work

    fake_root, spec, s3_dir, raw = _stage_fake_repo(tmp_path)
    dry = finalize_work(spec, root=fake_root, dry_run=True, skip_reports=True, update_review_status=False, update_provenance=False)
    assert dry["dry_run"] is True
    assert not (fake_root / "01_scheidt_tabulatura_nova_final/part2_99_courante_smoke_corr.mei").exists()
    out = finalize_work(
        spec, root=fake_root, skip_reports=True, site_out=tmp_path / "_site_out",
        update_review_status=False, update_provenance=False,
    )
    mei = Path(out["output_mei"])
    assert mei.is_file()
    assert (fake_root / "validation/site-works.json").is_file()
    receipt = s3_dir / "part2_99_courante_smoke_finalization_receipt.json"
    assert receipt.is_file()
    verify_finalization_receipt(receipt, root=fake_root)
    first = mei.read_bytes()
    assembled = ET.parse(mei).getroot()
    note = next(el for el in assembled.iter() if el.tag.endswith("note") and el.get("pname") and el.get(XML_ID))
    spec_ops = dict(spec)
    spec_ops["work_level_ops"] = [{
        "op": "set_pitch", "note_id": note.get(XML_ID), "pname": note.get("pname"), "oct": note.get("oct"),
    }]
    out_ops = finalize_work(
        spec_ops, root=fake_root, skip_reports=True, skip_site=True,
        update_review_status=False, update_provenance=False,
    )
    ops_bytes = Path(out_ops["output_mei"]).read_bytes()
    ledger = s3_dir / "editorial_ledger.jsonl"
    assert ledger.is_file()
    first_ledger = ledger.read_text(encoding="utf-8")
    out_ops2 = finalize_work(
        spec_ops, root=fake_root, skip_reports=True, skip_site=True,
        update_review_status=False, update_provenance=False,
    )
    assert ledger.read_text(encoding="utf-8") == first_ledger
    assert Path(out_ops2["output_mei"]).read_bytes() == ops_bytes
    from edition_pipeline.replay import apply_and_record_ledger_ops
    chained = apply_and_record_ledger_ops(
        Path(out_ops2["output_mei"]),
        [{
            "op": "set_pitch",
            "note_id": note.get(XML_ID),
            "pname": note.get("pname"),
            "oct": note.get("oct"),
        }],
        ledger_path=ledger,
        work_key=spec["work_key"],
        unit_id=spec["work_key"],
        target_scope="work",
        stage="finalize",
        classification="manual_patch",
        author="test",
    )
    assert chained.get("ops_applied") == 1
    out2 = finalize_work(
        spec, root=fake_root, skip_reports=True, skip_site=True,
        update_review_status=False, update_provenance=False,
    )
    assert Path(out2["output_mei"]).read_bytes() == first
    assert (s3_dir / "bsb00023110_00076_stage3.mei").read_bytes() == raw


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    snap: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            snap[rel] = None
        elif path.is_file():
            snap[rel] = path.read_bytes()
        elif path.is_dir():
            snap[rel + "/"] = b""
    return snap


def test_finalize_rollback_after_injected_failures(tmp_path, monkeypatch):
    from edition_pipeline.finalize import finalize_work
    import edition_pipeline.finalize as fin

    fake_root, spec, s3_dir, raw = _stage_fake_repo(tmp_path)
    site = fake_root / "_site"
    site.mkdir()
    (site / "marker.txt").write_text("keep-me", encoding="utf-8")
    (fake_root / "README.md").write_text(
        "<!-- GENERATED:README_SUMMARY:START -->\nold\n<!-- GENERATED:README_SUMMARY:END -->\n"
        "<!-- GENERATED:README_TABLES:START -->\nold\n<!-- GENERATED:README_TABLES:END -->\n",
        encoding="utf-8",
    )
    (fake_root / "CHANGELOG.md").write_text(
        "<!-- GENERATED:CHANGELOG_STUBS:START -->\n<!-- GENERATED:CHANGELOG_STUBS:END -->\n",
        encoding="utf-8",
    )
    assembled = ET.fromstring((s3_dir / "bsb00023110_00076_stage3.mei").read_bytes())
    note = next(el for el in assembled.iter() if el.tag.endswith("note") and el.get("pname") and el.get(XML_ID))
    spec_ops = dict(spec)
    spec_ops["work_level_ops"] = [{
        "op": "set_pitch", "note_id": note.get(XML_ID), "pname": note.get("pname"), "oct": note.get("oct"),
    }]

    render_calls = []

    def fake_run(cmd, **kwargs):
        class P:
            returncode = 0
            stdout = ""
            stderr = ""
        joined = " ".join(str(c) for c in cmd)
        if "refresh_editorial_reports.py" in joined:
            mei = fake_root / "01_scheidt_tabulatura_nova_final/part2_99_courante_smoke_corr.mei"
            csv = mei.with_name(mei.stem + "_consistency_report.csv")
            csv.write_text("new-report\n", encoding="utf-8")
            (fake_root / "validation/editorial-reports.json").write_text("{\"works\":[]}\n", encoding="utf-8")
        if "render_3pane_review.py" in joined:
            render_calls.append(list(cmd))
            assert "--all-pages" in cmd
            assert "--out-dir" in cmd
            assert "--render-dir" in cmd
            assert "--work-key" in cmd
            assert "--staff-roles" in cmd
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            work_key = cmd[cmd.index("--work-key") + 1]
            renders = Path(cmd[cmd.index("--render-dir") + 1])
            renders.mkdir(parents=True, exist_ok=True)
            (renders / "bar.png").write_bytes(b"png")
            pages = spec_ops.get("pages") or [76]
            for idx, page_no in enumerate(pages, start=1):
                html = out_dir / f"review_{work_key}_p{idx:02d}_{int(page_no):05d}.html"
                html.write_text("<html></html>", encoding="utf-8")
                html.with_suffix(".meta.json").write_text("{}\n", encoding="utf-8")
        elif "--out" in cmd:
            out = Path(cmd[cmd.index("--out") + 1])
            out.write_text("<html></html>", encoding="utf-8")
            renders = out.parent / f"{out.stem}_edited_renders"
            renders.mkdir(exist_ok=True)
            (renders / "bar.png").write_bytes(b"png")
        return P()

    monkeypatch.setattr(fin.subprocess, "run", fake_run)
    before = _tree_snapshot(fake_root)
    for step in ("promote_mei", "promote_manifests", "refresh_reports", "build_site", "ledger_commit", "write_receipt"):
        with pytest.raises(RuntimeError, match="Injected failure"):
            finalize_work(
                spec_ops, root=fake_root, skip_reports=False, skip_site=False,
                site_out=site, render_review=True,
                update_review_status=True, update_provenance=False, update_docs=True,
                skip_gate=True, skip_replay_gate=True, skip_position_gate=True,
                _fail_after_step=step,
            )
        assert _tree_snapshot(fake_root) == before
        assert (site / "marker.txt").read_text(encoding="utf-8") == "keep-me"
        assert not (fake_root / "01_scheidt_tabulatura_nova_final/part2_99_courante_smoke_corr.mei").exists()
        assert not (s3_dir / "part2_99_courante_smoke_finalization_receipt.json").exists()
        html = s3_dir / "review_part2_99_courante_smoke_p01_00076.html"
        assert not html.exists()
        assert not html.with_suffix(".meta.json").exists()
        assert not (s3_dir / "part2_99_courante_smoke_work_edited_renders").exists()


def test_all_rest_collisions_reported_together(monkeypatch, tmp_path):
    from edition_pipeline import finalize as fin

    fake_root, spec, s3_dir, raw = _stage_fake_repo(tmp_path)

    def fake_opt(path):
        data = Path(path).read_bytes() if Path(path).is_file() else path
        return data if isinstance(data, (bytes, bytearray)) else Path(path).read_bytes(), {
            "total_rendered_rests": 2, "ho_edits": 0, "loc_edits": 0, "outside_staff_after": 0,
        }

    collisions = [
        {"measure_id": "m1", "rest_id": "r1", "staff_n": "1", "layer_n": None, "collider_kind": "stem", "collider_owner": "n1"},
        {"measure_id": "m2", "rest_id": "r2", "staff_n": "2", "layer_n": None, "collider_kind": "note", "collider_owner": "n2"},
        {"measure_id": "m3", "rest_id": "r3", "staff_n": "1", "layer_n": None, "collider_kind": "stem", "collider_owner": "n3"},
        {"measure_id": "m4", "rest_id": "r4", "staff_n": "2", "layer_n": None, "collider_kind": "note", "collider_owner": "n4"},
    ]
    monkeypatch.setattr(fin, "count_exact_svg_rest_collisions", lambda _src: list(collisions))
    import fix_rest_placements
    monkeypatch.setattr(fix_rest_placements, "optimize_rest_placements", fake_opt)
    with pytest.raises(RuntimeError, match="4 exact SVG rest collision") as exc:
        fin.finalize_work(
            spec, root=fake_root, skip_reports=True, skip_site=True, skip_gate=True,
            update_review_status=False, update_provenance=False,
        )
    msg = str(exc.value)
    assert "r1" in msg and "r2" in msg and "r3" in msg and "r4" in msg


def test_publish_work_render_review_no_nameerror(tmp_path, monkeypatch):
    import publish_work as pw

    fake_root, spec, s3_dir, raw = _stage_fake_repo(tmp_path)

    render_calls = []

    def fake_run(cmd, **kwargs):
        class P:
            returncode = 0
            stdout = ""
            stderr = ""
        joined = " ".join(str(c) for c in cmd)
        if "render_3pane_review.py" in joined:
            render_calls.append(list(cmd))
            assert "--all-pages" in cmd
            assert "--out-dir" in cmd
            assert "--render-dir" in cmd
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            work_key = cmd[cmd.index("--work-key") + 1]
            renders = Path(cmd[cmd.index("--render-dir") + 1])
            renders.mkdir(parents=True, exist_ok=True)
            (renders / "bar.png").write_bytes(b"png")
            pages = spec.get("pages") or [76]
            for idx, page_no in enumerate(pages, start=1):
                html = out_dir / f"review_{work_key}_p{idx:02d}_{int(page_no):05d}.html"
                html.write_text("<html></html>", encoding="utf-8")
                html.with_suffix(".meta.json").write_text("{}\n", encoding="utf-8")
        elif "--out" in cmd:
            Path(cmd[cmd.index("--out") + 1]).write_text("<html></html>", encoding="utf-8")
        return P()

    monkeypatch.setattr(pw, "finalize_work", pw.finalize_work)
    import subprocess as sp
    monkeypatch.setattr(sp, "run", fake_run)
    # Patch the subprocess used inside finalize.
    import edition_pipeline.finalize as fin
    monkeypatch.setattr(fin.subprocess, "run", fake_run)
    try:
        pw.publish_work(spec, root=fake_root, skip_reports=True, skip_site=True, render_review=True)
    except NameError as exc:
        pytest.fail(f"render_review raised NameError: {exc}")
    assert len(render_calls) == 1
    html = s3_dir / "review_part2_99_courante_smoke_p01_00076.html"
    assert html.is_file()
    assert html.with_suffix(".meta.json").is_file()
    assert (s3_dir / "part2_99_courante_smoke_work_edited_renders").is_dir()


def test_documentation_markers_and_changelog(tmp_path):
    unmarked = "hello\n"
    text, changed = replace_marked_block(unmarked, "README_SUMMARY", "body")
    assert text == unmarked and changed is False
    marked = "A\n<!-- GENERATED:README_SUMMARY:START -->\nold\n<!-- GENERATED:README_SUMMARY:END -->\nB\n"
    new, changed = replace_marked_block(marked, "README_SUMMARY", "fresh")
    assert changed and "fresh" in new and new.startswith("A\n") and new.endswith("B\n")
    with pytest.raises(ValueError):
        replace_marked_block(marked + "<!-- GENERATED:README_SUMMARY:START -->\n", "README_SUMMARY", "x")
    with pytest.raises(ValueError):
        replace_marked_block("<!-- GENERATED:README_SUMMARY:END -->\n<!-- GENERATED:README_SUMMARY:START -->\n", "README_SUMMARY", "x")
    nested = (
        "<!-- GENERATED:README_SUMMARY:START -->\n"
        "<!-- GENERATED:OTHER:START -->\n"
        "<!-- GENERATED:README_SUMMARY:END -->\n"
    )
    with pytest.raises(ValueError, match="Nested"):
        replace_marked_block(nested, "README_SUMMARY", "x")

    repo = tmp_path / "docsrepo"
    shutil.copytree(ROOT / "validation", repo / "validation", ignore=shutil.ignore_patterns("runs"))
    (repo / "01_scheidt_tabulatura_nova_final").symlink_to(ROOT / "01_scheidt_tabulatura_nova_final")
    (repo / "README.md").write_text(
        "<!-- GENERATED:README_SUMMARY:START -->\n\n<!-- GENERATED:README_SUMMARY:END -->\n"
        "<!-- GENERATED:README_TABLES:START -->\n\n<!-- GENERATED:README_TABLES:END -->\n",
        encoding="utf-8",
    )
    (repo / "CHANGELOG.md").write_text(
        "<!-- GENERATED:CHANGELOG_STUBS:START -->\n<!-- GENERATED:CHANGELOG_STUBS:END -->\n",
        encoding="utf-8",
    )
    from edition_pipeline.documentation import sync_docs
    sync_docs(repo, include_handoff=True)
    report = check_docs(repo, include_handoff=True)
    assert report["ok"] is True
    stub = render_changelog_stub("part1_08_courante", root=repo)
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    once = upsert_changelog_stub(text, "part1_08_courante", stub)
    twice = upsert_changelog_stub(once, "part1_08_courante", stub)
    assert once.count("part1_08_courante_corr.mei") == 1
    assert twice.count("part1_08_courante_corr.mei") == 1
    tables = render_readme_tables(repo)
    assert "00076" in tables or "00025" in tables
    block = render_handoff_status(repo)
    assert len(block.encode("utf-8")) <= 1000
    report_ci = check_docs(repo, include_handoff=True)
    assert report_ci["ok"] is True
    assert not (repo / "HANDOFF.md").exists()
    assert not any(item.startswith("HANDOFF.md") for item in report_ci["errors"] + report_ci["checked"] + report_ci["unmarked"])


def test_cli_inspect_boundary_changes_history_and_crop(tmp_path):
    mei = ROOT / "01_scheidt_tabulatura_nova_final/part1_08_courante_corr.mei"
    echo = ROOT / "01_scheidt_tabulatura_nova_final/part2_02_echo_ad_manuale_duplex_corr.mei"
    proc = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "measure", str(echo), "--measure", "57"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    staff2 = next(row for row in payload["entering_context"] if str(row["staff"]) == "2")
    assert staff2["clef"].startswith("C3")

    # Adjacent page MEIs: split assembled courante is single page; use two synthetic files.
    a = tmp_path / "a.mei"
    b = tmp_path / "b.mei"
    a.write_text(_page_mei(page=41, notes=[{"id": "n_end", "pname": "g", "oct": "4"}]), encoding="utf-8")
    b.write_text(_page_mei(page=42, notes=[{"id": "n_start", "pname": "g", "oct": "4"}]), encoding="utf-8")
    bound = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "boundary", str(a), str(b)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert bound.returncode == 0, bound.stderr
    cand = json.loads(bound.stdout)["candidate_cross_page_ties"]
    assert cand and cand[0]["startid"] == "n_end"

    changed = tmp_path / "changed.mei"
    changed.write_bytes(mei.read_bytes().replace(b'n="1"', b'n="1"', 1))
    ch = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "changes", str(mei), str(mei)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert ch.returncode == 0
    assert json.loads(ch.stdout)["canonical_equal"] is True

    ledger = tmp_path / "editorial_ledger.jsonl"
    from edition_pipeline.ledger import append_ledger_entry
    append_ledger_entry(
        ledger, work_key="w", unit_id="u", target_scope="page", stage="stage3",
        classification="test", author="test", expected_input_sha256="a" * 64,
        output_sha256="b" * 64, ops=[{"op": "set_pitch", "note_id": "n", "pname": "c", "oct": "4"}],
    )
    hist = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "history", str(ledger)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert hist.returncode == 0, hist.stderr
    assert json.loads(hist.stdout)["entry_count"] == 1

    scan = ROOT / "01_scheidt_tabulatura_nova_bsb00023110/img/bsb00023110_00076.jpg"
    if scan.is_file():
        out = tmp_path / "crop.png"
        crop = subprocess.run(
            [sys.executable, "scripts/edition_cli.py", "crop", "part1_08_courante", "--measure", "1", "--out", str(out)],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert crop.returncode == 0, crop.stderr
        assert out.is_file() and out.stat().st_size > 0
        out2 = tmp_path / "crop_ruler.png"
        crop2 = subprocess.run(
            [sys.executable, "scripts/edition_cli.py", "crop", "part1_08_courante", "--measure", "1",
             "--out", str(out2), "--with-ruler"],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert crop2.returncode == 0, crop2.stderr
        assert out2.is_file() and out2.stat().st_size > 0


def test_cli_patch_and_verify_plan(tmp_path):
    src = ROOT / "01_scheidt_tabulatura_nova_final/part1_08_courante_corr.mei"
    mei = tmp_path / "work.mei"
    mei.write_bytes(src.read_bytes())
    root = ET.parse(mei).getroot()
    note = next(el for el in root.iter() if el.tag.endswith("note") and el.get("pname"))
    ops = tmp_path / "ops.json"
    ops.write_text(json.dumps([{"op": "set_pitch", "note_id": note.get(XML_ID), "pname": note.get("pname"), "oct": note.get("oct")}]), encoding="utf-8")
    before = mei.read_bytes()
    val = subprocess.run(
        [sys.executable, "scripts/edition_cli.py", "patch", "validate", str(mei), "--ops", str(ops)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert val.returncode == 0, val.stderr
    assert mei.read_bytes() == before
    val_payload = json.loads(val.stdout)
    assert val_payload.get("measure_ids_touched")
    denied = subprocess.run(
        [sys.executable, "scripts/edition_cli.py", "patch", "apply", str(mei), "--ops", str(ops)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert denied.returncode != 0
    ledger = tmp_path / "editorial_ledger.jsonl"
    applied = subprocess.run(
        [sys.executable, "scripts/edition_cli.py", "patch", "apply", str(mei), "--ops", str(ops),
         "--ledger", str(ledger), "--work-key", "part1_08_courante", "--unit-id", "work"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert applied.returncode == 0, applied.stderr + applied.stdout
    assert ledger.is_file()
    stage_mei = tmp_path / "bsb00023110_00076_stage3.mei"
    stage_mei.write_bytes(src.read_bytes())
    stage_ledger = tmp_path / "stage_ledger.jsonl"
    inferred = subprocess.run(
        [sys.executable, "scripts/edition_cli.py", "patch", "apply", str(stage_mei), "--ops", str(ops),
         "--ledger", str(stage_ledger), "--work-key", "part1_08_courante"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert inferred.returncode == 0, inferred.stderr + inferred.stdout
    inferred_payload = json.loads(inferred.stdout)
    assert inferred_payload["work_key"] == "part1_08_courante"
    assert inferred_payload["unit_id"] == "bsb00023110_00076"
    from edition_pipeline.ledger import verify_ledger_chain
    entry = verify_ledger_chain(stage_ledger)[-1]
    assert entry["work_key"] == "part1_08_courante"
    assert entry["unit_id"] == "bsb00023110_00076"
    ambiguous = tmp_path / "part1_14_canones_aliquot" / "stage3"
    ambiguous.mkdir(parents=True)
    amb_mei = ambiguous / "bsb00023110_00090_stage3.mei"
    amb_mei.write_bytes(src.read_bytes())
    denied_amb = subprocess.run(
        [sys.executable, "scripts/edition_cli.py", "patch", "apply", str(amb_mei), "--ops", str(ops),
         "--ledger", str(ambiguous / "editorial_ledger.jsonl")],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert denied_amb.returncode != 0
    assert "work-key" in ((denied_amb.stderr or "") + (denied_amb.stdout or "")).lower() or "work_key" in ((denied_amb.stderr or "") + (denied_amb.stdout or ""))

    plan = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "verify-plan"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert plan.returncode == 0, plan.stderr
    payload = json.loads(plan.stdout)
    assert payload["git_commit_template"] != payload["git_push_command"]
    assert "&&" not in payload["git_commit_template"]
    assert payload["git_push_command"] == "git push"


def test_verify_plan_classifies_renames_untracked_and_mei_only(monkeypatch):
    import argparse
    import edition_cli

    def plan_for(files):
        monkeypatch.setattr(edition_cli, "_git_paths", lambda *a, **k: files)
        return edition_cli.cmd_verify_plan(argparse.Namespace(root=None, base=None, staged=False))

    rename = plan_for(["scripts/build_site.py", "docs/build_site.md"])
    assert "scripts/build_site.py" in rename["files"]
    assert "docs/build_site.md" in rename["files"]
    assert rename["full_suite_required"] is True

    untracked = plan_for(["scripts/new_helper.py"])
    assert untracked["full_suite_required"] is True
    assert any("pytest -q tests" in cmd and "test_attribute_whitespace" not in cmd for cmd in untracked["commands"])

    mei_only = plan_for(["01_scheidt_tabulatura_nova_final/part1_08_courante_corr.mei"])
    assert mei_only["full_suite_required"] is False
    joined = " ".join(mei_only["commands"])
    assert "tests/test_attribute_whitespace.py" in joined
    assert "tests/test_build_site.py" in joined
    assert "tests/test_track_a3_release_gates.py" in joined
    assert "build_review_status.py --verify-offline" in joined
    assert "export_provenance.py --verify-offline" in joined
    assert "validate_corpus.py --mode review" in joined
    assert mei_only["git_commit_template"] != mei_only["git_push_command"]
    assert "&&" not in mei_only["git_commit_template"]
    assert "&&" not in mei_only["git_push_command"]
    unknown_only = plan_for(["notes.txt"])
    assert unknown_only["categories"]["unknown"] == ["notes.txt"]
    assert unknown_only["categories"]["code"] == []
    assert unknown_only["full_suite_required"] is True


def _find_event(payload, xml_id):
    for staff in payload["staves"]:
        for layer in staff["layers"]:
            stack = list(layer["events"])
            while stack:
                ev = stack.pop()
                if ev.get("xml_id") == xml_id:
                    return ev
                stack.extend(ev.get("events") or [])
                stack.extend(ev.get("notes") or [])
    return None


def test_round2_spec_assembly_docs_cli_and_finalize_guards(tmp_path):
    import assemble_work_mei as awm
    from edition_pipeline.finalize import finalize_work
    from edition_pipeline.work_spec import load_work_spec

    # Receipt destination guards.
    fake_root, spec, s3_dir, raw = _stage_fake_repo(tmp_path / "guards")
    receipt_dir = tmp_path / "receipt_dir"
    receipt_dir.mkdir()
    (receipt_dir / "keep.txt").write_text("stay", encoding="utf-8")
    with pytest.raises(ValueError, match="regular file"):
        finalize_work(spec, root=fake_root, dry_run=True, receipt_out=receipt_dir, skip_reports=True, update_review_status=False, update_provenance=False)
    assert (receipt_dir / "keep.txt").read_text(encoding="utf-8") == "stay"
    out_mei = fake_root / "01_scheidt_tabulatura_nova_final/part2_99_courante_smoke_corr.mei"
    with pytest.raises(ValueError, match="aliases|collide"):
        finalize_work(spec, root=fake_root, dry_run=True, receipt_out=out_mei, skip_reports=True, update_review_status=False, update_provenance=False)
    with pytest.raises(ValueError, match="aliases|collide"):
        finalize_work(
            spec, root=fake_root, dry_run=True,
            receipt_out=s3_dir / "bsb00023110_00076_stage3.mei",
            skip_reports=True, update_review_status=False, update_provenance=False,
        )

    # Explicit file selectors and CLI overrides.
    ties = tmp_path / "cross_page_ties.json"
    ties.write_text("[]", encoding="utf-8")
    ops = tmp_path / "work_ops.json"
    ops.write_text("[]", encoding="utf-8")
    spec_path = tmp_path / "work_spec.json"
    payload = dict(spec)
    payload["cross_page_ties_file"] = str(ties)
    payload["work_ops_file"] = str(ops)
    spec_path.write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_work_spec(spec_path, root=fake_root)
    assert "cross_page_ties_file" not in loaded
    assert "work_ops_file" not in loaded
    cli = subprocess.run(
        [sys.executable, "scripts/finalize_work.py", "--spec", str(spec_path),
         "--cross-page-ties", str(ties), "--work-ops", str(ops), "--dry-run", "--root", str(fake_root),
         "--skip-reports", "--skip-site", "--skip-review-status", "--skip-provenance",
         "--skip-gate", "--skip-replay-gate", "--skip-position-gate"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert cli.returncode == 0, cli.stderr + cli.stdout
    with pytest.raises(ValueError):
        load_work_spec({**spec, "pages": [76.5]}, root=fake_root)
    with pytest.raises(ValueError, match="canonical"):
        validate_cross_page_ties([{"from_page": 41, "to_page": 42, "startid": "a", "endid": "b", "staff": "01"}], pages=[41, 42])
    with pytest.raises(ValueError, match="assembly_date"):
        load_work_spec({**spec, "assembly_date": "2026-02-30"}, root=fake_root)

    p1 = tmp_path / "p109.mei"
    p2 = tmp_path / "p110.mei"
    p3 = tmp_path / "p111.mei"
    p1.write_text(_page_mei(page=109, notes=[{"id": "n1", "pname": "c", "oct": "4"}]), encoding="utf-8")
    p2.write_text(_page_mei(page=110, notes=[{"id": "n2", "pname": "c", "oct": "4"}]), encoding="utf-8")
    p3.write_text(_page_mei(page=111, notes=[{"id": "n3", "pname": "c", "oct": "4"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="consecutive"):
        awm.assemble_work(
            work_key="neg", title="N", catalogue="SSWV 0", pages=[109, 110, 111],
            stage3_dir=tmp_path, out_path=tmp_path / "skip.mei", input_meis=[p1, p2, p3],
            cross_page_ties=[{"from_page": 109, "to_page": 111, "startid": "n1", "endid": "n3"}],
            assembly_date="2026-12-25",
        )
    rest_a = tmp_path / "resta.mei"
    rest_b = tmp_path / "restb.mei"
    rest_a.write_text(_page_mei(page=41, notes=[{"id": "n_end", "pname": "g", "oct": "4"}]).replace(
        '<note xml:id="n_end" pname="g" oct="4" dur="4"/>',
        '<note xml:id="n_end" pname="g" oct="4" dur="4"/><rest xml:id="r_end" dur="4"/>',
        1,
    ), encoding="utf-8")
    rest_b.write_text(_page_mei(page=42, notes=[{"id": "n_start", "pname": "g", "oct": "4"}]), encoding="utf-8")
    with pytest.raises(ValueError, match="time-consuming"):
        awm.assemble_work(
            work_key="neg", title="N", catalogue="SSWV 0", pages=[41, 42],
            stage3_dir=tmp_path, out_path=tmp_path / "resttie.mei", input_meis=[rest_a, rest_b],
            cross_page_ties=[{"from_page": 41, "to_page": 42, "startid": "n_end", "endid": "n_start"}],
            assembly_date="2026-12-25",
        )
    bound = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "boundary", str(rest_a), str(rest_b)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert bound.returncode == 0, bound.stderr
    assert json.loads(bound.stdout)["candidate_cross_page_ties"] == []

    # Re-finalization review hash protection.
    first = finalize_work(spec, root=fake_root, skip_reports=True, skip_site=True, update_review_status=False, update_provenance=False)
    mei = Path(first["output_mei"])
    digest = __import__("hashlib").sha256(mei.read_bytes()).hexdigest()
    editorial = json.loads((fake_root / "validation/editorial-works.json").read_text(encoding="utf-8"))
    editorial["works"][0]["editorial_status"] = "corrected"
    editorial["works"][0]["review"] = {"reviewer": "Egor Polyakov", "input_sha256": digest}
    (fake_root / "validation/editorial-works.json").write_text(json.dumps(editorial, indent=2), encoding="utf-8")
    works = json.loads((fake_root / "validation/works.json").read_text(encoding="utf-8"))
    works["works"][0]["editorial_status"] = "corrected"
    works["works"][0]["review"] = {"reviewer": "Egor Polyakov", "input_sha256": digest}
    (fake_root / "validation/works.json").write_text(json.dumps(works, indent=2), encoding="utf-8")
    note = next(el for el in ET.parse(mei).getroot().iter() if el.tag.endswith("note") and el.get("pname") and el.get(XML_ID))
    changed = dict(spec)
    changed["work_level_ops"] = [{"op": "set_pitch", "note_id": note.get(XML_ID), "pname": "d" if note.get("pname") != "d" else "e", "oct": note.get("oct")}]
    with pytest.raises(RuntimeError, match="review.input_sha256"):
        finalize_work(changed, root=fake_root, skip_reports=True, skip_site=True, update_review_status=False, update_provenance=False)
    changed["editorial_status"] = "ai-audited-pending-human-review"
    reopened = finalize_work(changed, root=fake_root, skip_reports=True, skip_site=True, update_review_status=False, update_provenance=False)
    saved = json.loads((fake_root / "validation/editorial-works.json").read_text(encoding="utf-8"))["works"][0]
    assert saved.get("review") in (None, {})
    assert saved.get("prior_review", {}).get("input_sha256") == digest
    assert Path(reopened["output_mei"]).is_file()

    # Docs render both README blocks after promotion.
    docs_root, docs_spec, _s3, _raw = _stage_fake_repo(tmp_path / "docs")
    (docs_root / "README.md").write_text(
        "<!-- GENERATED:README_SUMMARY:START -->\nstale\n<!-- GENERATED:README_SUMMARY:END -->\n"
        "<!-- GENERATED:README_TABLES:START -->\nstale\n<!-- GENERATED:README_TABLES:END -->\n",
        encoding="utf-8",
    )
    (docs_root / "CHANGELOG.md").write_text(
        "<!-- GENERATED:CHANGELOG_STUBS:START -->\n<!-- GENERATED:CHANGELOG_STUBS:END -->\n",
        encoding="utf-8",
    )
    finalize_work(docs_spec, root=docs_root, skip_reports=True, skip_site=True, update_docs=True, update_review_status=False, update_provenance=False)
    readme = (docs_root / "README.md").read_text(encoding="utf-8")
    assert "stale" not in readme
    assert "Assembled 1 of 1 listed works" in readme
    tables = readme.split("<!-- GENERATED:README_TABLES:START -->", 1)[1].split("<!-- GENERATED:README_TABLES:END -->", 1)[0]
    assert "Courante (Smoke Test)" in tables or "part2_99" in tables
    table_rows = [
        line for line in tables.splitlines()
        if line.startswith("| ") and "---" not in line and not line.startswith("| Work |")
    ]
    assert len(table_rows) == 1

    with pytest.raises(ValueError):
        upsert_changelog_stub("<!-- GENERATED:CHANGELOG_STUBS:START -->\n", "canon_1", "- x")
    block = (
        "<!-- GENERATED:CHANGELOG_STUBS:START -->\n"
        "- `canon_10_corr.mei` — keep <!-- WORK_KEY:canon_10 -->\n"
        "<!-- GENERATED:CHANGELOG_STUBS:END -->\n"
    )
    updated = upsert_changelog_stub(block, "canon_1", "- `canon_1_corr.mei` — new <!-- WORK_KEY:canon_1 -->")
    assert "WORK_KEY:canon_10" in updated
    assert "WORK_KEY:canon_1" in updated

    mismatch = tmp_path / "handoff"
    (mismatch / "validation").mkdir(parents=True)
    (mismatch / "validation/editorial-works.json").write_text(json.dumps({"works": [
        {"key": "a", "catalogue": "SSWV 1", "printed_page_range": {"from": "1", "to": "1"}},
        {"key": "b", "catalogue": "SSWV 2", "printed_page_range": {"from": "2", "to": "2"}},
    ]}), encoding="utf-8")
    (mismatch / "validation/works.json").write_text(json.dumps({"works": [
        {"key": "a"}, {"key": "c"},
    ]}), encoding="utf-8")
    (mismatch / "validation/site-works.json").write_text(json.dumps({"format_version": 1, "works": [
        {"key": "a", "catalogue": "SSWV 1", "pages": {"from": "1", "to": "1"}},
        {"key": "b", "catalogue": "SSWV 2", "pages": {"from": "2", "to": "2"}},
    ]}), encoding="utf-8")
    assert "out of sync" in render_handoff_status(mismatch)

    measure = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "measure", "part1_01_wir_glaeuben_all", "--measure", "1"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert measure.returncode == 0, measure.stderr
    found = _find_event(json.loads(measure.stdout), "n1skm39t_s1_l2_n3")
    assert found and found.get("accid") == "s"

    clef_a = tmp_path / "clef_a.mei"
    clef_b = tmp_path / "clef_b.mei"
    clef_a.write_text(_page_mei(page=41, notes=[{"id": "n_end", "pname": "g", "oct": "4"}]).replace(
        '<note xml:id="n_end" pname="g" oct="4" dur="4"/>',
        '<clef shape="C" line="3"/><note xml:id="n_end" pname="g" oct="4" dur="4"/>',
        1,
    ), encoding="utf-8")
    clef_b.write_text(_page_mei(page=42, notes=[{"id": "n_start", "pname": "g", "oct": "4"}]), encoding="utf-8")
    bproc = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "boundary", str(clef_a), str(clef_b)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert bproc.returncode == 0, bproc.stderr
    blast = json.loads(bproc.stdout)["last_measure"]["entering_context"]
    staff1 = next(row for row in blast if str(row["staff"]) == "1")
    assert staff1["clef"].startswith("G2")

    st1 = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "status", "--work", "part1_01_wir_glaeuben_all"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert st1.returncode == 0, st1.stderr
    assert "pilot_a" in (json.loads(st1.stdout)["work"].get("run_dir") or "")
    st2 = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "status", "--work", "part1_14_canon_01"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert st2.returncode == 0, st2.stderr
    assert "part1_14_canones_aliquot" in (json.loads(st2.stdout)["work"].get("run_dir") or "")
    hist1 = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "history", "part1_01_wir_glaeuben_all"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    hist1_text = (hist1.stdout or "") + (hist1.stderr or "")
    assert "pilot_a" in hist1_text
    hist2 = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "history", "part1_14_canon_01"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    hist2_text = (hist2.stdout or "") + (hist2.stderr or "")
    assert "part1_14_canones_aliquot" in hist2_text

    fin = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "finalize", "--spec", "missing.json", "--dry-run"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert fin.returncode != 0
    err = json.loads(fin.stderr or fin.stdout)
    assert err["ok"] is False
    pretty_fin = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "--pretty", "finalize", "--spec", "missing.json", "--dry-run"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert pretty_fin.returncode != 0
    assert json.loads(pretty_fin.stderr or pretty_fin.stdout)["ok"] is False
    parse_err = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "measure"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert parse_err.returncode == 2
    assert json.loads(parse_err.stderr or parse_err.stdout)["ok"] is False

    bad_base = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "verify-plan", "--base", "definitely-not-a-ref"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert bad_base.returncode != 0
    assert json.loads(bad_base.stderr or bad_base.stdout)["ok"] is False
    (tmp_path / "nongit").mkdir(exist_ok=True)
    nongit = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "verify-plan", "--root", str(tmp_path / "nongit")],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert nongit.returncode != 0
    assert json.loads(nongit.stderr or nongit.stdout)["ok"] is False

    repo = tmp_path / "gitrepo"
    repo.mkdir()
    init = subprocess.run(["git", "init", "-q"], cwd=str(repo), capture_output=True, text=True)
    if init.returncode == 0:
        subprocess.run(["git", "config", "user.email", "t@example.org"], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
        (repo / "scripts").mkdir()
        (repo / "scripts/old.py").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=str(repo), check=True)
        subprocess.run(["git", "mv", "scripts/old.py", "scripts/old.md"], cwd=str(repo), check=True)
        subprocess.run(["git", "commit", "-qm", "rename"], cwd=str(repo), check=True)
        plan = subprocess.run(
            ["python3", "-S", str(ROOT / "scripts/edition_cli.py"), "verify-plan", "--base", "HEAD~1", "--root", str(repo)],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert plan.returncode == 0, plan.stderr
        files = json.loads(plan.stdout)["files"]
        assert "scripts/old.py" in files and "scripts/old.md" in files
        nested = repo / "pkg"
        nested.mkdir()
        (nested / "hidden.py").write_text("y\n", encoding="utf-8")
        plan2 = subprocess.run(
            ["python3", "-S", str(ROOT / "scripts/edition_cli.py"), "verify-plan", "--root", str(repo)],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        assert "pkg/hidden.py" in json.loads(plan2.stdout)["files"]
        assert json.loads(plan2.stdout)["full_suite_required"] is True


def _cross_staff_chord_page(*, page: int, chord_id: str, note_ids: tuple[str, str]) -> str:
    notes = "".join(
        f'<note xml:id="{nid}" pname="{pname}" oct="4" dur="4" staff="2"/>'
        for nid, pname in zip(note_ids, ("c", "e"))
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music>
    <facsimile>
      <surface xml:id="surface_{page}" n="1" ulx="0" uly="0" lrx="200" lry="200"
               corresp="https://api.digitale-sammlungen.de/iiif/presentation/v2/bsb00023110/canvas/{page}">
        <graphic target="https://api.digitale-sammlungen.de/iiif/image/v2/bsb00023110_{page:05d}/full/full/0/default.jpg"
                 width="200" height="200"/>
        <zone xml:id="z{page}_1" type="measure" ulx="10" uly="30" lrx="100" lry="50"/>
      </surface>
    </facsimile>
    <body><mdiv><score>
      <scoreDef>
        <staffGrp symbol="brace">
          <staffDef n="1" lines="5" clef.shape="G" clef.line="2"><keySig sig="0"/><meterSig count="4" unit="4"/></staffDef>
          <staffDef n="2" lines="5" clef.shape="F" clef.line="4"><keySig sig="0"/><meterSig count="4" unit="4"/></staffDef>
        </staffGrp>
      </scoreDef>
      <section>
        <measure xml:id="m{page}_1" n="1" facs="#z{page}_1">
          <staff n="1"><layer n="1"><chord xml:id="{chord_id}" dur="4">{notes}</chord></layer></staff>
          <staff n="2"><layer n="1"><rest dur="4"/></layer></staff>
        </measure>
      </section>
    </score></mdiv></body>
  </music>
</mei>
"""


def test_round3_guards_cli_docs_provenance_and_receipts(tmp_path, monkeypatch):
    import assemble_work_mei as awm
    from edition_pipeline.documentation import check_docs, replace_marked_block
    from edition_pipeline.finalize import finalize_work
    from edition_pipeline.ledger import append_ledger_entry
    from edition_pipeline.receipts import json_bytes
    from edition_pipeline.replay import verify_work_stage3_replay
    import edition_cli

    fake_root, spec, s3_dir, raw = _stage_fake_repo(tmp_path / "guards")
    out_mei = fake_root / "01_scheidt_tabulatura_nova_final/part2_99_courante_smoke_corr.mei"
    csv_path = out_mei.with_name(out_mei.stem + "_consistency_report.csv")
    for kwargs in (
        {"dry_run": True, "site_out": fake_root / "site"},
        {"dry_run": False, "site_out": fake_root / "site"},
        {"dry_run": True, "site_out": s3_dir},
        {"dry_run": False, "site_out": s3_dir},
        {"dry_run": True, "receipt_out": csv_path},
        {"dry_run": False, "receipt_out": csv_path},
    ):
        with pytest.raises(ValueError):
            finalize_work(
                spec, root=fake_root, skip_reports=True, skip_gate=True,
                update_review_status=False, update_provenance=False, **kwargs,
            )
        assert not out_mei.exists()

    p1 = tmp_path / "chord_a.mei"
    p2 = tmp_path / "chord_b.mei"
    p1.write_text(_cross_staff_chord_page(page=51, chord_id="c_start", note_ids=("c_start_n1", "c_start_n2")), encoding="utf-8")
    p2.write_text(_cross_staff_chord_page(page=52, chord_id="c_end", note_ids=("c_end_n1", "c_end_n2")), encoding="utf-8")
    assembled = awm.assemble_work(
        work_key="cross_staff", title="C", catalogue="SSWV 0", pages=[51, 52],
        stage3_dir=tmp_path, out_path=tmp_path / "cross_staff.mei", input_meis=[p1, p2],
        cross_page_ties=[{"from_page": 51, "to_page": 52, "startid": "c_start", "endid": "c_end", "staff": "2"}],
        assembly_date="2026-12-25",
    )
    assert assembled["cross_page_tie_ids"]
    bound = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "boundary", str(p1), str(p2)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert bound.returncode == 0, bound.stderr
    candidates = json.loads(bound.stdout)["candidate_cross_page_ties"]
    assert candidates and all(str(item["staff"]) == "2" for item in candidates)

    readme_base = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "verify-plan", "--base", "README.md"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert readme_base.returncode != 0
    assert json.loads(readme_base.stderr or readme_base.stdout)["ok"] is False
    assert edition_cli._classify("site/README.md") == "code"
    monkeypatch.setattr(edition_cli, "_git_paths", lambda *a, **k: ["site/README.md"])
    import argparse
    plan = edition_cli.cmd_verify_plan(argparse.Namespace(root=None, base=None, staged=False))
    assert plan["categories"]["code"] == ["site/README.md"]
    assert plan["full_suite_required"] is True

    bogus = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "finalize", "--bogus"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert bogus.returncode == 2
    assert bogus.stdout == ""
    assert json.loads(bogus.stderr)["ok"] is False

    pretty_root, pretty_spec, _pretty_s3, _pretty_raw = _stage_fake_repo(tmp_path / "pretty")
    spec_path = tmp_path / "pretty_spec.json"
    spec_path.write_text(json.dumps(pretty_spec), encoding="utf-8")
    pretty = subprocess.run(
        [sys.executable, "scripts/edition_cli.py", "--pretty", "finalize",
         "--spec", str(spec_path), "--root", str(pretty_root),
         "--skip-reports", "--skip-review-status", "--skip-provenance"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert pretty.returncode == 0, pretty.stderr + pretty.stdout
    pretty_payload = json.loads(pretty.stdout)
    assert pretty_payload["ok"] is True
    assert "works.json:" not in pretty.stdout
    assert "->" not in pretty.stdout

    crlf = "HEAD\r\n<!-- GENERATED:README_SUMMARY:START -->\r\nold\r\n<!-- GENERATED:README_SUMMARY:END -->\r\nTAIL\r\n"
    updated, changed = replace_marked_block(crlf, "README_SUMMARY", "fresh")
    assert changed
    assert updated.startswith("HEAD\r\n")
    assert updated.endswith("TAIL\r\n")
    assert "\r\n" in updated
    assert "fresh" in updated

    docs_repo = tmp_path / "dupdocs"
    shutil.copytree(ROOT / "validation", docs_repo / "validation", ignore=shutil.ignore_patterns("runs"))
    (docs_repo / "01_scheidt_tabulatura_nova_final").symlink_to(ROOT / "01_scheidt_tabulatura_nova_final")
    (docs_repo / "README.md").write_text(
        "<!-- GENERATED:README_SUMMARY:START -->\n\n<!-- GENERATED:README_SUMMARY:END -->\n"
        "<!-- GENERATED:README_TABLES:START -->\n\n<!-- GENERATED:README_TABLES:END -->\n",
        encoding="utf-8",
    )
    from edition_pipeline.documentation import render_changelog_stub, sync_docs
    (docs_repo / "CHANGELOG.md").write_text(
        "<!-- GENERATED:CHANGELOG_STUBS:START -->\n<!-- GENERATED:CHANGELOG_STUBS:END -->\n",
        encoding="utf-8",
    )
    sync_docs(docs_repo, include_handoff=False)
    stub = render_changelog_stub("part1_08_courante", root=docs_repo)
    (docs_repo / "CHANGELOG.md").write_text(
        "<!-- GENERATED:CHANGELOG_STUBS:START -->\n"
        f"{stub}\n{stub}\n"
        "<!-- GENERATED:CHANGELOG_STUBS:END -->\n",
        encoding="utf-8",
    )
    report = check_docs(docs_repo, include_handoff=False)
    assert report["ok"] is False
    assert any("CHANGELOG_STUBS" in item for item in report["drifted"])

    status_root, status_spec, status_s3, _status_raw = _stage_fake_repo(tmp_path / "status")
    skipped = finalize_work(
        status_spec, root=status_root, skip_reports=True, skip_site=True,
        skip_work_rest_fix=True, update_review_status=False, update_provenance=False,
    )
    receipt = json.loads((status_s3 / "part2_99_courante_smoke_finalization_receipt.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "completed_with_review"
    assert skipped["receipt"]["status"] == "completed_with_review"
    legacy_root, legacy_spec, legacy_s3, _legacy_raw = _stage_fake_repo(tmp_path / "legacy")
    legacy = finalize_work(
        legacy_spec, root=legacy_root, skip_reports=True, skip_site=True,
        require_stage2_receipts=False, update_review_status=False, update_provenance=False,
    )
    assert legacy["receipt"]["status"] == "completed_with_review"

    hist_root = tmp_path / "hist"
    (hist_root / "validation").mkdir(parents=True)
    editorial = json.loads((ROOT / "validation/editorial-works.json").read_text(encoding="utf-8"))
    (hist_root / "validation/editorial-works.json").write_text(json.dumps(editorial), encoding="utf-8")
    shutil.copyfile(ROOT / "validation/works.json", hist_root / "validation/works.json")
    shutil.copyfile(ROOT / "validation/site-works.json", hist_root / "validation/site-works.json")
    shutil.copyfile(ROOT / "validation/review_status.json", hist_root / "validation/review_status.json")
    pilot = hist_root / "validation/runs/pilot_a/stage3"
    shared = hist_root / "validation/runs/part1_14_canones_aliquot/stage3"
    pilot.mkdir(parents=True)
    shared.mkdir(parents=True)
    append_ledger_entry(
        pilot / "editorial_ledger.jsonl", work_key="part1_01_wir_glaeuben_all", unit_id="u1",
        target_scope="page", stage="stage3", classification="test", author="test",
        expected_input_sha256="a" * 64, output_sha256="b" * 64, ops=[],
    )
    append_ledger_entry(
        shared / "editorial_ledger.jsonl", work_key="part1_14_canon_01", unit_id="part1_14_canon_01",
        target_scope="page", stage="stage3", classification="test", author="test",
        expected_input_sha256="a" * 64, output_sha256="b" * 64, ops=[],
    )
    (shared / "part1_14_canon_01_finalization_receipt.json").write_text(json.dumps({
        "stage": "finalize", "status": "verified", "work_key": "part1_14_canon_01",
    }), encoding="utf-8")
    (shared / "part1_14_canon_02_finalization_receipt.json").write_text(json.dumps({
        "stage": "finalize", "status": "verified", "work_key": "part1_14_canon_02",
    }), encoding="utf-8")
    hist_pilot = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "history",
         "part1_01_wir_glaeuben_all", "--root", str(hist_root)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert hist_pilot.returncode == 0, hist_pilot.stderr
    assert json.loads(hist_pilot.stdout)["ok"] is True
    hist_canon = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "inspect", "history",
         "part1_14_canon_01", "--root", str(hist_root)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert hist_canon.returncode == 0, hist_canon.stderr
    canon_payload = json.loads(hist_canon.stdout)
    assert canon_payload["ok"] is True
    receipt_blob = json.dumps(canon_payload.get("receipts") or [])
    assert "part1_14_canon_01" in receipt_blob
    assert "part1_14_canon_02" not in receipt_blob

    courante_root = tmp_path / "courante"
    stage2 = courante_root / "validation/runs/part1_08_courante/stage2"
    stage3 = courante_root / "validation/runs/part1_08_courante/stage3"
    stage2.mkdir(parents=True)
    stage3.mkdir(parents=True)
    src = ROOT / "validation/runs/part1_08_courante/stage3/bsb00023110_00076_stage3.mei"
    page = stage3 / "bsb00023110_00076_stage3.mei"
    page.write_bytes(src.read_bytes())
    (stage2 / "bsb00023110_00076_stage2.mei").write_bytes(src.read_bytes())
    note = next(el for el in ET.parse(page).getroot().iter() if el.tag.endswith("note") and el.get("pname") and el.get(XML_ID))
    ops = tmp_path / "courante_ops.json"
    ops.write_text(json.dumps([{
        "op": "set_pitch", "note_id": note.get(XML_ID), "pname": note.get("pname"), "oct": note.get("oct"),
    }]), encoding="utf-8")
    applied = subprocess.run(
        [sys.executable, "scripts/edition_cli.py", "patch", "apply", str(page), "--ops", str(ops),
         "--ledger", str(stage3 / "editorial_ledger.jsonl")],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert applied.returncode == 0, applied.stderr + applied.stdout
    inferred = json.loads(applied.stdout)
    assert inferred["work_key"] == "part1_08_courante"
    if hasattr(os, "memfd_create"):
        monkeypatch.delattr(os, "memfd_create")
    replay = verify_work_stage3_replay(
        [page], work_key="part1_08_courante", stage2_dir=stage2,
        ledger_path=stage3 / "editorial_ledger.jsonl",
        require_stage2_receipts=False, root=courante_root,
    )
    assert replay["passed"] is True

    prov_root, prov_spec, _prov_s3, _prov_raw = _stage_fake_repo(tmp_path / "prov")
    first = finalize_work(
        prov_spec, root=prov_root, skip_reports=True, skip_site=True,
        update_review_status=False, update_provenance=False,
    )
    assert Path(first["output_mei"]).is_file()
    (prov_root / "validation/runs/part2_99_courante_smoke").mkdir(parents=True)
    a2_dir = prov_root / "validation/remediation"
    a2_dir.mkdir(parents=True)
    a2_payload = {
        "works": [{
            "work_key": "part2_99_courante_smoke",
            "ops": [{"op": "set_pitch", "note_id": "n1", "pname": "c", "oct": 4}],
        }]
    }
    (a2_dir / "band1_a2_ops.json").write_bytes(json_bytes(a2_payload))
    prov_dir = prov_root / "validation/provenance"
    prov_dir.mkdir()
    (prov_dir / "index.json").write_bytes(json_bytes({
        "schema_version": 1,
        "works": [],
        "artifacts": {},
        "work_count": 0,
        "unit_count": 0,
        "corrected_work_count": 0,
        "band1_a2_work_count": 0,
        "band1_a2_ops_count": 0,
        "legacy_gap_counts": {},
    }))
    second = finalize_work(
        prov_spec, root=prov_root, skip_reports=True, skip_site=True,
        update_review_status=False, update_provenance=True,
    )
    record = json.loads((prov_dir / "part2_99_courante_smoke.json").read_text(encoding="utf-8"))
    assert record["band1_a2"]["ops"] == a2_payload["works"][0]["ops"]
    assert second["steps"]["provenance_verify"]["passed"] is True
    from edition_pipeline.audit_trail import verify_tracked_provenance_offline
    assert verify_tracked_provenance_offline(root=prov_root)["passed"] is True


def test_track_c1_review3_regression_guards(tmp_path: Path) -> None:
    """Regression coverage for Review 3 surgical fixes across finalize, spec, ties, docs, and CLI."""
    from edition_pipeline import documentation as doc
    from edition_pipeline import work_spec as ws
    from edition_pipeline.finalize import finalize_work
    import assemble_work_mei
    import edition_cli

    # 1. Stage 2 evidence alias rejected before gates run, and no untracked validation/.finalize.lock created!
    fake, spec, _s3, _raw = _stage_fake_repo(tmp_path / "r3_s2")
    s2_mei = fake / "stage2" / "bsb00023110_00076_stage2.mei"
    assert s2_mei.is_file()
    with pytest.raises(ValueError, match="aliases input"):
        finalize_work(spec, root=fake, dry_run=True, receipt_out=s2_mei)

    # Full run leaves zero validation/.finalize.lock file behind!
    res = finalize_work(spec, root=fake, skip_reports=True, skip_site=True, update_review_status=False, update_provenance=False)
    assert Path(res["output_mei"]).is_file()
    assert not (fake / "validation" / ".finalize.lock").exists()

    # 2. Legacy 1-arg build(out) signature compatibility + receipt pins legacy build_site.py
    leg_root, leg_spec, _ls3, _lraw = _stage_fake_repo(tmp_path / "r3_legacy_site")
    (leg_root / "validation" / "site-works.json").unlink(missing_ok=True)
    (leg_root / "scripts" / "build_site.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        "DEFAULT_KEYBOARD_PARTS = []\n"
        "WORKS = []\n"
        "def build(out):\n"
        "    out = Path(out)\n"
        "    out.mkdir(parents=True, exist_ok=True)\n"
        "    (out / 'works.json').write_text(json.dumps({'works': WORKS}), encoding='utf-8')\n"
        "    return {'works': WORKS}\n",
        encoding="utf-8",
    )
    leg_res = finalize_work(
        leg_spec, root=leg_root, skip_reports=True, skip_site=False,
        site_out=leg_root / "_site", update_review_status=False, update_provenance=False,
        use_site_catalog=None,
    )
    assert leg_res["steps"]["build_site"]["works_total"] == 1
    assert "build_site" in leg_res["receipt"]["artifacts"]

    # 3. Strict tie validation rejects explicit null/empty fields, {"ties": null}, and direct invalid work_level_ops
    for bad_tie in (
        {"from_page": 109, "to_page": 110, "startid": "a", "endid": "b", "staff": ""},
        {"from_page": 109, "to_page": 110, "startid": "a", "endid": "b", "staff": None},
        {"from_page": 109, "to_page": 110, "startid": "a", "endid": "b", "id": ""},
        {"from_page": 109, "to_page": 110, "startid": "a", "endid": "b", "curvedir": None},
        {"from_page": 109, "to_page": 110, "startid": "a", "endid": "b", "from_measure_local": None},
    ):
        with pytest.raises(ValueError):
            ws.validate_cross_page_ties([bad_tie], pages=[109, 110])

    null_ties_file = tmp_path / "null_ties.json"
    null_ties_file.write_text('{"ties": null}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="must be a list"):
        ws.load_work_spec({
            "work_key": "part9_01_t", "work_id": "part9_01", "label": "P9",
            "title": "T", "catalogue": "SSWV 901", "pages": [109, 110],
            "stage3_dir": str(tmp_path), "cross_page_ties_file": str(null_ties_file),
        })
    with pytest.raises(ValueError, match="work-level op"):
        ws.validate_work_spec({
            "work_key": "part9_01_t", "work_id": "part9_01", "label": "P9",
            "title": "T", "catalogue": "SSWV 901", "pages": [109, 110],
            "stage3_dir": str(tmp_path), "work_level_ops": [42],
        }, skip_assemble=True)

    # 4. Mixed-staff chord ties emit per-note staff IDs and reject single declared staff
    ch_dir = tmp_path / "mixed_chord"
    ch_dir.mkdir()
    p1 = ch_dir / "bsb00023110_00109_stage3.mei"
    p2 = ch_dir / "bsb00023110_00110_stage3.mei"
    chord_tpl = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">'
        '<meiHead><fileDesc><titleStmt><title>T</title></titleStmt><pubStmt/></fileDesc></meiHead>'
        '<music><facsimile><surface xml:id="surf_{p}" n="1" ulx="0" uly="0" lrx="500" lry="500">'
        '<graphic xml:id="g_{p}" target="bsb00023110_{p:05d}.jpg" width="500" height="500" mimetype="image/jpeg"/>'
        '<zone xml:id="z1" type="measure" ulx="10" uly="10" lrx="400" lry="200"/></surface></facsimile>'
        '<body><mdiv xml:id="md1"><score><scoreDef xml:id="sd1"><staffGrp xml:id="sg1" symbol="brace">'
        '<staffDef xml:id="sf1" n="1" lines="5" clef.shape="G" clef.line="2"><keySig xml:id="k1" sig="0"/><meterSig xml:id="ms1" count="4" unit="4"/></staffDef>'
        '<staffDef xml:id="sf2" n="2" lines="5" clef.shape="F" clef.line="4"><keySig xml:id="k2" sig="0"/><meterSig xml:id="ms2" count="4" unit="4"/></staffDef>'
        '</staffGrp></scoreDef><section xml:id="sec1">'
        '<measure xml:id="m1" n="1" facs="#z1"><staff xml:id="st1" n="1"><layer xml:id="ly1" n="1">'
        '<chord xml:id="ch1" dur="1"><note xml:id="na" pname="c" oct="4"/><note xml:id="nb" staff="2" pname="g" oct="3"/></chord>'
        '</layer></staff><staff xml:id="st2" n="2"><layer xml:id="ly2" n="1"><mRest xml:id="mr1"/></layer></staff></measure>'
        '</section></score></mdiv></body></music></mei>\n'
    )
    p1.write_text(chord_tpl.format(p=109), encoding="utf-8")
    p2.write_text(chord_tpl.format(p=110), encoding="utf-8")
    with pytest.raises(ValueError, match="declared staff"):
        assemble_work_mei.assemble_work(
            work_key="part9_01_mc", title="MC", catalogue="SSWV 901", pages=[109, 110],
            stage3_dir=ch_dir, out_path=ch_dir / "bad.mei", input_meis=[p1, p2],
            cross_page_ties=[{"from_page": 109, "to_page": 110, "startid": "ch1", "endid": "ch1", "staff": "1"}],
            assembly_date="2026-12-25",
        )
    ok_mc = assemble_work_mei.assemble_work(
        work_key="part9_01_mc", title="MC", catalogue="SSWV 901", pages=[109, 110],
        stage3_dir=ch_dir, out_path=ch_dir / "ok.mei", input_meis=[p1, p2],
        cross_page_ties=[{"from_page": 109, "to_page": 110, "startid": "ch1", "endid": "ch1"}],
        assembly_date="2026-12-25",
    )
    assert ok_mc["cross_page_tie_ids"] == ["tie_crosspage_p109_p110_s1", "tie_crosspage_p109_p110_s2"]

    # 5. Documentation preserves verbatim CRLF marker lines (incl. spaces) & rejects inline markers,
    #    and render_handoff_status catches works.json catalogue/page divergence!
    crlf_doc = "Header\r\n<!-- GENERATED:README_SUMMARY:START -->  \r\nold\r\n  <!-- GENERATED:README_SUMMARY:END -->\r\nFooter\r\n"
    updated_doc, changed = doc.replace_marked_block(crlf_doc, "README_SUMMARY", "new line")
    assert changed is True
    assert updated_doc == "Header\r\n<!-- GENERATED:README_SUMMARY:START -->  \r\nnew line\r\n  <!-- GENERATED:README_SUMMARY:END -->\r\nFooter\r\n"
    with pytest.raises(ValueError, match="own line"):
        doc.replace_marked_block("Prose <!-- GENERATED:README_SUMMARY:START -->\nx\n<!-- GENERATED:README_SUMMARY:END -->\n", "README_SUMMARY", "y")

    sync_root = tmp_path / "sync_check"
    (sync_root / "validation").mkdir(parents=True)
    (sync_root / "validation/editorial-works.json").write_text(json.dumps({
        "works": [{"key": "w1", "catalogue": "SSWV 1", "printed_page_range": {"from": "1", "to": "2"}}],
    }), encoding="utf-8")
    (sync_root / "validation/works.json").write_text(json.dumps({
        "works": [{"key": "w1", "catalogue": "SSWV 999", "printed_page_range": {"from": "1", "to": "2"}}],
    }), encoding="utf-8")
    (sync_root / "validation/site-works.json").write_text(json.dumps({
        "format_version": 1,
        "works": [{"key": "w1", "id": "w1", "catalogue": "SSWV 1", "pages": {"from": "1", "to": "2"}}],
    }), encoding="utf-8")
    assert "out of sync" in doc.render_handoff_status(sync_root)

    # 6. CLI receipt matching enforces BOTH work_key and unit_id, and site/ overrides report suffix!
    rec_dir = tmp_path / "rec_filter"
    rec_dir.mkdir()
    r_other_unit = rec_dir / "other_unit_stage2_receipt.json"
    r_other_unit.write_text(json.dumps({"work_key": "part1_08_courante"}), encoding="utf-8")
    assert edition_cli._receipt_matches(r_other_unit, work_key="part1_08_courante", unit_id="bsb00023110_00076") is False
    r_no_work = rec_dir / "bsb00023110_00076_stage2_receipt.json"
    r_no_work.write_text(json.dumps({"unit_id": "bsb00023110_00076"}), encoding="utf-8")
    assert edition_cli._receipt_matches(r_no_work, work_key="part1_08_courante", unit_id="bsb00023110_00076") is False
    assert edition_cli._receipt_matches(r_no_work, work_key=None, unit_id="bsb00023110_00076") is True
    assert edition_cli._classify("site/example_consistency_report.csv") == "code"
    assert edition_cli._classify("site/README.md") == "code"

