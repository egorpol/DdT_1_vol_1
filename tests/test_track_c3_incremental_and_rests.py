"""Track C3: work-review cache/sidecars, fingerprinted reports, rest-placement hardening."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from lxml import etree

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.review_3pane import (  # noqa: E402
    build_3pane_review_html,
    review_meta_sidecar_path,
)
import build_review_index as bri  # noqa: E402
import render_3pane_review as r3  # noqa: E402


def test_sidecar_round_trip_and_stale_fallback(tmp_path: Path):
    html = tmp_path / "review_demo_p01_00076.html"
    html.write_text(
        "<html><script>window.__REVIEW_META__ = {\"review_id\": \"review_demo_p01_00076\", \"printed_page\": 56};</script></html>",
        encoding="utf-8",
    )
    meta = {"review_id": html.stem, "printed_page": 56, "gate_passed": True}
    from ai_editorial_loop.review_3pane import write_review_meta_sidecar

    write_review_meta_sidecar(html, meta)
    sidecar = review_meta_sidecar_path(html)
    assert sidecar.name == "review_demo_p01_00076.meta.json"
    loaded = bri.extract_review_meta(html)
    assert loaded["printed_page"] == 56
    assert loaded["sidecar_version"] == 1
    assert loaded["html_size"] == html.stat().st_size

    html.write_text(html.read_text(encoding="utf-8") + "<!-- mutated -->", encoding="utf-8")
    fallback = bri.extract_review_meta(html)
    assert fallback["printed_page"] == 56
    assert "sidecar_version" not in fallback


def test_extract_review_meta_uses_sidecar_without_html_regex_when_valid(tmp_path: Path, monkeypatch):
    html = tmp_path / "page.html"
    html.write_text("<html>no meta here</html>", encoding="utf-8")
    from ai_editorial_loop.review_3pane import write_review_meta_sidecar

    write_review_meta_sidecar(html, {"review_id": "page", "bsb_stem": "bsb00023110_00076"})
    reads = {"html": 0}
    real_read = Path.read_text

    def wrapped(self, *args, **kwargs):
        if self == html:
            reads["html"] += 1
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", wrapped)
    meta = bri.extract_review_meta(html)
    assert meta["bsb_stem"] == "bsb00023110_00076"
    assert reads["html"] == 0


def test_build_3pane_writes_sidecar(tmp_path: Path):
    out = tmp_path / "wb.html"
    build_3pane_review_html(
        title="t",
        bsb_stem="bsb00023110_00076",
        printed_page=56,
        bundles=[],
        raw_crops=None,
        edited_crops=None,
        raw_dsl_by_measure={},
        gate_report={"passed": True, "blocking_error_count": 0, "warning_count": 0},
        out_html=out,
    )
    sidecar = review_meta_sidecar_path(out)
    assert sidecar.is_file()
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    st = out.stat()
    assert data["sidecar_version"] == 1
    assert data["html_size"] == st.st_size
    assert data["html_mtime_ns"] == st.st_mtime_ns
    assert data["review_id"] == "wb"


@pytest.mark.skipif(
    not (ROOT / "01_scheidt_tabulatura_nova_final/part1_09_courante_corr.mei").is_file(),
    reason="Band 1 courante MEI missing",
)
def test_work_review_cache_shared_svgs_and_invalidation(tmp_path: Path):
    mei = ROOT / "01_scheidt_tabulatura_nova_final/part1_09_courante_corr.mei"
    out_dir = tmp_path / "stage3"
    render_dir = out_dir / "part1_09_courante_work_edited_renders"
    first = r3.render_work_review_bundle(
        mei,
        work_key="part1_09_courante",
        work_page=1,
        out=out_dir / "page1.html",
        render_dir=render_dir,
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
        root=ROOT,
    )
    assert first["cache_hit"] is False
    svgs = sorted(render_dir.glob("*_p*.svg"))
    page_svgs = [p for p in svgs if p.name.endswith(".svg") and "_p" in p.name and "sys" not in p.name]
    n_pages = 2
    assert len([p for p in render_dir.glob("*_work_p*.svg")]) == n_pages

    second = r3.render_work_review_bundle(
        mei,
        work_key="part1_09_courante",
        work_page=2,
        out=out_dir / "page2.html",
        render_dir=render_dir,
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
        root=ROOT,
    )
    assert second["cache_hit"] is True
    assert len(list(render_dir.glob("*_work_p*.svg"))) == n_pages

    victim = next(render_dir.glob("*_work_p01.svg"))
    victim.write_text(victim.read_text(encoding="utf-8") + "<!--x-->", encoding="utf-8")
    third = r3.render_work_review_bundle(
        mei,
        work_key="part1_09_courante",
        work_page=1,
        out=out_dir / "page1b.html",
        render_dir=render_dir,
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
        root=ROOT,
    )
    assert third["cache_hit"] is False


@pytest.mark.skipif(
    not (ROOT / "01_scheidt_tabulatura_nova_final/part3_19_modus_ludendi_pleno_organo_pedaliter_corr.mei").is_file(),
    reason="Pedaliter MEI missing",
)
def test_pedaliter_staff_roles_pass_through(tmp_path: Path, monkeypatch):
    mei = ROOT / "01_scheidt_tabulatura_nova_final/part3_19_modus_ludendi_pleno_organo_pedaliter_corr.mei"
    seen = {}
    real_gate = r3.run_deterministic_gate

    def wrapped(path, **kwargs):
        seen["staff_roles"] = kwargs.get("staff_roles")
        return real_gate(path, **kwargs)

    monkeypatch.setattr(r3, "run_deterministic_gate", wrapped)
    roles = {"1": "organ_upper", "2": "organ_lower", "3": "organ_pedal"}
    summary = r3.render_work_review_bundle(
        mei,
        work_key="part3_19_modus_ludendi_pleno_organo_pedaliter",
        all_pages=True,
        out_dir=tmp_path,
        staff_roles=roles,
        root=ROOT,
    )
    assert seen["staff_roles"] == roles
    assert summary["staff_roles"] == roles
    assert summary["pages"]
    html = Path(summary["pages"][0]["sidecar"]).with_suffix(".html")
    # sidecar path is absolute-ish; HTML exists next to out_dir canonical name
    assert any(tmp_path.glob("review_part3_19_modus_ludendi_pleno_organo_pedaliter_p*.html"))


def test_incremental_report_cache_hit_and_invalidation(tmp_path: Path, monkeypatch):
    import importlib.util
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location("ddt_editorial_c3", ROOT / "scripts/refresh_editorial_reports.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    work = {"key": "score", "file": "score.mei", "staff_roles": {"1": "organ_upper"}}
    score = tmp_path / "score.mei"
    score.write_text("<mei/>", encoding="utf-8")
    for path in [
        tmp_path / "schema.rng",
        tmp_path / "profile.json",
        tmp_path / "validation/editorial-works.json",
        tmp_path / "validation/rules.py",
        tmp_path / "scripts/validate_corpus.py",
        tmp_path / "scripts/refresh_editorial_reports.py",
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    plan = {
        "works": [work],
        "files": [score],
        "unlisted_files": [],
        "schema": tmp_path / "schema.rng",
        "profile_path": tmp_path / "profile.json",
        "manifest": {"works": [work], "scope": "1 numbered work / 0 SSWV"},
    }
    monkeypatch.setattr(mod, "plan_corpus_validation", lambda **kw: plan)
    calls = {"n": 0}

    def validated(work, **kw):
        calls["n"] += 1
        path = tmp_path / work["file"]
        record = {
            "camat": {},
            "completion_status": "completed",
            "mei_conformance": "passed",
            "consumer_diagnostics": "passed",
            "executions": {},
            "options": {
                "mode": "review",
                "check_network": False,
                "check_verovio": True,
                "check_camat_parse": True,
                "check_editorial_diagnostics": True,
                "check_group_diagnostics": True,
                "check_ppq": True,
                "check_schematron": True,
                "parsing_backend": "verovio",
            },
            "dependency_versions": {},
            "ddt": {"mode": "review", "publication_acceptance": "needs-review"},
            "inputs": [{"path": str(path), "sha256_before": mod.digest(path), "unchanged": True}],
        }
        return SimpleNamespace(record=record, findings=[], passed=True)

    monkeypatch.setattr(mod, "validate_work", validated)
    assert mod.refresh_reports(root=tmp_path, output_dir=tmp_path / "out1") == 0
    assert calls["n"] == 1
    summary = json.loads((tmp_path / "validation/editorial-reports.json").read_text(encoding="utf-8"))
    assert summary["cache_version"] == 1
    assert summary["cache_stats"]["validated"] == 1

    def boom(*args, **kwargs):
        raise AssertionError("validate_work should not run on a cache hit")

    monkeypatch.setattr(mod, "validate_work", boom)
    t0 = time.monotonic()
    assert mod.refresh_reports(root=tmp_path, output_dir=tmp_path / "fresh-temp") == 0
    elapsed = time.monotonic() - t0
    summary2 = json.loads((tmp_path / "validation/editorial-reports.json").read_text(encoding="utf-8"))
    assert summary2["cache_stats"]["reused"] == 1
    assert elapsed < 5

    score.write_text("<mei><!--x--></mei>", encoding="utf-8")
    plan["files"] = [score]
    monkeypatch.setattr(mod, "validate_work", validated)
    calls["n"] = 0
    mod.refresh_reports(root=tmp_path, output_dir=tmp_path / "out2")
    assert calls["n"] == 1


def test_rest_coverage_and_locked_cross_staff_untouched(tmp_path: Path):
    from scripts.fix_rest_placements import (
        find_exact_svg_rest_collisions,
        optimize_rest_placements,
        verify_rest_extraction_coverage,
        _render_and_extract,
    )

    mei = tmp_path / "locked.mei"
    mei.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef>
      <staffGrp symbol="brace">
        <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="2"/>
        <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="2"/>
      </staffGrp>
    </scoreDef>
    <section>
      <measure xml:id="m1" n="1">
        <staff n="1"><layer n="1">
          <rest xml:id="r_lock" dur="4" staff="2" ploc="d" oloc="3"/>
          <note xml:id="n1" dur="2" oct="4" pname="c"/>
          <note xml:id="n2" dur="2" oct="4" pname="d"/>
        </layer></staff>
        <staff n="2"><layer n="1">
          <note xml:id="n3" dur="1" oct="3" pname="c"/>
          <note xml:id="n4" dur="1" oct="3" pname="d"/>
        </layer></staff>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>
""",
        encoding="utf-8",
    )
    rendered = _render_and_extract(mei.read_bytes())
    cov = verify_rest_extraction_coverage(mei.read_bytes(), rendered, strict=True)
    assert cov["passed"] is True
    out, report = optimize_rest_placements(mei)
    assert b'xml:id="r_lock"' in out
    assert b'ploc="d"' in out and b'oloc="3"' in out
    locked = etree.fromstring(out).xpath(".//*[@xml:id='r_lock']", namespaces={"xml": "http://www.w3.org/XML/1998/namespace"})[0]
    assert locked.get("loc") is None
    assert locked.get("ploc") == "d"
    assert "extraction_coverage" in report
    assert "placement_ledger" in report
    assert "residual_collisions" in report
    out2, _ = optimize_rest_placements(tmp_path / "once.mei" if False else mei)
    mei.write_bytes(out)
    out2, _ = optimize_rest_placements(mei)
    assert out2 == out
    # Collision helper remains callable.
    find_exact_svg_rest_collisions(out)


