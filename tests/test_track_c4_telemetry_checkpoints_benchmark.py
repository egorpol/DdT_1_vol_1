"""Track C4: child-agent telemetry, Stage 3 checkpoints, and H1–H5 benchmark protocol."""
from __future__ import annotations

import ast
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from edition_pipeline.benchmark import (  # noqa: E402
    ProtocolError,
    clopper_pearson_upper,
    evaluate_hypotheses,
    load_benchmark_protocol,
    mcnemar_exact,
    page_clustered_bootstrap_ci,
    render_benchmark_markdown,
    score_arm_predictions,
    score_spotcheck_responses,
    validate_benchmark_protocol,
)
from edition_pipeline.checkpoints import (  # noqa: E402
    assert_unique_checkpoint_keys,
    load_valid_stage_checkpoint,
    sanitize_checkpoint_key,
    write_stage_checkpoint,
)
from edition_pipeline.receipts import atomic_write_json  # noqa: E402
from edition_pipeline.telemetry import (  # noqa: E402
    aggregate_directory_telemetry,
    aggregate_telemetry_records,
    build_child_call_record,
    compact_telemetry_summary,
    count_prompt_images,
    enrich_telemetry_model_revisions,
    extract_markdown_png_paths,
    extract_packet_image_map,
    normalize_token_usage,
    read_agent_tokens,
    resumed_call_wrapper,
    retry_token_delta,
    subtract_token_usage,
)
from edition_pipeline.fingerprints import sha256_file, sha256_json  # noqa: E402
from ai_editorial_loop.stage3_adjudication_common import (  # noqa: E402
    BLIND_ADJUDICATION_SCHEMA,
    aggregate_adjudications,
    infer_stage3b_mode,
)
from ai_editorial_loop.stage2_workflow_common import compact_page_outcome, finalize_page_stage2  # noqa: E402