@pytest.mark.skipif(
    not (ROOT / "01_scheidt_tabulatura_nova_final/part1_08_courante_corr.mei").is_file(),
    reason="Published courante missing",
)
def test_published_courante_rests_remain_idempotent(tmp_path: Path):
    from scripts.fix_rest_placements import optimize_rest_placements

    src = ROOT / "01_scheidt_tabulatura_nova_final/part1_08_courante_corr.mei"
    work = tmp_path / "courante.mei"
    work.write_bytes(src.read_bytes())
    out1, rep1 = optimize_rest_placements(work)
    work.write_bytes(out1)
    out2, rep2 = optimize_rest_placements(work)
    assert out2 == out1
    assert rep1["residual_collision_count"] == 0
    assert rep2["extraction_coverage"]["passed"] is True


def test_non_object_sidecar_falls_back_to_html(tmp_path: Path):
    html = tmp_path / "review_demo_p01_00076.html"
    html.write_text(
        "<html><script>window.__REVIEW_META__ = {\"review_id\": \"review_demo_p01_00076\", \"printed_page\": 56};</script></html>",
        encoding="utf-8",
    )
    sidecar = review_meta_sidecar_path(html)
    for payload in ("[]", "123", "\"str\""):
        sidecar.write_text(payload + "\n", encoding="utf-8")
        meta = bri.extract_review_meta(html)
        assert meta["printed_page"] == 56
        assert "sidecar_version" not in meta


def test_transaction_restore_preserves_sidecar_mtime(tmp_path: Path):
    from edition_pipeline.finalize import _Transaction
    from ai_editorial_loop.review_3pane import write_review_meta_sidecar

    html = tmp_path / "review_demo_p01_00076.html"
    html.write_text(
        "<html><script>window.__REVIEW_META__ = {\"review_id\": \"review_demo_p01_00076\", \"printed_page\": 56};</script></html>",
        encoding="utf-8",
    )
    write_review_meta_sidecar(html, {"review_id": html.stem, "printed_page": 56})
    sidecar = review_meta_sidecar_path(html)
    before_mtime = html.stat().st_mtime_ns
    before_sidecar = sidecar.read_text(encoding="utf-8")
    tx = _Transaction()
    tx.snapshot(html)
    tx.snapshot(sidecar)
    html.write_text(html.read_text(encoding="utf-8") + "<!-- overwritten -->", encoding="utf-8")
    sidecar.write_text("{}\n", encoding="utf-8")
    tx.restore()
    assert html.stat().st_mtime_ns == before_mtime
    assert sidecar.read_text(encoding="utf-8") == before_sidecar
    reads = {"html": 0}
    real_read = Path.read_text

    def wrapped(self, *args, **kwargs):
        if self == html:
            reads["html"] += 1
        return real_read(self, *args, **kwargs)

    import build_review_index as bri_mod

    orig = Path.read_text
    Path.read_text = wrapped  # type: ignore[method-assign]
    try:
        meta = bri_mod.extract_review_meta(html)
    finally:
        Path.read_text = orig  # type: ignore[method-assign]
    assert meta["printed_page"] == 56
    assert meta["sidecar_version"] == 1
    assert reads["html"] == 0