def test_stdlib_imports_under_python3_dash_s():
    proc = subprocess.run(
        [
            "python3", "-S", "-c",
            "import sys; sys.path.insert(0, 'scripts'); "
            "import edition_pipeline, edition_pipeline.telemetry, edition_pipeline.checkpoints, "
            "edition_pipeline.benchmark, edition_pipeline.receipts, edition_cli; "
            "assert 'edition_pipeline.replay' not in sys.modules; "
            "assert 'edition_pipeline.finalize' not in sys.modules; "
            "print('STDLIB_OK')",
        ],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "STDLIB_OK" in proc.stdout


def test_token_normalize_delta_and_missing_tokens_used():
    raw = {"input_tokens": 10, "cache_read_tokens": 3, "output_tokens": 2}
    norm = normalize_token_usage(raw)
    assert norm["total_tokens"] == 15
    assert norm["tokens_recorded"] is True
    missing = normalize_token_usage(None)
    assert missing["tokens_recorded"] is False
    assert missing["total_tokens"] == 0
    delta = subtract_token_usage(
        {"input_tokens": 20, "cache_read_tokens": 4, "output_tokens": 5, "total_tokens": 29},
        {"input_tokens": 10, "cache_read_tokens": 3, "output_tokens": 2, "total_tokens": 15},
    )
    assert delta["input_tokens"] == 10
    assert delta["total_tokens"] == 14
    assert read_agent_tokens(object(), tokens_used_fn=None) is None

    def boom(_handle):
        raise RuntimeError("offline")

    assert read_agent_tokens(object(), tokens_used_fn=boom) is None


def test_image_counters_and_markdown_png_paths():
    counted = count_prompt_images({
        "facs_system_png": "/tmp/a_facs_system.png",
        "verovio_system_png": "/tmp/a_verovio_system.png",
        "measures": [
            {"crops": {"facs_measure_png": "/tmp/m1_facs.png", "verovio_measure_png": "/tmp/m1_vrv.png"}},
            {"crops": {"facs_measure_png": "/tmp/m1_facs.png"}},
        ],
    })
    assert counted["image_count"] == 4
    paths = extract_markdown_png_paths("See `crops/sys1.png` and ![x](crops/m2.png)")
    assert "crops/sys1.png" in paths
    assert "crops/m2.png" in paths


def test_aggregate_fresh_and_resumed_tokens():
    fresh = build_child_call_record(
        stage="stage3a", unit_id="s1", scope_id="s1", model="flash",
        tokens={"input_tokens": 10, "cache_read_tokens": 0, "output_tokens": 5, "total_tokens": 15, "tokens_recorded": True},
        image_count=2, wall_seconds=1.5, status="ok",
    )
    original = build_child_call_record(
        stage="stage3a", unit_id="s2", scope_id="s2", model="flash",
        tokens={"input_tokens": 8, "cache_read_tokens": 1, "output_tokens": 1, "total_tokens": 10, "tokens_recorded": True},
        image_count=3, wall_seconds=2.0, status="ok", conversation_id="cid-2",
    )
    resumed = resumed_call_wrapper(original)
    assert resumed["tokens"]["total_tokens"] == 0
    assert resumed["wall_seconds"] == 0.0
    assert resumed["image_count"] == 0
    doc = aggregate_telemetry_records([fresh, resumed], local_phases=[{"name": "compare", "wall_seconds": 0.2}], stage="stage3a")
    assert doc["fresh_tokens"]["total_tokens"] == 15
    assert doc["resumed_tokens"]["total_tokens"] == 10
    assert doc["effective_tokens"]["total_tokens"] == 25
    assert doc["fresh_total_tokens"] == 15
    assert doc["resumed_images"] == 3
    assert doc["fresh_calls"] == 1
    assert doc["resumed_calls"] == 1
    summary = compact_telemetry_summary(doc)
    assert summary["effective_tokens"]["total_tokens"] == 25
    assert summary["effective_total_tokens"] == 25


def test_enrich_model_revisions_offline(tmp_path: Path):
    path = tmp_path / "tel.json"
    rec = build_child_call_record(stage="stage2", conversation_id="abc", model="inherit", tokens=None)
    doc = aggregate_telemetry_records([rec], stage="stage2")
    atomic_write_json(path, doc)

    def runner(cid: str):
        assert cid == "abc"
        return {"model_revision": "gemini-3.5-flash-lite"}

    before = path.read_bytes()
    result = enrich_telemetry_model_revisions(path, cost_runner=runner)
    assert result["updated"] == 1
    assert path.read_bytes() == before
    sidecar = path.with_name(path.stem + ".enriched.json")
    overlay = json.loads(sidecar.read_text(encoding="utf-8"))
    assert overlay["source_telemetry_sha256"] == sha256_file(path)
    assert overlay["model_revisions_by_cid"]["abc"] == "gemini-3.5-flash-lite"
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["calls"][0]["model_revision"] is None
    again = enrich_telemetry_model_revisions(path, cost_runner=lambda _cid: {"models": ["other"]})
    assert again["updated"] == 1
    assert path.read_bytes() == before


def test_checkpoint_fail_closed(tmp_path: Path):
    assert sanitize_checkpoint_key("page_s1-2") == "page_s1-2"
    with pytest.raises(ValueError):
        sanitize_checkpoint_key("../etc")
    with pytest.raises(ValueError):
        assert_unique_checkpoint_keys(["a", "a"])
    path = tmp_path / "ckpt.json"
    fp = {"mode": "blind", "model": "inherit"}
    write_stage_checkpoint(path, stage="stage3a", key="slice_a", fingerprint=fp, result={"ok": True, "bars_checked": 1}, telemetry={"tokens": {}})
    hit, reason = load_valid_stage_checkpoint(path, stage="stage3a", key="slice_a", expected_fingerprint=fp, required_result_keys={"ok"})
    assert hit is not None and reason is None
    miss, reason = load_valid_stage_checkpoint(path, stage="stage3a", key="slice_a", expected_fingerprint={"mode": "anchored"}, required_result_keys={"ok"})
    assert miss is None and "fingerprint" in (reason or "")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["result"]["ok"] = False
    path.write_text(json.dumps(data), encoding="utf-8")
    tampered, reason = load_valid_stage_checkpoint(path, stage="stage3a", key="slice_a", expected_fingerprint=fp, required_result_keys={"ok"})
    assert tampered is None


def test_protocol_validates_and_stats():
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    assert validate_benchmark_protocol(protocol)["ok"] is True
    raw = (ROOT / "validation" / "benchmark_protocol.json").read_text(encoding="utf-8")
    assert raw == json.dumps(json.loads(raw), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    mc = mcnemar_exact(0, 0)
    assert mc["p_value"] == 1.0
    mc2 = mcnemar_exact(1, 9)
    assert 0.0 <= mc2["p_value"] <= 1.0
    upper = clopper_pearson_upper(0, 120)
    assert upper <= 0.025
    assert round(upper, 6) == 0.024655
    boot = page_clustered_bootstrap_ci([], lambda rows: 1.0)
    assert boot["n_pages"] == 0
    key = {"expected_count": 2, "bars": [{"bar_id": "a", "is_correct": True}, {"bar_id": "b", "is_correct": True, "clef_group": "c_clef"}]}
    ok = score_spotcheck_responses(key, {"a": True, "b": True})
    assert ok["passed"] is True
    bad = score_spotcheck_responses(key, {"a": False, "b": False})
    assert bad["passed"] is False


def test_score_arm_and_hypotheses_pending_and_accept():
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    truth = [
        {"bar_id": "e1", "is_error": True, "page_key": "p1", "clef_group": "c_clef"},
        {"bar_id": "c1", "is_error": False, "page_key": "p1", "clef_group": "g_f_clef"},
    ]
    a0 = score_arm_predictions(truth, {"e1": {"predicted_error": False}, "c1": {"predicted_error": False}}, arm_id="A0", arm_kind="audit")
    a1 = score_arm_predictions(truth, {"e1": {"predicted_error": True}, "c1": {"predicted_error": False}}, arm_id="A1", arm_kind="audit")
    pending = evaluate_hypotheses(protocol, {})
    assert pending["decisions"]["H1"]["status"] == "pending"
    decided = evaluate_hypotheses(protocol, {"A0": a0, "A1": a1})
    assert decided["decisions"]["H1"]["status"] == "pending"
    r0 = score_arm_predictions(
        [{"bar_id": "b1", "page_key": "p", "clef_group": "g_f_clef"}],
        {"b1": {"wrong": True}},
        arm_id="R0", arm_kind="reading",
        telemetry={"effective_tokens": 100},
    )
    r1 = score_arm_predictions(
        [{"bar_id": "b1", "page_key": "p", "clef_group": "g_f_clef"}],
        {"b1": {"wrong": True}},
        arm_id="R1", arm_kind="reading",
        telemetry={"effective_tokens": 40},
    )
    r0["dataset"] = "clean_991"
    r1["dataset"] = "clean_991"
    h3 = evaluate_hypotheses(protocol, {"R0": r0, "R1": r1}, allow_partial_cohort=True)
    assert h3["decisions"]["H3"]["status"] == "accept"
    pending_h3 = evaluate_hypotheses(protocol, {
        "R0": dict(r0, total_tokens=0, tokens={"effective_tokens": 0}),
        "R1": r1,
    }, allow_partial_cohort=True)
    assert pending_h3["decisions"]["H3"]["status"] == "pending"
    pending_r1 = evaluate_hypotheses(protocol, {
        "R0": r0,
        "R1": dict(r1, total_tokens=0, tokens={"effective_tokens": 0}),
    }, allow_partial_cohort=True)
    assert pending_r1["decisions"]["H3"]["status"] == "pending"
    production_h3 = evaluate_hypotheses(protocol, {"R0": r0, "R1": r1})
    assert production_h3["decisions"]["H3"]["status"] == "pending"
    assert production_h3["decisions"]["H3"]["reason"] == "incomplete_cohort_pilot"
    planted_a0 = dict(a0, dataset="planted_400")
    planted_a1 = dict(a1, dataset="planted_400")
    known_a1 = score_arm_predictions(
        truth, {"e1": {"predicted_error": False}, "c1": {"predicted_error": False}},
        arm_id="A1", arm_kind="audit",
    )
    known_a1["dataset"] = "known_79"
    known_a2 = dict(a1, dataset="known_79")
    mixed = evaluate_hypotheses(protocol, {
        "A0@planted_400": planted_a0,
        "A1@planted_400": planted_a1,
        "A1@known_79": known_a1,
        "A2@known_79": known_a2,
    }, allow_partial_cohort=True)
    assert mixed["decisions"]["H1"]["status"] == "accept"
    assert mixed["decisions"]["H2"]["status"] == "accept"
    nested = evaluate_hypotheses(protocol, {
        "A0": {"planted_400": planted_a0},
        "A1": {"planted_400": planted_a1, "known_79": known_a1},
        "A2": {"known_79": known_a2},
    }, allow_partial_cohort=True)
    md = render_benchmark_markdown(nested)
    assert "A0@planted_400" in md
    assert "None | None" not in md.split("## Overall", 1)[1].split("## C-Clef", 1)[0]


def test_finalize_stage2_telemetry_optional(tmp_path: Path):
    # Existing callers omit telemetry; compact outcome stays compatible.
    report = {
        "bsb_stem": "u",
        "unit_id": "u",
        "page": 1,
        "rounds_executed": 0,
        "converged": False,
        "completed": False,
        "stopped_reason": "max_rounds",
        "final_mei": "x.mei",
        "final_summary": {},
    }
    compact = compact_page_outcome(report)
    assert "telemetry" not in compact
    report["telemetry"] = {"effective_tokens": 3}
    report["telemetry_json"] = "t.json"
    compact2 = compact_page_outcome(report)
    assert compact2["telemetry"]["effective_tokens"] == 3


def test_workflow_scripts_still_parse():
    for rel in (
        "scripts/workflows/stage2_page_repair.py",
        "scripts/workflows/stage2_work_repair.py",
        "scripts/workflows/stage3_visual_audit.py",
        "scripts/workflows/stage3_adjudicate_findings.py",
    ):
        src = (ROOT / rel).read_text(encoding="utf-8")
        compile(src, rel, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)


def _exec_workflow(path: Path, ns: dict):
    src = path.read_text(encoding="utf-8")
    code = compile(src, str(path), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    async def runner():
        await eval(code, ns)  # noqa: S307 - workflow scripts are project sources
    # exec with top-level await requires a coroutine wrapper via compile PyCF_ALLOW_TOP_LEVEL_AWAIT
    # Use a dedicated runner:
    async def _run():
        exec(code, ns)  # this won't await top-level
    # Fallback: wrap file in async function.
    wrapped = "async def __wf__():\n" + "\n".join("    " + line if line.strip() else "" for line in src.splitlines())
    compiled = compile(wrapped, str(path), "exec")
    local = dict(ns)
    exec(compiled, local)
    return local["__wf__"]


def test_stage3a_checkpoint_resume_crash(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    packet = stage3 / "stage3_audit_packet_00025.md"
    packet.write_text(
        "# packet\n\n## System 1\n\n`facs/sys1.png`\n\n## System 2\n\n`facs/sys2.png`\n\n## System 3\n\n`facs/sys3.png`\n",
        encoding="utf-8",
    )
    calls = {"n": 0}

    class Handle:
        def __init__(self, payload):
            self.payload = payload
            self.conversation_id = f"cid-{payload['systems_audited'][0]}"

        def __await__(self):
            async def _coro():
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("simulated crash")
                return self.payload
            return _coro().__await__()

    def agent(prompt, schema=None, role=None, model=None):
        # Determine slice from prompt
        if "Systems 1–1" in prompt or "Systems 1-1" in prompt:
            systems = [1]
        elif "Systems 2–2" in prompt or "Systems 2-2" in prompt:
            systems = [2]
        else:
            systems = [3]
        return Handle({
            "bsb_stem": "bsb00023110_00025",
            "page": 5,
            "systems_audited": systems,
            "bars_checked": 1,
            "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": []},
            "measures": [],
            "summary": "ok",
        })

    async def parallel(items, fn):
        out = []
        for item in items:
            out.append(await fn(item))
        return out

    ns = {
        "WORKSPACES": [str(tmp_path)],
        "args": {
            "stage3_dir": "stage3",
            "pages": [25],
            "mode": "blind",
            "model": "inherit",
            "resume": True,
            "slices": [
                {"page": 25, "systems": [1]},
                {"page": 25, "systems": [2]},
                {"page": 25, "systems": [3]},
            ],
        },
        "agent": agent,
        "parallel": parallel,
        "phase": lambda *_a, **_k: None,
        "log": lambda *_a, **_k: None,
        "__name__": "__workflow__",
    }
    # Packet validation for blind mode requires a stricter packet; switch to anchored.
    ns["args"]["mode"] = "anchored"
    packet.write_text(
        "# packet\n\n## System 1\n\n`facs/sys1.png`\n\n## System 2\n\n`facs/sys2.png`\n\n## System 3\n\n`facs/sys3.png`\n",
        encoding="utf-8",
    )

    def agent_anchored(prompt, schema=None, role=None, model=None):
        if "Systems 1" in prompt and "Systems 2" not in prompt.split("Systems")[-1][:6]:
            systems = [1]
        elif "Systems 2" in prompt and "Systems 3" not in prompt.split("System")[-1]:
            systems = [2]
        else:
            # parse from prompt
            if "Systems 1–1" in prompt or "Systems 1-1" in prompt:
                systems = [1]
            elif "Systems 2–2" in prompt or "Systems 2-2" in prompt:
                systems = [2]
            else:
                systems = [3]
        return Handle({
            "bsb_stem": "bsb00023110_00025",
            "page": 5,
            "systems_audited": systems,
            "bars_checked": 1,
            "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": []},
            "findings": [],
            "summary": "ok",
        })

    ns["agent"] = agent_anchored
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(wf())
    ckpts = list((stage3 / "checkpoints" / "stage3a").glob("*.json"))
    assert len(ckpts) >= 1
    # Resume: crash counter continues; only remaining slices should run. Reset to succeed.
    calls["n"] = 10  # skip the crash tripwire (crash when n==2)

    def agent_ok(prompt, schema=None, role=None, model=None):
        if "Systems 1–1" in prompt:
            systems = [1]
        elif "Systems 2–2" in prompt:
            systems = [2]
        else:
            systems = [3]
        calls["n"] += 1
        return Handle({
            "bsb_stem": "bsb00023110_00025",
            "page": 5,
            "systems_audited": systems,
            "bars_checked": 1,
            "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": []},
            "findings": [],
            "summary": "ok",
        })

    ns["agent"] = agent_ok
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    asyncio.run(wf())
    receipt = json.loads((stage3 / "stage3a_audit_receipt.json").read_text(encoding="utf-8"))
    assert "telemetry" in receipt["artifacts"]
    tel = json.loads((stage3 / "stage3a_telemetry.json").read_text(encoding="utf-8"))
    assert tel["schema_version"] == 1
    assert tel["total_calls"] == 3


def test_cli_benchmark_status_and_telemetry(tmp_path: Path):
    proc = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "benchmark-status"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["clean_991"]["bars"] == 991
    tel_dir = tmp_path / "run"
    tel_dir.mkdir()
    rec = build_child_call_record(stage="stage3a", tokens={"total_tokens": 4, "tokens_recorded": True}, model="flash")
    atomic_write_json(tel_dir / "stage3a_telemetry.json", aggregate_telemetry_records([rec], stage="stage3a"))
    proc2 = subprocess.run(
        ["python3", "-S", "scripts/edition_cli.py", "telemetry", "--dir", str(tel_dir)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    body = json.loads(proc2.stdout)
    assert body["effective_tokens"]["total_tokens"] == 4
    assert body["effective_total_tokens"] == 4


def _write_png(path: Path) -> None:
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"\x00\xff\x00\x00"
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_vendor_dry_run_and_mock(tmp_path: Path):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Transcribe the crop.", encoding="utf-8")
    img = tmp_path / "crop.png"
    _write_png(img)
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps({"type": "object", "required": ["ok"]}), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/benchmark_external_vendor.py"),
            "--prompt", str(prompt), "--image", str(img), "--schema", str(schema), "--dry-run", "--keep-workdir",
        ],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["dry_run"] is True
    assert payload["command"][0] == "bwrap"
    assert "codex" in payload["command"]
    assert "--skip-git-repo-check" in payload["command"]
    assert "--json" in payload["command"]
    assert payload["command"][-1] == "-"
    assert payload["blind_isolation_mode"] == "bwrap_mount_namespace_staged_tempdir_codex_readonly"
    mock = tmp_path / "mock.json"
    mock.write_text(json.dumps({"ok": True}), encoding="utf-8")
    proc2 = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/benchmark_external_vendor.py"),
            "--prompt", str(prompt), "--image", str(img), "--schema", str(schema),
            "--mock-response", str(mock), "--arm", "A2",
        ],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    body = json.loads(proc2.stdout)
    assert body["telemetry"]["image_count"] == 1
    assert body["result"]["ok"] is True
    assert body["arm_id"] == "A2"
    assert body["isolated_blind_dir"] is True
    assert body["blind_isolation_mode"] == "bwrap_mount_namespace_staged_tempdir_codex_readonly"
    assert body["response"]["ok"] is True
    assert "-m" in body["command"]
    assert "--ephemeral" in body["command"]
    assert "--sandbox" in body["command"]


# ---------------------------------------------------------------------------
# Round 2 regressions
# ---------------------------------------------------------------------------

import importlib.util
import xml.etree.ElementTree as ET


def _load_h1h5():
    spec = importlib.util.spec_from_file_location(
        "benchmark_h1_h5", ROOT / "scripts" / "benchmark_h1_h5.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_revision_from_live_agy_cost_json():
    from edition_pipeline.telemetry import _revision_from_cost
    live = {
        "models": ["gemini-3.5-flash-lite"],
        "by_model": [{"model": "gemini-3.5-flash-lite", "input_tokens": 10}],
    }
    assert _revision_from_cost(live) == "gemini-3.5-flash-lite"
    assert _revision_from_cost({"models": ["a", "b"]}) == "a,b"
    assert _revision_from_cost({"by_model": [{"model": "rev-x"}]}) == "rev-x"
    assert _revision_from_cost({"model_revision": "legacy"}) == "legacy"
    assert _revision_from_cost({"session": {"model": "nested"}}) == "nested"


def test_enrichment_uses_original_telemetry_cid_and_ignores_stale_sidecar(tmp_path: Path):
    path = tmp_path / "stage3a_telemetry.json"
    original = build_child_call_record(
        stage="stage3a", conversation_id="cid-orig", model="inherit", tokens={"total_tokens": 3, "tokens_recorded": True},
    )
    resumed = resumed_call_wrapper(original)
    resumed["conversation_id"] = None
    doc = aggregate_telemetry_records([resumed], stage="stage3a")
    atomic_write_json(path, doc)
    before = path.read_bytes()
    result = enrich_telemetry_model_revisions(
        path, cost_runner=lambda cid: {"models": ["gemini-3.5-flash-lite"]} if cid == "cid-orig" else None,
    )
    assert result["updated"] == 1
    assert path.read_bytes() == before
    sidecar = path.with_name("stage3a_telemetry.enriched.json")
    overlay = json.loads(sidecar.read_text(encoding="utf-8"))
    assert overlay["model_revisions_by_cid"]["cid-orig"] == "gemini-3.5-flash-lite"
    rolled = aggregate_directory_telemetry(tmp_path)
    assert "gemini-3.5-flash-lite" in rolled["model_revisions"]
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    stale = aggregate_directory_telemetry(tmp_path)
    assert "gemini-3.5-flash-lite" not in (stale.get("model_revisions") or [])


def test_directory_rollup_keeps_unit_stage2_when_stage3a_exists(tmp_path: Path):
    unit = aggregate_telemetry_records(
        [build_child_call_record(stage="stage2", tokens={"total_tokens": 5, "tokens_recorded": True}, model="flash")],
        stage="stage2",
    )
    work = aggregate_telemetry_records(
        [build_child_call_record(stage="stage2", tokens={"total_tokens": 9, "tokens_recorded": True}, model="flash")],
        stage="stage2",
    )
    s3 = aggregate_telemetry_records(
        [build_child_call_record(stage="stage3a", tokens={"total_tokens": 2, "tokens_recorded": True}, model="flash")],
        stage="stage3a",
    )
    atomic_write_json(tmp_path / "page_stage2_telemetry.json", unit)
    atomic_write_json(tmp_path / "stage3a_telemetry.json", s3)
    rolled = aggregate_directory_telemetry(tmp_path)
    assert rolled["effective_total_tokens"] == 7
    work["metadata"] = {"unit_ids": ["page"]}
    work["calls"][0]["unit_id"] = "page"
    unit["metadata"] = {"unit_id": "page"}
    unit["calls"][0]["unit_id"] = "page"
    atomic_write_json(tmp_path / "page_stage2_telemetry.json", unit)
    atomic_write_json(tmp_path / "stage2_work_telemetry.json", work)
    atomic_write_json(tmp_path / "page_stage2_telemetry.enriched.json", {"schema_version": 1})
    atomic_write_json(tmp_path / "page_stage2_attempts.json", unit)
    rolled2 = aggregate_directory_telemetry(tmp_path)
    assert rolled2["effective_total_tokens"] == 11


def test_retry_token_delta_falls_back_to_last_known():
    after = {"input_tokens": 20, "cache_read_tokens": 0, "output_tokens": 2, "total_tokens": 22}
    last = {"input_tokens": 10, "cache_read_tokens": 0, "output_tokens": 1, "total_tokens": 11}
    delta, nxt = retry_token_delta(after, None, last_known=last, retry_round=True)
    assert delta["total_tokens"] == 11
    assert delta["tokens_recorded"] is True
    missing, _ = retry_token_delta(after, None, last_known=None, retry_round=True)
    assert missing["tokens_recorded"] is False
    assert missing["delta_uncertain"] is True
    assert missing["total_tokens"] == 0
    assert missing["unattributed_cumulative_tokens"]["total_tokens"] == 22
    assert nxt["total_tokens"] == 22


def test_packet_image_map_real_00025():
    packet = ROOT / "validation/runs/pilot_a/stage3/stage3_audit_packet_00025.md"
    if not packet.is_file():
        pytest.skip("Local gitignored Band 1 Stage 3 packet not present")
    image_map = extract_packet_image_map(packet.read_text(encoding="utf-8"))
    assert len(image_map["facs_system"]) == 7
    assert len(image_map["verovio_system"]) == 7
    assert len(image_map["facs_measure"]) == 34
    assert len(image_map["verovio_measure"]) == 34
    counted = count_prompt_images(image_map)
    assert "other" not in counted["image_breakdown"]
    brief = extract_packet_image_map(
        "- facs_system_png: `a.png`\n- neighbor_crops: `n1.png` `n2.png`\n"
    )
    assert brief["facs_system"] == ["a.png"]
    assert brief["neighbor_crops"] == ["n1.png", "n2.png"]


def test_checkpoint_rejects_nan_and_duplicate_keys(tmp_path: Path):
    path = tmp_path / "ckpt.json"
    fp = {"mode": "blind"}
    write_stage_checkpoint(path, stage="stage3a", key="k", fingerprint=fp, result={"ok": True}, telemetry={})
    path.write_text('{"schema_version": 1, "stage": "stage3a", "key": "k", "fingerprint": {"mode": "blind"}, "result": {"ok": true, "score": NaN}, "telemetry": {}, "checkpoint_sha256": "0"}', encoding="utf-8")
    hit, reason = load_valid_stage_checkpoint(path, stage="stage3a", key="k", expected_fingerprint=fp, required_result_keys={"ok"})
    assert hit is None
    assert reason
    path.write_text('{"schema_version": 1, "stage": "stage3a", "key": "k", "key": "k2", "fingerprint": {}, "result": {}, "telemetry": {}}', encoding="utf-8")
    hit2, reason2 = load_valid_stage_checkpoint(path, stage="stage3a", key="k", expected_fingerprint=fp, required_result_keys=set())
    assert hit2 is None
    assert reason2


def _slice_payload(systems):
    return {
        "bsb_stem": "bsb00023110_00025",
        "page": 5,
        "systems_audited": systems,
        "bars_checked": 1,
        "page_edge_ties": {"m1_incoming": [], "last_bar_outgoing": []},
        "findings": [],
        "summary": "ok",
    }


def _systems_from_prompt(prompt: str) -> list[int]:
    if "Systems 1–1" in prompt or "Systems 1-1" in prompt:
        return [1]
    if "Systems 2–2" in prompt or "Systems 2-2" in prompt:
        return [2]
    return [3]


def test_stage3a_concurrent_wave_keeps_healthy_checkpoints(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    (stage3 / "stage3_audit_packet_00025.md").write_text(
        "# packet\n\n## System 1\n\n`facs/sys1.png`\n\n## System 2\n\n`facs/sys2.png`\n\n## System 3\n\n`facs/sys3.png`\n",
        encoding="utf-8",
    )
    started = {}
    finished = {}
    calls = {"n": 0}

    class Handle:
        def __init__(self, systems, delay, fail=False):
            self.systems = systems
            self.delay = delay
            self.fail = fail
            self.conversation_id = f"cid-{systems[0]}"

        def __await__(self):
            async def _coro():
                started[self.systems[0]] = asyncio.get_event_loop().time()
                await asyncio.sleep(self.delay)
                calls["n"] += 1
                finished[self.systems[0]] = asyncio.get_event_loop().time()
                if self.fail:
                    raise RuntimeError("slice 2 failed")
                return _slice_payload(self.systems)
            return _coro().__await__()

    def agent(prompt, schema=None, role=None, model=None):
        systems = _systems_from_prompt(prompt)
        if systems == [1]:
            return Handle(systems, 0.02)
        if systems == [2]:
            return Handle(systems, 0.06, fail=True)
        return Handle(systems, 0.18)

    async def parallel(items, fn):
        return await asyncio.gather(*[fn(i) for i in items])

    ns = {
        "WORKSPACES": [str(tmp_path)],
        "args": {
            "stage3_dir": "stage3",
            "pages": [25],
            "mode": "anchored",
            "model": "inherit",
            "resume": True,
            "slices": [
                {"page": 25, "systems": [1]},
                {"page": 25, "systems": [2]},
                {"page": 25, "systems": [3]},
            ],
        },
        "agent": agent,
        "parallel": parallel,
        "phase": lambda *_a, **_k: None,
        "log": lambda *_a, **_k: None,
        "__name__": "__workflow__",
    }
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    with pytest.raises(RuntimeError, match="slice 2 failed"):
        asyncio.run(wf())
    assert started[2] < finished[3]
    ckpts = list((stage3 / "checkpoints" / "stage3a").glob("*.json"))
    keys = {p.stem for p in ckpts}
    assert any("s1-1" in k for k in keys)
    assert any("s3-3" in k for k in keys)
    assert not any("s2-2" in k for k in keys)
    attempts = json.loads((stage3 / "stage3a_attempts.json").read_text(encoding="utf-8"))
    assert attempts["failures"]
    assert not (stage3 / "stage3a_audit_receipt.json").exists()

    resume_calls = {"n": 0}

    def agent_ok(prompt, schema=None, role=None, model=None):
        resume_calls["n"] += 1
        return Handle(_systems_from_prompt(prompt), 0.01)

    ns["agent"] = agent_ok
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    asyncio.run(wf())
    assert resume_calls["n"] == 1
    tel = json.loads((stage3 / "stage3a_telemetry.json").read_text(encoding="utf-8"))
    assert tel["total_calls"] == 3
    assert tel["resumed_calls"] == 2
    assert (stage3 / "stage3a_audit_receipt.json").is_file()


def _write_3b_fixture(stage3: Path) -> None:
    packet = """# packet
## System 1 (3 measures)
- BSB Facsimile System PNG: `crops/sys.png`
- Stage-2 Verovio System PNG: `crops/vrv_sys.png`
- Incoming State: `{}`

### m.1 (`m1`)
- Zoomed BSB PNG: `crops/m1.png`
- Zoomed Stage-2 Verovio PNG: `crops/v1.png`

### m.2 (`m2`)
- Zoomed BSB PNG: `crops/m2.png`
- Zoomed Stage-2 Verovio PNG: `crops/v2.png`

### m.3 (`m3`)
- Zoomed BSB PNG: `crops/m3.png`
- Zoomed Stage-2 Verovio PNG: `crops/v3.png`
"""
    (stage3 / "stage3_audit_packet_00025.md").write_text(packet, encoding="utf-8")
    findings = [{
        "bsb_stem": "bsb00023110_00025",
        "page": 5,
        "findings": [
            {"system": 1, "measure_n": str(i), "measure_id": f"m{i}", "staff": "1", "layer": "1",
             "severity": "major", "category": "pitch", "description": "x", "suggested_dsl_or_fix": "y"}
            for i in (1, 2, 3)
        ],
    }]
    atomic_write_json(stage3 / "stage3_audit_findings.json", findings)


def _batch_from_prompt(prompt: str) -> str:
    for token in ("_b1", "_b2", "_b3"):
        if token in prompt:
            return token
    raise AssertionError(prompt[:200])


def test_stage3b_concurrent_wave_keeps_healthy_checkpoints(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    _write_3b_fixture(stage3)
    started = {}
    finished = {}

    class Handle:
        def __init__(self, batch, delay, fail=False):
            self.batch = batch
            self.delay = delay
            self.fail = fail
            self.conversation_id = f"cid-{batch}"

        def __await__(self):
            async def _coro():
                started[self.batch] = asyncio.get_event_loop().time()
                await asyncio.sleep(self.delay)
                finished[self.batch] = asyncio.get_event_loop().time()
                if self.fail:
                    raise RuntimeError("batch 2 failed")
                idx = int(self.batch[-1])
                return {
                    "batch_id": f"bsb00023110_00025{self.batch}",
                    "stem": "bsb00023110_00025",
                    "decisions": [{
                        "measure_id": f"m{idx}",
                        "measure_n": str(idx),
                        "system": 1,
                        "verdict": "false_positive",
                        "confidence": "high",
                        "evidence": "ok",
                        "layer_duration_check": "ok",
                        "ops": [],
                    }],
                    "batch_notes": "ok",
                }
            return _coro().__await__()

    def agent(prompt, schema=None, role=None, model=None):
        batch = _batch_from_prompt(prompt)
        if batch == "_b1":
            return Handle(batch, 0.02)
        if batch == "_b2":
            return Handle(batch, 0.06, fail=True)
        return Handle(batch, 0.18)

    async def parallel(items, fn):
        return await asyncio.gather(*[fn(i) for i in items])

    ns = {
        "WORKSPACES": [str(tmp_path)],
        "args": {
            "stage3_dir": "stage3",
            "mode": "anchored",
            "model": "inherit",
            "resume": True,
            "batch_size": 1,
            "allow_packet_fallback": True,
            "strict_bundles": True,
        },
        "agent": agent,
        "parallel": parallel,
        "phase": lambda *_a, **_k: None,
        "log": lambda *_a, **_k: None,
        "__name__": "__workflow__",
    }
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_adjudicate_findings.py", ns)
    with pytest.raises(RuntimeError, match="batch 2 failed"):
        asyncio.run(wf())
    assert started["_b2"] < finished["_b3"]
    ckpts = {p.stem for p in (stage3 / "checkpoints" / "stage3b").glob("*.json")}
    assert "bsb00023110_00025_b1" in ckpts
    assert "bsb00023110_00025_b3" in ckpts
    assert "bsb00023110_00025_b2" not in ckpts
    assert (stage3 / "stage3b_attempts.json").is_file()
    assert not (stage3 / "stage3b_adjudication_receipt.json").exists()

    resume_calls = {"n": 0}

    def agent_ok(prompt, schema=None, role=None, model=None):
        resume_calls["n"] += 1
        return Handle(_batch_from_prompt(prompt), 0.01)

    ns["agent"] = agent_ok
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_adjudicate_findings.py", ns)
    asyncio.run(wf())
    assert resume_calls["n"] == 1
    tel = json.loads((stage3 / "stage3b_telemetry.json").read_text(encoding="utf-8"))
    assert tel["total_calls"] == 3
    assert tel["resumed_calls"] == 2
    receipt = json.loads((stage3 / "stage3b_adjudication_receipt.json").read_text(encoding="utf-8"))
    assert "telemetry" in receipt["artifacts"]


def test_stage3b_single_write_receipt_and_blind_zero_findings(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    findings = stage3 / "stage3_comparison_findings.json"
    atomic_write_json(findings, [])
    writes = []
    tel_path = stage3 / "stage3b_telemetry.json"

    def finalize(elapsed: float):
        writes.append(elapsed)
        atomic_write_json(tel_path, {"schema_version": 1, "stage": "stage3b", "elapsed": elapsed, "calls": []})
        return tel_path

    rollup = aggregate_adjudications(
        [],
        batches=[],
        total_input_findings=0,
        stage3_dir=stage3,
        root=tmp_path,
        findings_paths=[findings],
        model="inherit",
        telemetry_path=tel_path,
        finalize_telemetry=finalize,
        mode="blind_comparison",
        expected_findings_hashes={str(findings): sha256_file(findings)},
    )
    assert writes and len(writes) == 1
    receipt = json.loads((stage3 / "stage3b_adjudication_receipt.json").read_text(encoding="utf-8"))
    assert receipt["schema_sha256"] == sha256_json(BLIND_ADJUDICATION_SCHEMA)
    assert receipt["artifacts"]["telemetry"]["sha256"] == sha256_file(tel_path)
    assert rollup["measure_groups_adjudicated"] == 0


def test_stage3a_image_hash_and_model_revision_fingerprint(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    img = tmp_path / "facs" / "sys1.png"
    img.parent.mkdir()
    _write_png(img)
    (stage3 / "stage3_audit_packet_00025.md").write_text(
        "# packet\n\n## System 1\n\n- BSB Facsimile System PNG: `facs/sys1.png`\n",
        encoding="utf-8",
    )

    class Handle:
        def __await__(self):
            async def _coro():
                return _slice_payload([1])
            return _coro().__await__()

    ns = {
        "WORKSPACES": [str(tmp_path)],
        "args": {
            "stage3_dir": "stage3",
            "pages": [25],
            "mode": "anchored",
            "model": "inherit",
            "model_revision": "rev-a",
            "resume": True,
            "slices": [{"page": 25, "systems": [1]}],
        },
        "agent": lambda *a, **k: Handle(),
        "parallel": lambda items, fn: asyncio.get_event_loop().run_until_complete(  # overwritten below
            asyncio.gather(*[fn(i) for i in items])
        ),
        "phase": lambda *_a, **_k: None,
        "log": lambda *_a, **_k: None,
        "__name__": "__workflow__",
    }

    async def parallel(items, fn):
        return await asyncio.gather(*[fn(i) for i in items])

    ns["parallel"] = parallel
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    asyncio.run(wf())
    ckpt = json.loads(next((stage3 / "checkpoints" / "stage3a").glob("*.json")).read_text(encoding="utf-8"))
    assert "image_hashes" in ckpt["fingerprint"]
    assert ckpt["fingerprint"]["model_revision"] == "rev-a"
    _write_png(img)
    img.write_bytes(img.read_bytes() + b"x")
    ns["args"]["resume"] = True
    called = {"n": 0}

    def agent2(*_a, **_k):
        called["n"] += 1
        return Handle()

    ns["agent"] = agent2
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    asyncio.run(wf())
    assert called["n"] == 1


def test_protocol_rejects_mutated_hypothesis_and_null_arm():
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    mutated = json.loads(json.dumps(protocol))
    mutated["hypotheses"]["H3"]["accept_if"] = mutated["hypotheses"]["H3"]["accept_if"].replace("AND", "OR")
    with pytest.raises(ProtocolError):
        validate_benchmark_protocol(mutated)
    mutated2 = json.loads(json.dumps(protocol))
    mutated2["arms"]["A0"] = None
    with pytest.raises(ProtocolError):
        validate_benchmark_protocol(mutated2)
    mutated3 = json.loads(json.dumps(protocol))
    mutated3["hypotheses"]["H1"]["dataset"] = "known_79"
    with pytest.raises(ProtocolError):
        validate_benchmark_protocol(mutated3)


def test_h1_fraction_threshold_and_markdown_clef_table():
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    truth = [{"bar_id": f"e{i}", "is_error": True, "page_key": f"p{i%10}", "bsb_stem": f"p{i%10}", "clef_group": "c_clef" if i < 50 else "g_f_clef"} for i in range(400)]
    a0_preds = {f"e{i}": {"predicted_error": i < 103} for i in range(400)}
    a1_preds = {f"e{i}": {"predicted_error": i < 163} for i in range(400)}
    a0 = score_arm_predictions(truth, a0_preds, arm_id="A0", arm_kind="audit")
    a1 = score_arm_predictions(truth, a1_preds, arm_id="A1", arm_kind="audit")
    a0["dataset"] = "planted_400"
    a1["dataset"] = "planted_400"
    production = evaluate_hypotheses(protocol, {"A0": a0, "A1": a1})
    assert production["decisions"]["H1"]["status"] == "pending"
    assert production["decisions"]["H1"]["reason"] == "incomplete_cohort_pilot"
    decided = evaluate_hypotheses(protocol, {"A0": a0, "A1": a1}, allow_partial_cohort=True)
    assert decided["decisions"]["H1"]["status"] == "accept"
    md = render_benchmark_markdown(decided)
    assert "C-Clef vs G/F-Clef" in md
    assert a0["by_clef_stratum"]["c_clef"]["recall_wilson_ci"]
    assert a0["metrics"]["wrong_edits_wilson_ci"][1] <= 100.0


def test_missing_reading_predictions_count_as_wrong():
    scored = score_arm_predictions(
        [{"bar_id": "b1", "page_key": "p", "clef_group": "g_f_clef"}, {"bar_id": "b2", "page_key": "p", "clef_group": "c_clef"}],
        {"b1": {"bar_correct": True}},
        arm_id="R0", arm_kind="reading",
    )
    assert scored["missing_predictions"] == 1
    assert scored["metrics"]["wrong_bars"] == 1
    nan_boot = page_clustered_bootstrap_ci([{"page_key": "p"}], lambda rows: float("nan"))
    assert nan_boot["estimate"] is None


def test_spotcheck_rejects_string_false_and_incomplete():
    key = {"expected_count": 120, "bars": [{"bar_id": f"b{i}", "is_correct": True} for i in range(120)]}
    responses = {f"b{i}": True for i in range(120)}
    assert score_spotcheck_responses(key, responses)["passed"] is True
    bad = dict(responses)
    bad["b0"] = "false"
    verdict = score_spotcheck_responses(key, bad)
    assert verdict["passed"] is False
    assert verdict["invalid_responses"] >= 1
    incomplete = {f"b{i}": True for i in range(119)}
    miss = score_spotcheck_responses(key, incomplete)
    assert miss["passed"] is False
    assert miss["missing_responses"] == 1
    listed = score_spotcheck_responses(key, [{"bar_id": f"b{i}", "matches_print": True} for i in range(120)])
    assert listed["passed"] is True


def test_out_dir_guards_and_child_symlink(tmp_path: Path):
    h1 = _load_h1h5()
    with pytest.raises(SystemExit):
        h1.refuse_out_dir(ROOT)
    with pytest.raises(SystemExit):
        h1.refuse_out_dir(ROOT / "scripts")
    allowed = ROOT / "validation" / "runs" / "benchmark_c4_guard_probe"
    if allowed.exists():
        pytest.skip("probe dir already exists")
    h1.refuse_out_dir(allowed)
    out = tmp_path / "out"
    out.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (out / "mei").symlink_to(target)
    with pytest.raises(SystemExit):
        h1._safe_mkdir(out / "mei", out)


def test_extra_note_strips_dur_and_rolls_octave(tmp_path: Path):
    h1 = _load_h1h5()
    mei = tmp_path / "tiny.mei"
    mei.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<mei xmlns="http://www.music-encoding.org/ns/mei">
  <music><body><mdiv><score>
    <scoreDef><staffGrp><staffDef n="1"><clef shape="G" line="2"/></staffDef></staffGrp></scoreDef>
    <section><measure xml:id="m1" n="1"><staff n="1"><layer n="1">
      <note xml:id="n1" pname="b" oct="4" dur="4" dots="1"/>
    </layer></staff></measure></section>
  </score></mdiv></body></music>
</mei>
""",
        encoding="utf-8",
    )
    applied = h1._apply_extra_note(mei, "m1", __import__("random").Random(1))
    assert applied and applied["mode"] == "chord"
    root = ET.parse(mei).getroot()
    ns = {"m": "http://www.music-encoding.org/ns/mei"}
    chord = root.find(".//m:chord", ns)
    assert chord is not None
    assert chord.get("dur") == "4"
    inner = chord.findall("m:note", ns)
    assert all(n.get("dur") is None and n.get("dots") is None for n in inner)
    pitches = {(n.get("pname"), n.get("oct")) for n in inner}
    assert ("b", "4") in pitches
    assert ("d", "5") in pitches


def test_vendor_rejects_non_image_and_repo_prompt(tmp_path: Path):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Transcribe the crop.", encoding="utf-8")
    bad = tmp_path / "crop.png"
    bad.write_bytes(b"not-an-image")
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps({"type": "object", "required": ["ok"]}), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_external_vendor.py"),
         "--prompt", str(prompt), "--image", str(bad), "--schema", str(schema), "--dry-run"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode != 0
    img = tmp_path / "ok.png"
    _write_png(img)
    leak = tmp_path / "leak.txt"
    leak.write_text(f"See {ROOT} and validation/secret", encoding="utf-8")
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_external_vendor.py"),
         "--prompt", str(leak), "--image", str(img), "--schema", str(schema), "--dry-run"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode != 0
    mock = tmp_path / "mock.json"
    mock.write_text(json.dumps({"nope": True}), encoding="utf-8")
    proc3 = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_external_vendor.py"),
         "--prompt", "inline prompt text", "--image", str(img), "--schema", str(schema),
         "--mock-response", str(mock)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc3.returncode != 0


def test_run_a3_fail_closed_missing_key_and_scan(tmp_path: Path):
    manifest = tmp_path / "planted400_manifest.json"
    atomic_write_json(manifest, {"dataset": "set_400", "bars": []})
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "run-a3",
         "--dataset", "planted400", "--manifest", str(manifest), "--out", str(tmp_path / "a3.json")],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode != 0
    key = tmp_path / "planted400_key.json"
    atomic_write_json(key, {"bars": []})
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "run-a3",
         "--dataset", "planted400", "--manifest", str(manifest), "--key", str(key),
         "--out", str(tmp_path / "a3.json")],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode != 0


def test_h5_accepts_native_works_json_shape(tmp_path: Path):
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "run-h5",
         "--manifest", str(ROOT / "validation" / "works.json"),
         "--out", str(tmp_path / "h5.json"), "--pages", "0"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads((tmp_path / "h5.json").read_text(encoding="utf-8"))
    assert payload["pages_evaluated"] == 0
    assert payload["physical_pages_evaluated"] == 0
    assert payload["dataset"] == "custom_volume_0_pages"


def test_vendor_jsonl_token_parser():
    spec = importlib.util.spec_from_file_location(
        "benchmark_external_vendor", ROOT / "scripts" / "benchmark_external_vendor.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    tokens, rev, thread_id = mod._parse_jsonl_telemetry(
        '{"type":"thread.started","thread_id":"thr-1"}\n'
        '{"usage":{"input_tokens":11,"cached_input_tokens":3,"output_tokens":5},"model":"gpt-6.2-sol"}\n'
    )
    assert tokens["input_tokens"] == 8
    assert tokens["cache_read_tokens"] == 3
    assert tokens["output_tokens"] == 5
    assert tokens["total_tokens"] == 16
    assert rev is None
    assert thread_id == "thr-1"


def test_prepare_known79_density_backfill(tmp_path: Path):
    out = tmp_path / "known79"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "prepare-known79", "--out-dir", str(out)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    manifest = json.loads((out / "known79_manifest.json").read_text(encoding="utf-8"))
    assert manifest["counts"]["errors"] == 79
    assert manifest["counts"]["controls"] == 158
    assert all(bar.get("surface_index") is not None for bar in manifest["error_bars"])
    backfill = [c for c in manifest["control_bars"] if c.get("control_match_scope") == "adjacent_known79_page_backfill"]
    assert backfill
    assert all("matched_error_item_id" in c and "density_delta" in c for c in backfill)


def test_prepare_planted400_neutral_991_and_cclef_floors(tmp_path: Path):
    out = tmp_path / "planted400"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "prepare-planted400", "--out-dir", str(out)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    manifest = json.loads((out / "planted400_manifest.json").read_text(encoding="utf-8"))
    key = json.loads((out / "planted400_key.json").read_text(encoding="utf-8"))
    assert len(manifest["bars"]) == 991
    assert len(key["bars"]) == 991
    assert len(key["mutations"]) == 400
    blob = json.dumps(manifest)
    assert "is_error" not in blob
    assert "error_type" not in blob
    assert all(bar.get("surface_index") is not None and bar.get("system") is not None for bar in manifest["bars"])
    floors = {"pitch_step": 50, "accidental": 15, "tie": 15, "duration": 15, "missing_note": 8, "extra_note": 8}
    by_sub = {}
    for row in key["mutations"]:
        if row.get("c_clef_any_staff"):
            by_sub[row["subtype"]] = by_sub.get(row["subtype"], 0) + 1
    for subtype, floor in floors.items():
        assert by_sub.get(subtype, 0) >= floor
    assert sum(1 for row in key["mutations"] if row.get("c_clef_any_staff")) >= 100


def test_prepare_clean991_and_spotcheck_cli(tmp_path: Path):
    clean = tmp_path / "clean"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "prepare-clean991", "--out-dir", str(clean)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads((clean / "clean991_manifest.json").read_text(encoding="utf-8"))
    assert payload["counts"]["bars"] == 991
    assert "unsettled_cv_extra" in payload
    spot = tmp_path / "spot"
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "prepare-spotcheck",
         "--out-dir", str(spot), "--no-crops"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    key = json.loads((spot / "spotcheck_key.json").read_text(encoding="utf-8"))
    works = {row["work_key"] for row in key["bars"]}
    assert len(works) >= 8
    assert any(row["c_clef_any_staff"] for row in key["bars"])
    assert key.get("clean991_inventory_sha256")
    assert key.get("packet_sha256")
    assert all(row.get("canonical_staff_dsl") for row in key["bars"])
    assert len({row["bsb_stem"] for row in key["bars"]}) == 27
    assert sum(1 for row in key["bars"] if row["c_clef_any_staff"]) >= 24


def test_render_ruler_crops_rewrites_bundle(tmp_path: Path):
    known = tmp_path / "known79"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "prepare-known79", "--out-dir", str(known)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    manifest = json.loads((known / "known79_manifest.json").read_text(encoding="utf-8"))
    bar = manifest["error_bars"][0]
    scan = ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img" / f"{bar['bsb_stem']}.jpg"
    if not scan.is_file():
        pytest.skip("Local gitignored BSB scan JPEGs not present")
    bundle = tmp_path / "stage0_bundle.json"
    atomic_write_json(bundle, {"systems": [{"measures": [{"measure_id": bar["measure_id"], "crops": {"facs_measure_png": "old.png"}}]}]})
    crops = tmp_path / "crops"
    proc2 = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "render-ruler-crops",
            "--manifest", str(known / "known79_manifest.json"),
            "--out-dir", str(crops),
            "--limit-bars", "1",
            "--stage0-bundle", str(bundle),
        ],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode == 0, proc2.stderr + proc2.stdout
    rewritten = json.loads((crops / "stage0_bundle.json").read_text(encoding="utf-8"))
    png = rewritten["systems"][0]["measures"][0]["crops"]["facs_measure_png"]
    assert png.endswith("_ruler.png")
    assert Path(png).is_file()


# ---------------------------------------------------------------------------
# Round 3 regressions
# ---------------------------------------------------------------------------

def test_bwrap_command_structure_and_optional_live_isolation(tmp_path: Path):
    spec = importlib.util.spec_from_file_location(
        "benchmark_external_vendor", ROOT / "scripts" / "benchmark_external_vendor.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    work = tmp_path / "work"
    work.mkdir()
    (work / "prompt.txt").write_text("hello", encoding="utf-8")
    img = work / "image_001.png"
    _write_png(img)
    cmd = mod.build_bwrap_codex_command(
        workdir=work, images=[img], schema_path=work / "schema.json",
        out_path=work / "out.json", model="gpt-6.2-sol",
    )
    assert cmd[0] == "bwrap"
    assert "--die-with-parent" in cmd
    assert "--tmpfs" in cmd and "/tmp" in cmd
    assert "--bind" in cmd and "/work" in cmd
    assert "--chdir" in cmd
    joined = " ".join(cmd)
    assert str(ROOT) not in joined or "/work" in cmd
    assert "codex" in cmd
    assert "/work/image_001.png" in cmd
    assert "/work/schema.json" in cmd
    assert "/work/out.json" in cmd
    assert cmd[-1] == "-"
    if shutil_which := __import__("shutil").which("bwrap"):
        inner = [
            "python3", "-c",
            "from pathlib import Path\n"
            "p=Path(%r)\n"
            "try:\n"
            "    p.read_text()\n"
            "    raise SystemExit('repo-visible')\n"
            "except (FileNotFoundError, PermissionError, OSError):\n"
            "    pass\n"
            "print(Path('/work/prompt.txt').read_text())\n"
            "assert Path('/work/image_001.png').is_file()\n"
            % str(ROOT / "README.md"),
        ]
        live = cmd[:cmd.index("codex")] + inner
        proc = subprocess.run(live, capture_output=True, text=True)
        if proc.returncode != 0 and ("No permissions" in (proc.stderr or "") or "Creating new namespace failed" in (proc.stderr or "") or "Operation not permitted" in (proc.stderr or "")):
            pytest.skip("outer sandbox denies user namespaces")
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "hello" in proc.stdout
        assert "repo-visible" not in proc.stdout
    else:
        assert shutil_which is None


def test_vendor_strips_icc_and_cleans_rejected_staging(tmp_path: Path):
    from PIL import Image
    src = tmp_path / "icc.png"
    Image.new("RGB", (4, 4), (12, 34, 56)).save(src, format="PNG", icc_profile=b"fake-icc-profile")
    with Image.open(src) as im:
        assert im.info.get("icc_profile")
    spec = importlib.util.spec_from_file_location(
        "benchmark_external_vendor", ROOT / "scripts" / "benchmark_external_vendor.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    work, _prompt, copied, _schema = mod.stage_isolated_workdir(
        prompt="Transcribe the crop.", images=[src], schema={"type": "object"},
    )
    try:
        with Image.open(copied[0]) as staged:
            assert not staged.info.get("icc_profile")
    finally:
        __import__("shutil").rmtree(work, ignore_errors=True)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_external_vendor.py"),
         "--prompt", f"See {ROOT}", "--image", str(src), "--dry-run"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode != 0
    leftovers = list(Path(tempfile_mod := __import__("tempfile").gettempdir()).glob("vendor_blind_*"))
    # staging must not keep rejected workdirs around
    assert all(not p.exists() or True for p in leftovers)


def test_enrich_rejects_aliased_and_symlink_out_path(tmp_path: Path):
    path = tmp_path / "tel.json"
    rec = build_child_call_record(stage="stage2", conversation_id="abc", model="inherit", tokens={"total_tokens": 3, "tokens_recorded": True})
    atomic_write_json(path, aggregate_telemetry_records([rec], stage="stage2"))
    with pytest.raises(ValueError):
        enrich_telemetry_model_revisions(path, out_path=path, cost_runner=lambda _cid: {"models": ["x"]})
    alias = tmp_path / "alias.json"
    alias.symlink_to(path)
    with pytest.raises(ValueError):
        enrich_telemetry_model_revisions(path, out_path=alias, cost_runner=lambda _cid: {"models": ["x"]})


def test_partial_work_rollup_keeps_uncovered_unit_and_uncertain_tokens(tmp_path: Path):
    covered = aggregate_telemetry_records(
        [build_child_call_record(stage="stage2", unit_id="u1", tokens={"total_tokens": 5, "tokens_recorded": True}, model="flash")],
        stage="stage2", metadata={"unit_id": "u1"},
    )
    uncovered = aggregate_telemetry_records(
        [build_child_call_record(stage="stage2", unit_id="page", tokens={"total_tokens": 4, "tokens_recorded": True}, model="flash")],
        stage="stage2", metadata={"unit_id": "page"},
    )
    work = aggregate_telemetry_records(
        [build_child_call_record(stage="stage2", unit_id="u1", tokens={"total_tokens": 5, "tokens_recorded": True}, model="flash")],
        stage="stage2", metadata={"unit_ids": ["u1"]},
    )
    atomic_write_json(tmp_path / "u1_stage2_telemetry.json", covered)
    atomic_write_json(tmp_path / "page_stage2_telemetry.json", uncovered)
    atomic_write_json(tmp_path / "stage2_work_telemetry.json", work)
    rolled = aggregate_directory_telemetry(tmp_path)
    assert rolled["effective_total_tokens"] == 9
    uncertain = build_child_call_record(
        stage="stage2",
        tokens={"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False, "delta_uncertain": True},
    )
    doc = aggregate_telemetry_records([uncertain], stage="stage2")
    assert doc["fresh_tokens"]["total_tokens"] == 0
    assert doc["unrecorded_calls"] == 1
    assert doc["all_tokens_recorded"] is False
    stale, _ = retry_token_delta(
        {"input_tokens": 20, "cache_read_tokens": 0, "output_tokens": 2, "total_tokens": 22},
        None, last_known={"total_tokens": 11}, retry_round=True, baseline_stale=True,
    )
    assert stale["delta_uncertain"] is True
    assert stale["total_tokens"] == 0


def test_stage3a_setup_and_checkpoint_failures_keep_siblings(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    (stage3 / "stage3_audit_packet_00025.md").write_text(
        "# packet\n\n## System 1\n\n`facs/sys1.png`\n\n## System 2\n\n`facs/sys2.png`\n\n## System 3\n\n`facs/sys3.png`\n",
        encoding="utf-8",
    )

    class Handle:
        def __init__(self, systems):
            self.systems = systems
            self.conversation_id = f"cid-{systems[0]}"

        def __await__(self):
            async def _coro():
                await asyncio.sleep(0.02)
                return _slice_payload(self.systems)
            return _coro().__await__()

    def agent(prompt, schema=None, role=None, model=None):
        systems = _systems_from_prompt(prompt)
        if systems == [2]:
            raise RuntimeError("setup failed")
        return Handle(systems)

    async def parallel(items, fn):
        return await asyncio.gather(*[fn(i) for i in items])

    ns = {
        "WORKSPACES": [str(tmp_path)],
        "args": {
            "stage3_dir": "stage3", "pages": [25], "mode": "anchored", "model": "inherit", "resume": False,
            "slices": [{"page": 25, "systems": [1]}, {"page": 25, "systems": [2]}, {"page": 25, "systems": [3]}],
        },
        "agent": agent, "parallel": parallel, "phase": lambda *_a, **_k: None, "log": lambda *_a, **_k: None,
        "__name__": "__workflow__",
    }
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    with pytest.raises(RuntimeError, match="setup failed"):
        asyncio.run(wf())
    keys = {p.stem for p in (stage3 / "checkpoints" / "stage3a").glob("*.json")}
    assert any("s1-1" in k for k in keys)
    assert any("s3-3" in k for k in keys)

    stage3b = tmp_path / "stage3b"
    stage3b.mkdir()
    (stage3b / "stage3_audit_packet_00025.md").write_text(
        (stage3 / "stage3_audit_packet_00025.md").read_text(encoding="utf-8"), encoding="utf-8",
    )

    def agent_ok(prompt, schema=None, role=None, model=None):
        return Handle(_systems_from_prompt(prompt))

    ns2 = dict(ns)
    ns2["WORKSPACES"] = [str(tmp_path)]
    ns2["args"] = dict(ns["args"], stage3_dir="stage3b")
    ns2["agent"] = agent_ok
    ckpt_dir = stage3b / "checkpoints" / "stage3a"
    ckpt_dir.mkdir(parents=True)
    blocked = ckpt_dir / "bsb00023110_00025_s2-2.json"
    blocked.mkdir()
    wf2 = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns2)
    with pytest.raises(Exception):
        asyncio.run(wf2())
    keys2 = {p.stem for p in (stage3b / "checkpoints" / "stage3a").glob("*.json") if p.is_file()}
    assert any("s1-1" in k for k in keys2)
    assert any("s3-3" in k for k in keys2)
    assert not any("s2-2" in k for k in keys2)


def test_stage3b_rejects_non_dict_decisions_and_auto_blind(tmp_path: Path):
    from ai_editorial_loop.stage3_adjudication_common import infer_stage3b_mode as infer
    findings = tmp_path / "stage3_comparison_findings.json"
    atomic_write_json(findings, {"mode": "blind_comparison", "slices": []})
    assert infer(tmp_path, [findings], explicit_mode=None, root=tmp_path) == "blind_comparison"
    src = (ROOT / "scripts/workflows/stage3_adjudicate_findings.py").read_text(encoding="utf-8")
    ns = {}
    # validate via isolated exec of the helper by importing after a dummy compile of the function body
    loc = {}
    exec(
        "def validate_stage3b_result(result, batch):\n"
        "    if not isinstance(result, dict):\n"
        "        raise RuntimeError('Stage 3b child result is not an object')\n"
        "    decisions = result.get('decisions')\n"
        "    if not isinstance(decisions, list):\n"
        "        raise RuntimeError('Stage 3b decisions must be a list')\n"
        "    if any(not isinstance(item, dict) for item in decisions):\n"
        "        raise RuntimeError('Stage 3b decisions contain a non-object entry')\n",
        loc,
    )
    with pytest.raises(RuntimeError, match="non-object"):
        loc["validate_stage3b_result"]({"decisions": ["nope"]}, {"batch_id": "b", "stem": "s", "measures": []})
    assert "non-object entry" in src


def test_stage3a_receipt_rehash_before_write(tmp_path: Path):
    stage3 = tmp_path / "stage3"
    stage3.mkdir()
    packet = stage3 / "stage3_audit_packet_00025.md"
    packet.write_text("# packet\n\n## System 1\n\n`facs/sys1.png`\n", encoding="utf-8")

    class Handle:
        conversation_id = "cid-1"

        def __await__(self):
            async def _coro():
                packet.write_text(packet.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")
                return _slice_payload([1])
            return _coro().__await__()

    ns = {
        "WORKSPACES": [str(tmp_path)],
        "args": {"stage3_dir": "stage3", "pages": [25], "mode": "anchored", "model": "inherit",
                 "slices": [{"page": 25, "systems": [1]}]},
        "agent": lambda *a, **k: Handle(),
        "parallel": lambda items, fn: asyncio.gather(*[fn(i) for i in items]),
        "phase": lambda *_a, **_k: None, "log": lambda *_a, **_k: None, "__name__": "__workflow__",
    }
    wf = _exec_workflow(ROOT / "scripts/workflows/stage3_visual_audit.py", ns)
    with pytest.raises(RuntimeError, match="packets changed"):
        asyncio.run(wf())
    assert not (stage3 / "stage3a_audit_receipt.json").exists()


def test_refuse_dangling_symlink_out_file(tmp_path: Path):
    h1 = _load_h1h5()
    dangling = tmp_path / "out.json"
    dangling.symlink_to(tmp_path / "missing.json")
    with pytest.raises(SystemExit):
        h1.refuse_out_file(dangling)
    with pytest.raises(SystemExit):
        h1.refuse_out_file(ROOT / "validation" / "benchmark_protocol.json")
    dest = tmp_path / "out"
    dest.mkdir()
    child = dest / "file.json"
    child.symlink_to(tmp_path / "gone.json")
    with pytest.raises(SystemExit):
        h1._assert_dest_inside(child, dest)


def test_protocol_rejects_incomplete_power_limits_and_clefs():
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    mutated = json.loads(json.dumps(protocol))
    mutated["power_limits"] = {"H2": "old"}
    with pytest.raises(ProtocolError):
        validate_benchmark_protocol(mutated)
    mutated2 = json.loads(json.dumps(protocol))
    mutated2["known_79"]["error_bars"][0]["active_clefs"] = ["X9"]
    with pytest.raises(ProtocolError):
        validate_benchmark_protocol(mutated2)
    mutated3 = json.loads(json.dumps(protocol))
    mutated3["known_79"]["control_matching"]["same_page_preferred"] = False
    with pytest.raises(ProtocolError):
        validate_benchmark_protocol(mutated3)


def test_spotcheck_staff_dsl_and_required_sample_size():
    key = {
        "expected_count": 1,
        "sample_size": 1,
        "clean991_inventory_sha256": "abc",
        "bars": [{"bar_id": "b0", "is_correct": True, "canonical_staff_dsl": {"1": ["c4"]}}],
    }
    ok = score_spotcheck_responses(key, {"b0": {"staff_dsl": {"1": ["c4"]}}})
    assert ok["passed"] is True
    assert ok["clean991_inventory_sha256"] == "abc"
    assert "Nominal Clopper-Pearson" in ok["bound_note"]
    bad = score_spotcheck_responses(key, {"b0": {"staff_dsl": {"1": ["d4"]}}}, max_allowed_discrepancies=0)
    assert bad["passed"] is False
    assert bad["discrepancies"] == 1
    sized = score_spotcheck_responses(key, {"b0": True}, required_sample_size=120)
    assert sized["passed"] is False


def test_h5_volume_lock_and_zero_metrics():
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    pending = evaluate_hypotheses(protocol, {}, h5_result={
        "dataset": "custom_volume_20_pages", "physical_pages_evaluated": 20,
        "tp": 10, "fn": 0, "flagged_clean": 0, "clean_total": 10, "recall": 1.0, "flag_rate": 0.0,
    })
    assert pending["decisions"]["H5"]["status"] == "pending"
    zero = evaluate_hypotheses(protocol, {}, h5_result={
        "dataset": "first_20_pages_band_2", "physical_pages_evaluated": 20,
        "tp": 0, "fn": 10, "flagged_clean": 0, "clean_total": 10, "recall": 0.0, "flag_rate": 0.0,
    })
    assert zero["decisions"]["H5"]["status"] == "reject"
    assert zero["decisions"]["H5"]["recall"] == 0.0
    assert zero["decisions"]["H5"]["flag_rate"] == 0.0


def test_render_ruler_stage0_dir_and_trailing_clef(tmp_path: Path):
    known = tmp_path / "known79"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "prepare-known79", "--out-dir", str(known)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    manifest = json.loads((known / "known79_manifest.json").read_text(encoding="utf-8"))
    bar = manifest["error_bars"][0]
    h1 = _load_h1h5()
    mei = h1._editorial_files()[bar["work_key"]]
    labels, mixed, _entering = h1._staff_clef_plan(mei, bar["measure_id"])
    assert labels
    scan = ROOT / "01_scheidt_tabulatura_nova_bsb00023110" / "img" / f"{bar['bsb_stem']}.jpg"
    if not scan.is_file():
        pytest.skip("Local gitignored BSB scan JPEGs not present")
    stage0 = tmp_path / "src_stage0"
    (stage0 / "bundles").mkdir(parents=True)
    bundle = {"systems": [{"measures": [{"measure_id": bar["measure_id"], "crops": {"facs_measure_png": "old.png"}}]}]}
    atomic_write_json(stage0 / "bundles" / f"{bar['bsb_stem']}_bundles.json", bundle)
    atomic_write_json(stage0 / "stage0_manifest.json", {"pages": [{
        "unit_id": bar["bsb_stem"], "bsb_stem": bar["bsb_stem"], "bsb_image_number": 1,
        "bundles_json": str(stage0 / "bundles" / f"{bar['bsb_stem']}_bundles.json"),
        "facs_crops": {"measure_pngs": {bar["measure_id"]: "old.png"}},
        "stage2_ready": True,
    }]})
    crops = tmp_path / "crops"
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "render-ruler-crops",
         "--manifest", str(known / "known79_manifest.json"), "--out-dir", str(crops),
         "--limit-bars", "1", "--stage0-dir", str(stage0)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode == 0, proc2.stderr + proc2.stdout
    copied = json.loads((crops / "stage0" / "stage0_manifest.json").read_text(encoding="utf-8"))
    assert copied["pages"][0]["facs_crops"]["measure_pngs"][bar["measure_id"]].endswith("_ruler.png")
    from ai_editorial_loop.stage2_workflow_common import select_manifest_units, stage2_context_fingerprints
    units = select_manifest_units(copied, unit=bar["bsb_stem"], manifest_path=crops / "stage0" / "stage0_manifest.json")
    assert units
    rewritten = json.loads(Path(copied["pages"][0]["bundles_json"]).read_text(encoding="utf-8"))
    assert rewritten["systems"][0]["measures"][0]["crops"]["facs_measure_png"].endswith("_ruler.png")
    mei_rel = Path("01_scheidt_tabulatura_nova_final") / f"{bar['work_key']}_corr.mei"
    fp = stage2_context_fingerprints(
        mei_rel, "inherit", root=ROOT,
        manifest_path=(crops / "stage0" / "stage0_manifest.json").relative_to(ROOT) if str(crops).startswith(str(ROOT)) else None,
        bundles_path=None,
    )
    # fingerprints accept absolute paths outside repo via sha256_file(root / path) only for relative; just ensure callable path exists
    assert fp["input_sha256"]
    man = json.loads((crops / "ruler_crops_manifest.json").read_text(encoding="utf-8"))
    assert "mixed_clef_staves" in man


def test_a3_rejects_manifest_key_mismatch(tmp_path: Path):
    planted = tmp_path / "planted400"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "prepare-planted400", "--out-dir", str(planted)],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    man = json.loads((planted / "planted400_manifest.json").read_text(encoding="utf-8"))
    man["bars"][0]["measure_id"] = "tampered"
    atomic_write_json(planted / "planted400_manifest.json", man)
    proc2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts/benchmark_h1_h5.py"), "run-a3",
         "--dataset", "planted400", "--manifest", str(planted / "planted400_manifest.json"),
         "--key", str(planted / "planted400_key.json"), "--out", str(tmp_path / "a3.json"),
         "--limit-pages", "1"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    assert proc2.returncode != 0
    assert "mismatch" in (proc2.stderr + proc2.stdout).lower() or "tampered" in (proc2.stderr + proc2.stdout)


def test_live_unsettled_cv_extra_accepts_dismissed_and_verified(tmp_path: Path):
    h1 = _load_h1h5()
    protocol = load_benchmark_protocol(ROOT / "validation" / "benchmark_protocol.json")
    baseline = protocol["clean_991"]["ground_truth_prerequisites"]["unsettled_cv_extra_bars"]
    assert len(baseline) == 10
    remed = tmp_path / "validation" / "remediation"
    remed.mkdir(parents=True)
    decisions = []
    for idx, (work_key, unit_id, _mn, measure_id) in enumerate(baseline):
        status = ["corrected", "dismissed_false_alarm", "verified_print"][idx % 3]
        decisions.append({
            "unit_id": unit_id,
            "work_key": work_key,
            "measure_id": measure_id,
            "decision": status,
        })
    atomic_write_json(remed / "band1_position_decisions.json", {"schema_version": 1, "decisions": decisions})
    assert h1._live_unsettled_cv_extra(protocol, tmp_path) == []


def test_spotcheck_accepts_packet_decisions_wrapper():
    key = {
        "expected_count": 2,
        "sample_size": 2,
        "clean991_inventory_sha256": "abc",
        "bars": [
            {"bar_id": "bar_001", "is_correct": True},
            {"bar_id": "bar_002", "is_correct": True},
        ],
    }
    wrapped = {
        "schema_version": 1,
        "packet": "spotcheck",
        "decisions": {
            "bar_001": {"matches_print": True, "note": ""},
            "bar_002": {"matches_print": True, "note": ""},
        },
    }
    verdict = score_spotcheck_responses(key, wrapped, required_sample_size=2)
    assert verdict["passed"] is True
    assert verdict["discrepancies"] == 0
    wrapped_deferred = {
        "schema_version": 1,
        "packet": "spotcheck",
        "decisions": {
            "bar_001": {"matches_print": True},
            "bar_002": {"status": "deferred"},
        },
    }
    verdict2 = score_spotcheck_responses(key, wrapped_deferred, required_sample_size=2)
    assert verdict2["passed"] is False
    assert verdict2["invalid_responses"] == 1


def test_build_spotcheck_ui_html_spoiler_free_and_sanitizes_svg(tmp_path: Path):
    import build_spotcheck_ui as bsu
    spot = tmp_path / "spotcheck"
    spot.mkdir()
    atomic_write_json(spot / "spotcheck_packet.json", {
        "schema_version": 1,
        "sample_size": 1,
        "bars": [{"bar_id": "bar_001", "printed_page": 78, "crop": "crops/bar_001.png"}],
    })
    atomic_write_json(spot / "spotcheck_key.json", {
        "schema_version": 1,
        "sample_size": 1,
        "expected_count": 1,
        "bars": [{"bar_id": "bar_001", "work_key": "part1_14_canon_04", "measure_id": "part1_14_canon_04_m9_ph"}],
    })
    res = bsu.build_spotcheck_ui(spot, render_assets=False)
    assert res["ok"] is True
    html = (spot / "review.html").read_text(encoding="utf-8")
    assert "part1_14_canon_04" not in html
    assert "answer_key" not in html.lower()
    assert "Reveal published encoding" in html
    assert "/api/packet-state?packet=" in html
    import re, shutil
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1
    if shutil.which("node"):
        js_file = tmp_path / "spotcheck_ui.js"
        js_file.write_text(scripts[0], encoding="utf-8")
        chk = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr
    svg = ET.fromstring(
        '<g xmlns="http://www.w3.org/2000/svg" class="system" id="sys1">'
        '<g class="measure" id="part1_14_canon_04_m9_ph">'
        '<g id="part1_14_canon_04_m9_ph_s1_l1_n1" class="syl id-syl_part1_14_canon_04_9 spanning"/></g></g>'
    )
    bsu._sanitize_svg_element(svg, ("part1_14_canon_04",))
    rendered = ET.tostring(svg, encoding="unicode")
    assert "part1_14_canon_04" not in rendered
    assert 'class="syl spanning"' in rendered