@pytest.mark.skipif(
    not (ROOT / "01_scheidt_tabulatura_nova_final/part1_09_courante_corr.mei").is_file(),
    reason="Band 1 courante MEI missing",
)
def test_render_cache_lock_prune_malformed_and_empty_staff_roles(tmp_path: Path):
    mei = ROOT / "01_scheidt_tabulatura_nova_final/part1_09_courante_corr.mei"
    render_dir = tmp_path / "part1_09_courante_work_edited_renders"
    first = r3.render_work_review_bundle(
        mei,
        work_key="part1_09_courante",
        work_page=1,
        out=tmp_path / "page1.html",
        render_dir=render_dir,
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
        root=ROOT,
    )
    assert first["cache_hit"] is False
    assert (render_dir / ".render_cache.lock").is_file()
    inputs = r3._work_cache_inputs(
        work_mei=mei,
        staff_roles={"1": "organ_upper", "2": "organ_lower"},
        render_prefix=f"{mei.stem}_work",
        facs_keys={},
        root=ROOT,
    )
    assert "xmllint" in inputs and "rsvg_convert" in inputs
    stale = render_dir / f"{mei.stem}_work_p99.svg"
    stale.write_text("<svg></svg>", encoding="utf-8")
    manifest_path = render_dir / "render_cache_manifest.json"
    manifest_path.write_text("[]\n", encoding="utf-8")
    second = r3.render_work_review_bundle(
        mei,
        work_key="part1_09_courante",
        work_page=1,
        out=tmp_path / "page1b.html",
        render_dir=render_dir,
        staff_roles={},
        root=ROOT,
    )
    assert second["cache_hit"] is False
    assert second["staff_roles"] == {}
    assert not stale.exists()
    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    hashes = r3._gate_code_hashes(tmp_path)
    assert hashes["scripts/ai_editorial_loop/gate.py"]


def test_refresh_reports_corpus_git_isolation_graphics_toctou_and_full(tmp_path: Path, monkeypatch):
    import importlib.util
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location("ddt_editorial_c3_r2", ROOT / "scripts/refresh_editorial_reports.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    identity = mod.current_toolchain_identity(root=tmp_path)
    assert identity["camat"]["git_commit"] in (None, identity["camat"]["git_commit"])
    # Corpus commits/dirt must not leak into CAMAT provenance.
    src = (ROOT / "scripts/refresh_editorial_reports.py").read_text(encoding="utf-8")
    assert "git', '-C'" not in src and 'git", "-C"' not in src and "git -C" not in src

    graphic = tmp_path / "scan.jpg"
    graphic.write_bytes(b"jpeg-bytes")
    work = {"key": "score", "file": "score.mei", "staff_roles": {"1": "organ_upper"}}
    score = tmp_path / "score.mei"
    score.write_text(
        '<mei xmlns="http://www.music-encoding.org/ns/mei"><music><facsimile>'
        '<surface><graphic target="scan.jpg"/></surface></facsimile></music></mei>',
        encoding="utf-8",
    )
    for path in [
        tmp_path / "schema.rng",
        tmp_path / "profile.json",
        tmp_path / "validation/editorial-works.json",
        tmp_path / "validation/rules.py",
        tmp_path / "scripts/validate_corpus.py",
        tmp_path / "scripts/refresh_editorial_reports.py",
    ]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    plan = {
        "works": [work],
        "files": [score],
        "unlisted_files": [],
        "schema": tmp_path / "schema.rng",
        "profile_path": tmp_path / "profile.json",
        "manifest": {"works": [work], "scope": "1 numbered work / 0 SSWV"},
    }
    monkeypatch.setattr(mod, "plan_corpus_validation", lambda **kw: plan)
    calls = {"n": 0}

    def validated(work, **kw):
        calls["n"] += 1
        path = tmp_path / work["file"]
        record = {
            "camat": {},
            "completion_status": "completed",
            "mei_conformance": "passed",
            "consumer_diagnostics": "passed",
            "executions": {},
            "options": mod._effective_options(False),
            "dependency_versions": {},
            "ddt": {"mode": "review", "publication_acceptance": "needs-review"},
            "inputs": [{"path": str(path), "sha256_before": mod.digest(path), "unchanged": True}],
        }
        return SimpleNamespace(record=record, findings=[], passed=True)

    monkeypatch.setattr(mod, "validate_work", validated)
    assert mod.refresh_reports(root=tmp_path, output_dir=tmp_path / "out1") == 0
    assert calls["n"] == 1

    graphic.write_bytes(b"jpeg-bytes-changed")
    calls["n"] = 0
    mod.refresh_reports(root=tmp_path, output_dir=tmp_path / "out-graphic")
    assert calls["n"] == 1

    dest = score.with_name("score_consistency_report.csv")
    real_copy = mod.shutil.copyfile

    def racing_copy(src_path, dst_path, *args, **kwargs):
        real_copy(src_path, dst_path, *args, **kwargs)
        Path(dst_path).write_text("tampered-during-copy\n", encoding="utf-8")

    monkeypatch.setattr(mod.shutil, "copyfile", racing_copy)
    calls["n"] = 0
    monkeypatch.setattr(mod, "validate_work", validated)
    mod.refresh_reports(root=tmp_path, output_dir=tmp_path / "out-toctou")
    assert calls["n"] == 1
    monkeypatch.setattr(mod.shutil, "copyfile", real_copy)

    (tmp_path / "validation/editorial-reports.json").write_text("{not-json", encoding="utf-8")
    calls["n"] = 0
    assert mod.refresh_reports(root=tmp_path, output_dir=tmp_path / "out-full", full=True) == 0
    assert calls["n"] == 1


def test_anonymous_rest_ledger_and_strict_batch_cli(tmp_path: Path):
    from scripts.fix_rest_placements import main as rest_main
    from scripts.fix_rest_placements import optimize_rest_placements

    mei = tmp_path / "anon.mei"
    mei.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef>
      <staffGrp symbol="brace">
        <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="2"/>
        <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="2"/>
      </staffGrp>
    </scoreDef>
    <section>
      <measure xml:id="m1" n="1">
        <staff n="1"><layer n="1">
          <rest dur="4"/>
          <note xml:id="n1" dur="2" oct="4" pname="c"/>
          <note xml:id="n2" dur="2" oct="4" pname="d"/>
        </layer></staff>
        <staff n="2"><layer n="1">
          <note xml:id="n3" dur="1" oct="3" pname="c"/>
          <note xml:id="n4" dur="1" oct="3" pname="d"/>
        </layer></staff>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>
""",
        encoding="utf-8",
    )
    out, report = optimize_rest_placements(mei, strict_coverage=False)
    anon_rows = [row for row in report["placement_ledger"] if row.get("rest_id") is None]
    # Anonymous rests may or may not move; the ledger key must still be structural when they do.
    for row in anon_rows:
        assert row["rest_id"] is None
        assert row.get("structural_key") is not None

    ok = tmp_path / "ok.mei"
    bad = tmp_path / "bad.mei"
    ok.write_bytes(out)
    bad.write_bytes(out)
    before_bad = bad.read_bytes()
    import scripts.fix_rest_placements as fr

    real_opt = fr.optimize_rest_placements

    def wrapped(path, **kw):
        result_bytes, rep = real_opt(path, **kw)
        if Path(path).name == "bad.mei":
            rep = dict(rep)
            rep["residual_collision_count"] = 1
            rep["residual_collisions"] = [{"rest_id": "forced"}]
        return result_bytes, rep

    fr.optimize_rest_placements = wrapped
    json_out = tmp_path / "batch.json"
    try:
        rc = rest_main([str(ok), str(bad), "--strict", "--json-out", str(json_out), "--in-place"])
    finally:
        fr.optimize_rest_placements = real_opt
    assert rc == 1
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert isinstance(payload, list) and len(payload) == 2
    assert bad.read_bytes() == before_bad


@pytest.mark.skipif(
    not (ROOT / "01_scheidt_tabulatura_nova_final/part3_17_credo_in_unum_deum_corr.mei").is_file(),
    reason="Published credo missing",
)
def test_part3_17_ym909zy_stable(tmp_path: Path):
    from scripts.fix_rest_placements import optimize_rest_placements

    src = ROOT / "01_scheidt_tabulatura_nova_final/part3_17_credo_in_unum_deum_corr.mei"
    published = etree.fromstring(src.read_bytes())
    before = published.xpath(".//*[@xml:id='ym909zy']", namespaces={"xml": "http://www.w3.org/XML/1998/namespace"})[0]
    work = tmp_path / "credo.mei"
    work.write_bytes(src.read_bytes())
    out, _ = optimize_rest_placements(work)
    after = etree.fromstring(out).xpath(".//*[@xml:id='ym909zy']", namespaces={"xml": "http://www.w3.org/XML/1998/namespace"})[0]
    assert after.get("loc") == before.get("loc")
    assert after.get("ho") == before.get("ho")
    assert after.get("ploc") == before.get("ploc")
    assert after.get("oloc") == before.get("oloc")


@pytest.mark.skipif(
    not (ROOT / "validation/runs/part1_08_courante/stage3/bsb00023110_00076_stage3.mei").is_file(),
    reason="Courante Stage 3 missing",
)
def test_finalize_keeps_shared_render_dir_after_commit(tmp_path: Path, monkeypatch):
    from edition_pipeline.finalize import finalize_work
    import importlib.util

    helper_spec = importlib.util.spec_from_file_location(
        "c1_finalize_helpers", ROOT / "tests/test_track_c1_finalize_and_cli.py"
    )
    helpers = importlib.util.module_from_spec(helper_spec)
    helper_spec.loader.exec_module(helpers)
    fake_root, spec, s3_dir, raw = helpers._stage_fake_repo(tmp_path)

    def fake_run(cmd, **kwargs):
        class P:
            returncode = 0
            stdout = ""
            stderr = ""

        joined = " ".join(str(c) for c in cmd)
        if "render_3pane_review.py" in joined:
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            work_key = cmd[cmd.index("--work-key") + 1]
            renders = Path(cmd[cmd.index("--render-dir") + 1])
            renders.mkdir(parents=True, exist_ok=True)
            (renders / f"{work_key}_work_p01.svg").write_text("<svg></svg>", encoding="utf-8")
            html = out_dir / f"review_{work_key}_p01_00076.html"
            html.write_text("<html></html>", encoding="utf-8")
            html.with_suffix(".meta.json").write_text("{}\n", encoding="utf-8")
        elif "--out" in cmd:
            Path(cmd[cmd.index("--out") + 1]).write_text("<html></html>", encoding="utf-8")
        return P()

    monkeypatch.setattr("edition_pipeline.finalize.subprocess.run", fake_run)
    result = finalize_work(
        spec,
        root=fake_root,
        skip_reports=True,
        skip_site=True,
        skip_gate=True,
        skip_replay_gate=True,
        skip_position_gate=True,
        render_review=True,
        update_review_status=False,
        update_provenance=False,
    )
    shared = s3_dir / "part2_99_courante_smoke_work_edited_renders"
    assert shared.is_dir()
    assert list(shared.glob("*.svg"))
    receipt = result["receipt"]
    inventory = receipt["directory_artifacts"]["review_renders:part2_99_courante_smoke_work_edited_renders"]["files"]
    live = [
        {"path": p.relative_to(shared).as_posix(), "sha256": __import__("hashlib").sha256(p.read_bytes()).hexdigest()}
        for p in sorted(shared.rglob("*"))
        if p.is_file() and not p.is_symlink()
    ]
    assert live == inventory


def test_ho_fallback_uses_shifted_box_and_cumulative_bound():
    src = (ROOT / "scripts/fix_rest_placements.py").read_text(encoding="utf-8")
    assert "for ob in all_ink" in src
    assert "abs(new_ho - base_ho) > 3.0" in src
    assert "original_render_for_keep" not in src
    assert 'x_in_map.get(target_sn' in src


def test_prune_stale_renders_never_deletes_external_scan_or_outside_files(tmp_path: Path):
    render_dir = tmp_path / "work_edited_renders"
    render_dir.mkdir()
    outside_scan = tmp_path / "bsb00023110_00147.jpg"
    outside_scan.write_bytes(b"original-scan-bytes")
    outside_victim = tmp_path / "keep_outside.png"
    outside_victim.write_bytes(b"do-not-delete")
    stale_inside = render_dir / "work_p99.svg"
    stale_inside.write_text("<svg/>", encoding="utf-8")
    kept_inside = render_dir / "work_p01.svg"
    kept_inside.write_text("<svg/>", encoding="utf-8")
    symlink_inside = render_dir / "work_p02.svg"
    symlink_inside.symlink_to(outside_scan)

    prior_manifest = {
        "verovio": {
            "page_svgs": [str(stale_inside), str(outside_victim)],
            "systems": [{"png": str(outside_victim)}],
        },
        "facs_crops_by_surface": {
            "1": {"source_image": str(outside_scan), "systems": [{"png": str(outside_victim)}]},
        },
    }
    assert outside_scan not in r3._iter_render_files({}, prior_manifest["facs_crops_by_surface"])

    r3._prune_stale_renders(
        render_dir,
        "work",
        prior_manifest=prior_manifest,
        keep_paths=[kept_inside],
    )
    assert outside_scan.is_file() and outside_scan.read_bytes() == b"original-scan-bytes"
    assert outside_victim.is_file() and outside_victim.read_bytes() == b"do-not-delete"
    assert symlink_inside.is_symlink()
    assert kept_inside.is_file()
    assert not stale_inside.exists()


def test_layer1_rest_ignores_unplaced_layer2_mrest_wall(tmp_path: Path):
    from scripts.fix_rest_placements import optimize_rest_placements

    mei = tmp_path / "sim_mrest.mei"
    mei.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei" meiversion="5.1+CMN">
  <meiHead><fileDesc><titleStmt><title>t</title></titleStmt><pubStmt/></fileDesc></meiHead>
  <music><body><mdiv><score>
    <scoreDef>
      <staffGrp symbol="brace">
        <staffDef n="1" lines="5" clef.shape="G" clef.line="2" meter.count="4" meter.unit="2"/>
        <staffDef n="2" lines="5" clef.shape="F" clef.line="4" meter.count="4" meter.unit="2"/>
      </staffGrp>
    </scoreDef>
    <section>
      <measure xml:id="m1" n="1">
        <staff n="1">
          <layer n="1"><mRest xml:id="s1_l1_r1"/></layer>
          <layer n="2">
            <note xml:id="s1_l2_n1" dur="1" oct="4" pname="c"/>
            <note xml:id="s1_l2_n2" dur="1" oct="4" pname="f"/>
          </layer>
        </staff>
        <staff n="2">
          <layer n="1">
            <space xml:id="s2_l1_sp1" dur="1"/>
            <rest xml:id="s2_l1_r1" dur="4"/>
            <note xml:id="s2_l1_n1" dur="4" oct="3" pname="f" stem.dir="up"/>
            <note xml:id="s2_l1_n2" dur="2" oct="3" pname="a" stem.dir="up"/>
          </layer>
          <layer n="2">
            <mRest xml:id="s2_l2_r1"/>
          </layer>
        </staff>
      </measure>
    </section>
  </score></mdiv></body></music>
</mei>
""",
        encoding="utf-8",
    )
    out, report = optimize_rest_placements(mei)
    assert report["residual_collision_count"] == 0
    root_el = etree.fromstring(out)
    r1 = root_el.xpath(".//*[@xml:id='s2_l1_r1']", namespaces={"xml": "http://www.w3.org/XML/1998/namespace"})[0]
    r2 = root_el.xpath(".//*[@xml:id='s2_l2_r1']", namespaces={"xml": "http://www.w3.org/XML/1998/namespace"})[0]
    assert int(r1.get("loc")) <= 8
    assert int(r2.get("loc")) <= 2

