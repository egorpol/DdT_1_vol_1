"""Integration tests for the shared review bundle and the per-work transaction."""
from __future__ import annotations

import errno
import http.client
import io
import json
import sys
import threading
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import apply_review_exports as apply
import review_server as server

OLD = "2026-12-17T01:00:00.000Z"
NEW = "2026-12-18T01:00:00.000Z"
API = "/api/review-state"


def storage_key(stem: str, work: str, number: int) -> str:
    return f"{server.STORAGE_PREFIX}{stem}:{work}_corr:review_{work}_p{number:02d}_{stem[-5:]}"


def grade(note: str, timestamp: str | None = None) -> dict:
    entry = {"system_grades": {"1": {"grade": "pass", "note": note}}}
    if timestamp is not None:
        entry["saved_utc"] = timestamp
    return entry


class MemoryConnection:
    """Transport for exercising the HTTP parser when the sandbox denies loopback sockets."""

    def __init__(self, request: bytes = b""):
        self.request = request
        self.response = io.BytesIO()

    def makefile(self, *_):
        return io.BytesIO(self.request)

    def sendall(self, data):
        self.response.write(data)


@contextmanager
def http_requests(root: Path, state_file: Path):
    try:
        httpd = server.create_server(root=root, state_file=state_file, port=0)
    except PermissionError as exc:
        if exc.errno not in (errno.EPERM, errno.EACCES):
            raise
        httpd = None

    if httpd is not None:
        port = httpd.server_port
        worker = threading.Thread(target=httpd.serve_forever)
        worker.start()
    else:
        port = 8000
        store = server.ReviewStateStore(state_file)

    def request(method="GET", route=API, body=None, headers=None, raw=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else raw
        fields = {"Host": f"127.0.0.1:{port}", **(headers or {})}
        if data is not None:
            fields.setdefault("Content-Length", str(len(data)))
        if httpd is not None:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(method, route, body=data, headers=fields)
            response = conn.getresponse()
        else:
            head = "\r\n".join([f"{method} {route} HTTP/1.0", *(f"{k}: {v}" for k, v in fields.items()), "", ""])
            connection = MemoryConnection(head.encode("ascii") + (data or b""))
            server.ReviewRequestHandler(connection, ("127.0.0.1", 0), SimpleNamespace(server_port=port),
                                        root=root.resolve(), store=store)
            response = http.client.HTTPResponse(MemoryConnection(connection.response.getvalue()), method=method)
            response.begin()
        try:
            content = response.read()
            if route.startswith("/api/"):
                assert response.getheader("Content-Type") == "application/json; charset=utf-8"
                assert response.getheader("Cache-Control") == "no-store"
                content = json.loads(content)
            return response.status, content
        finally:
            response.close()
            if httpd is not None:
                conn.close()

    try:
        yield request, port
    finally:
        if httpd is not None:
            httpd.shutdown()
            worker.join()
            httpd.server_close()


def test_server_sync_merge_clear_errors_and_static_confinement(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "index.html").write_text("Workbench")
    outside = tmp_path / "secret.html"
    outside.write_text("outside")
    (root / "escape.html").symlink_to(outside)
    (root / "nested").mkdir()
    (root / "nested/index.html").symlink_to(outside)
    state = root / "validation/runs/local_review_state.json"
    key = storage_key("bsb00023110_00031", "test", 1)
    route = API + "?" + urlencode({"key": key})

    with http_requests(root, state) as (request, port):
        status, bundle = request()
        assert status == 200 and bundle["entries"] == {} and bundle["server"] is True
        assert bundle["kind"] == server.BUNDLE_KIND and bundle["format_version"] == 1
        assert bundle["state_file"] == str(state)
        assert not state.exists()

        assert request("GET", "/") == (200, b"Workbench")
        for path in ("/../secret.html", "/%2e%2e/secret.html", "/escape.html", "/nested/"):
            assert request("GET", path)[0] == 403
        assert request("GET", "/api/unknown")[0] == 404
        (root / "calibration_key.json").write_text("{}", encoding="utf-8")
        (root / "nested" / "foo_calibration_key.json").write_text("{}", encoding="utf-8")
        assert request("GET", "/calibration_key.json")[0] == 403
        assert request("GET", "/nested/foo_calibration_key.json")[0] == 403
        assert request("GET", "/api/calibration-state")[0] == 400
        cal_route = "/api/calibration-state?" + urlencode({"run": "demo"})
        status, cal_bundle = request("GET", cal_route)
        assert status == 200 and cal_bundle["entries"] == {}
        prod_key = storage_key("bsb00023110_00031", "test", 1)
        assert request("POST", cal_route, body={"storage_key": prod_key, "payload": grade("nope")})[0] == 400
        cal_key = "ddt-01-calibration-v1:demo:page:review_cal"
        cal_payload = {
            "storage_key": cal_key,
            "payload": {"grades": {"m1": {
                "grade": "minor", "note": "planted", "seconds": 1.5,
                "graded_utc": NEW, "reviewer": "Ada", "target_sha256": "abc",
                "grading_method": "manual", "note_resolved": False,
            }}},
            "saved_utc": NEW,
        }
        assert request("POST", cal_route, body=cal_payload, headers={"Origin": f"http://localhost:{port}"})[0] == 200
        assert request("GET", cal_route)[1]["entries"][cal_key]["grades"]["m1"]["seconds"] == 1.5
        assert request("GET", API)[1]["entries"] == {}
        assert request("GET", API + "?key=")[0] == 400
        assert request("DELETE", API)[0] == 400
        assert request("POST", body={"storage_key": "wrong", "payload": {}})[0] == 400
        assert request("POST", headers={"Content-Length": "abc"})[0] == 400
        assert request("POST", headers={"Content-Length": str(server.MAX_BODY_BYTES + 1)})[0] == 413
        assert request("POST", raw=b"{oops")[0] == 400

        initial = {"storage_key": key, "entry": grade("Vérifié"), "saved_utc": NEW}
        forbidden = {"Origin": "https://evil.example"}
        assert request("POST", body=initial, headers=forbidden)[0] == 403
        assert request("POST", body=initial, headers={"Origin": f"http://127.0.0.1:{port + 1}"})[0] == 403
        assert not state.exists()

        status, result = request("POST", body=initial, headers={"Origin": f"http://localhost:{port}"})
        assert status == 200 and result["stored_keys"] == [key] and result["entry_count"] == 1
        assert state.read_text().endswith("\n")
        assert "Vérifié" in state.read_text()
        assert request("DELETE", route, headers=forbidden)[0] == 403
        for older in (grade("old", OLD), grade("untimestamped"), grade("broken", "yesterday")):
            assert request("POST", body={"entries": {key: older}})[1]["stored_keys"] == []
        assert request("GET", route)[1]["entry"]["system_grades"]["1"]["note"] == "Vérifié"
        merge = {"entries": {key: grade("same time", NEW)}, "mode": "merge"}
        assert request("POST", body=merge)[1]["stored_keys"] == [key]
        assert request("POST", body={"entries": {key: grade("forced")}, "force": True})[1]["stored_keys"] == [key]
        assert request("POST", body={"storage_key": key, "clear": True})[1]["removed_keys"] == [key]
        assert request("GET", route)[1]["entry"] is None
        assert request("POST", body=initial)[0] == 200
        # Bulk merge clear honors timestamps: older/untimestamped clears are ignored, newer clear deletes.
        assert request("POST", body={"entries": {key: {"clear": True, "saved_utc": OLD}}, "mode": "merge"})[1]["removed_keys"] == []
        assert request("POST", body={"entries": {key: {"clear": True}}, "mode": "merge"})[1]["removed_keys"] == []
        assert request("POST", body={"entries": {key: {"clear": True, "saved_utc": NEW}}, "mode": "merge"})[1]["removed_keys"] == [key]
        assert request("GET", route)[1]["entry"] is None
        assert request("POST", body=initial)[0] == 200
        empty = {"storage_key": key, "payload": {"grades": {"m1": {"note": " \n "}}}}
        assert request("POST", body=empty)[1]["removed_keys"] == [key]
        assert request("POST", body=initial)[0] == 200
        assert request("POST", body={"entries": {}, "mode": "replace"})[1]["removed_keys"] == [key]
        assert request("POST", body=initial)[0] == 200
        assert request("DELETE", route, headers={"Origin": f"http://[::1]:{port}"}) == (
            200, {"ok": True, "server": True, "removed": True, "entry_count": 0},
        )

        state.write_bytes(b'{"entries":')
        assert request("GET")[0] == 500
        assert request("POST", body=initial)[0] == 500
        assert request("DELETE", route)[0] == 500
        assert state.read_bytes() == b'{"entries":'
        with pytest.raises(server.ReviewStateError, match="Invalid review state"):
            server.ReviewStateStore(state).read()


def test_simultaneous_posts_and_separate_stores_do_not_drop_entries(tmp_path):
    state = tmp_path / "state.json"
    stores = [server.ReviewStateStore(state), server.ReviewStateStore(state)]

    def payload(i):
        return {"storage_key": f"{server.STORAGE_PREFIX}page:review_{i}", "payload": grade(f"review {i}")}

    with http_requests(tmp_path, state) as (request, _):
        def post(i):
            if i % 2:
                return request("POST", body=payload(i))[0]
            stores[i % 4 // 2].update(payload(i))
            return 200

        with ThreadPoolExecutor(max_workers=8) as pool:
            assert list(pool.map(post, range(36))) == [200] * 36
        assert len(request()[1]["entries"]) == 36


def write_mei(root: Path, key: str, stems=("bsb00023110_00098", "bsb00023110_00099")):
    path = root / f"{key}_corr.mei"
    surfaces = []
    section = []
    for i, stem in enumerate(stems, 1):
        surfaces.append(
            f'<surface xml:id="{key}_s{i}" ulx="0" uly="0" lrx="100" lry="100">'
            f'<graphic target="{stem}.jpg"/>'
            f'<zone xml:id="{key}_z{i}" type="measure" ulx="0" uly="0" lrx="50" lry="50"/>'
            f'<zone xml:id="{key}_z{i}b" type="measure" ulx="50" uly="0" lrx="100" lry="50"/>'
            f'</surface>'
        )
        section.append(
            f'<pb n="{i}" facs="#{key}_s{i}"/>'
            f'<measure xml:id="{key}_m{i}" n="{i}" facs="#{key}_z{i}"/>'
            f'<sb/>'
            f'<measure xml:id="{key}_m{i}b" n="{i}b" facs="#{key}_z{i}b"/>'
        )
    path.write_text(
        f'<mei xmlns="{apply.MEI_NS}"><music><facsimile>{"".join(surfaces)}</facsimile>'
        f'<body><mdiv><score><section>{"".join(section)}</section></score></mdiv></body></music></mei>'
    )
    return path


def entry(work, index, scan, **fields):
    stem = f"bsb00023110_{scan:05d}"
    key = storage_key(stem, work, index)
    return key, {
        "storage_key": key,
        "saved_utc": NEW,
        "meta": {
            "workbench_version": 3, "edited_mei_rel": f"{work}_corr.mei",
            "surface_id": f"{work}_s{index}", "surface_index": index,
            "bsb_stem": stem, "physical_bsb_stem": stem, "printed_page": scan - 20,
            "review_id": key.split(":")[-1], "unit_id": f"{work}_corr",
            "total_systems": 2, "total_bars": 2,
        },
        **fields,
    }


def write_bundle(path, *entries):
    path.write_text(json.dumps({
        "kind": server.BUNDLE_KIND, "format_version": 1, "source": "index_export",
        "updated_utc": NEW, "entries": dict(entries),
    }, ensure_ascii=False, indent=2) + "\n")
    return path


def write_manifest(root, *works):
    val = root / "validation"
    val.mkdir(exist_ok=True)
    (val / "editorial-works.json").write_text(json.dumps({"works": works}))


def work(key, first="78", last="79", **fields):
    return {"key": key, "file": f"{key}_corr.mei", "printed_page_range": {"from": first, "to": last}, **fields}


def test_bundle_summary_shared_stems_work_filter_promotion_and_path_safety(tmp_path):
    tracked = {"bsb00023110_00099": {"status": "pass", "issues": 0, "mei_edits": 0}}
    write_manifest(
        tmp_path, work("canon_01", page_reviews=tracked), work("canon_02"),
        work("canon_03", editorial_status="corrected", page_reviews=tracked),
    )
    clean = {"1": {"grade": "pass"}, "2": {"grade": "pass"}}
    p1 = entry("canon_01", 1, 98, system_grades=clean)
    p2 = entry("canon_02", 1, 98, grades={"m1": {"note": "Check the tie"}, "m2": {"grade": "minor"}})
    p3 = entry("canon_02", 2, 99, system_grades={"1": {"grade": "pass"}})
    p4 = entry("canon_03", 1, 98, system_grades=clean)
    p2[1]["meta"].pop("edited_mei_rel")
    p2[1]["meta"].pop("unit_id")
    p5 = entry("canon_03", 2, 99, system_grades={"1": {"note": "  "}})
    bundle = write_bundle(tmp_path / "reviews.json", p1, p2, p3, p4, p5)

    summary = apply.inspect_review_bundle(bundle, root=tmp_path)
    assert summary["total_entries"] == 5 and summary["source"] == "index_export"
    assert [page["work_key"] for page in summary["pages_clean_pass"]] == ["canon_01", "canon_03"]
    issues = summary["pages_with_issues_no_edits"][0]
    assert issues["work_key"] == "canon_02" and issues["mei_rel"] == "canon_02_corr.mei"
    assert issues["issues"] == [
        {"kind": "bar", "id": "m1", "grade": "", "note": "Check the tie"},
        {"kind": "bar", "id": "m2", "grade": "minor", "note": ""},
    ]
    assert summary["pages_in_progress"][0]["systems_graded"] == 1
    assert summary["ready_to_promote_works"] == ["canon_01"]
    filtered = apply.inspect_review_bundle(bundle, root=tmp_path, work_keys=["canon_02"])
    assert filtered["total_entries"] == 2 and filtered["pages_clean_pass"] == []
    for escape in ("../outside.mei", str(tmp_path.parent / "outside.mei")):
        p2[1]["meta"]["edited_mei_rel"] = escape
        write_bundle(bundle, p1, p2)
        with pytest.raises(apply.ReviewApplyError, match="outside the review root"):
            apply.inspect_review_bundle(bundle, root=tmp_path)


def zone_update():
    return {"action": "update", "ulx": 1, "uly": 2, "lrx": 49, "lry": 48}


def test_bundle_stages_two_pages_once_and_composes_overrides_across_shared_scans(tmp_path, monkeypatch):
    first = write_mei(tmp_path, "one")
    second = write_mei(tmp_path, "two", stems=("bsb00023110_00098",))
    write_manifest(tmp_path, work("one"), work("two", last="78"))
    overrides = tmp_path / "validation/zone_overrides.json"
    updates = [
        entry("one", 1, 98, zone_edits={"one_z1": zone_update()}),
        entry("one", 2, 99, zone_edits={"one_z2": zone_update()}, measure_mei_edits={
            "one_m2": '<pb n="2" facs="#one_s2"/><measure xml:id="one_m2" label="draft" n="2" facs="#one_z2"/>',
        }),
        entry("two", 1, 98, zone_edits={"two_z1": zone_update()}),
    ]
    bundle = write_bundle(tmp_path / "reviews.json", *updates)
    gated = []
    regenerated = []

    def regenerate(target):
        regenerated.append(target["key"])

    def combined_gate(path, **_):
        tree = ET.parse(path)
        coords = [z.get("uly") for z in tree.findall(".//{*}zone")]
        gated.append(coords)
        if path.name == first.name:
            assert tree.find('.//{*}measure[@label="draft"]') is not None
        return {"passed": True, "blocking_error_count": 0, "warning_count": 0}

    monkeypatch.setattr(apply.regenerate_accid_ges, "write_work", regenerate)
    monkeypatch.setattr(apply, "run_deterministic_gate", combined_gate)
    before = first.read_bytes(), second.read_bytes()
    preview = apply.apply_review_bundle(bundle, root=tmp_path, dry_run=True)
    assert len(preview["pages_with_edits"]) == 3
    assert [r["pages_applied"] for r in preview["applied_works"]] == [2, 1]
    assert all(r["gate_passed"] and not r["committed"] for r in preview["applied_works"])
    assert preview["applied_works"][1]["zone_overrides"]["pages"] == {"bsb00023110_00098": 2}
    assert (first.read_bytes(), second.read_bytes()) == before
    assert not overrides.exists()

    result = apply.apply_review_bundle(bundle, root=tmp_path, dry_run=False)
    assert all(r["committed"] for r in result["applied_works"])
    assert result["applied_works"][0]["measure_mei_edits_applied"] == 1
    assert gated == [["2", "0", "2", "0"], ["2", "0"], ["2", "0", "2", "0"], ["2", "0"]]
    assert regenerated == ["one", "two", "one", "two"]
    pages = json.loads(overrides.read_text())["pages"]
    assert set(pages["bsb00023110_00098"]) == {"one_z1", "two_z1"}
    assert pages["bsb00023110_00099"]["one_z2"] == zone_update()


@pytest.mark.parametrize("failure", ["xml", "overlap", "gate", "replace"])
def test_bundle_rolls_back_both_files_when_a_work_fails(tmp_path, monkeypatch, failure):
    mei = write_mei(tmp_path, "one")
    write_manifest(tmp_path, work("one"))
    existing = '{"format_version":1,"pages":{}}\n'
    overrides = tmp_path / "validation/zone_overrides.json"
    overrides.write_text(existing)
    before = mei.read_bytes()
    p1 = entry("one", 1, 98, zone_edits={"one_z1": zone_update()})
    p2 = entry("one", 2, 99, zone_edits={"one_z2": zone_update()})
    if failure == "xml":
        p2[1]["measure_mei_edits"] = {"one_m2": "<measure broken"}
    elif failure == "overlap":
        p2[1]["measure_mei_edits"] = {"one_m2": "<measure/>"}
        p2[1]["system_mei_edits"] = {"1": "<measure/>"}
    elif failure == "replace":
        replace = Path.replace

        def fail_overrides(self, target):
            if target == overrides:
                raise OSError("override replacement failed")
            return replace(self, target)

        monkeypatch.setattr(Path, "replace", fail_overrides)
    monkeypatch.setattr(apply.regenerate_accid_ges, "write_work", lambda _: {})
    monkeypatch.setattr(apply, "run_deterministic_gate", lambda *_, **__: {
        "passed": failure != "gate", "blocking_error_count": int(failure == "gate"),
        "warning_count": 0,
    })
    bundle = write_bundle(tmp_path / "reviews.json", p1, p2)
    result = apply.apply_review_bundle(bundle, root=tmp_path, dry_run=False)["applied_works"][0]
    assert not result["gate_passed"] and not result["committed"]
    assert result["gate_blocking_errors"] == 1
    assert mei.read_bytes() == before and overrides.read_text() == existing
    assert not list(tmp_path.glob(".review-*"))


def test_real_score_bundle_cli_from_review_server(tmp_path):
    import os
    import subprocess

    work_key = "part1_02_io_son_ferito"
    mei_rel = f"01_scheidt_tabulatura_nova_final/{work_key}_corr.mei"
    mei = ROOT / mei_rel
    overrides = ROOT / "validation/zone_overrides.json"
    before = mei.read_bytes(), overrides.read_bytes()
    state = tmp_path / "local_review_state.json"
    score = ET.parse(mei)
    surfaces = score.findall(f".//{apply.MEI}facsimile/{apply.MEI}surface")
    section = score.find(f".//{apply.MEI}section")
    inputs = []
    for index in range(1, 5):
        surface = surfaces[index - 1]
        scan = 30 + index
        sid = surface.get(apply.XML_ID)
        key, payload = entry(work_key, index, scan)
        slices, systems = apply.group_section_measure_slices(section, surface_id=sid)
        payload["meta"].update(
            edited_mei_rel=mei_rel, surface_id=sid, total_systems=len(systems),
            total_bars=sum(map(len, systems)),
        )
        if index == 1:
            payload["system_grades"] = {str(i): {"grade": "pass"} for i in range(1, len(systems) + 1)}
        elif index == 2:
            payload["system_grades"] = {"1": {"note": "Check the source tie"}}
        elif index == 4:
            zone = surface.find(f'{apply.MEI}zone[@type="measure"]')
            payload["zone_edits"] = {
                zone.get(apply.XML_ID): {
                    "action": "update", "ulx": int(zone.get("ulx")) + 1,
                    **{coord: int(zone.get(coord)) for coord in ("uly", "lrx", "lry")},
                },
            }
        else:
            mid = systems[0][0]
            start, end = slices[mid]
            nodes = list(section)[start:end]
            nodes[-1].set("label", "Review sync integration")
            payload["measure_mei_edits"] = {mid: "".join(ET.tostring(node, encoding="unicode") for node in nodes)}
        inputs.append({"storage_key": key, "payload": payload, "saved_utc": NEW})

    with http_requests(ROOT, state) as (request, _):
        assert request()[0] == 200
        assert request("POST", body=inputs[0], headers={"Origin": "https://evil.example"})[0] == 403
        assert not state.exists()
        for item in inputs:
            assert request("POST", body=item)[0] == 200
        assert len(request()[1]["entries"]) == 4
        transient = f"{server.STORAGE_PREFIX}ephemeral:review_test"
        assert request("POST", body={"storage_key": transient, "payload": grade("temporary")})[0] == 200
        query = urlencode({"key": transient})
        assert request("GET", API + "?" + query)[1]["entry"] is not None
        assert request("DELETE", API + "?" + query)[1]["removed"] is True
        assert request("GET", API + "?" + query)[1]["entry"] is None

    command = [
        sys.executable, str(ROOT / "scripts/apply_review_exports.py"),
        "--review-bundle", str(state), "--work", work_key,
    ]
    outputs = {}
    for mode in ("--summary-only", "--dry-run"):
        proc = subprocess.run(
            command + [mode], cwd=ROOT, capture_output=True, text=True,
            env={**os.environ, "LC_NUMERIC": "C", "MPLCONFIGDIR": ".venv/.mplconfig"},
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        outputs[mode] = json.loads(proc.stdout)
        assert [len(outputs[mode][group]) for group in apply.BUNDLE_PAGE_GROUPS] == [2, 1, 1, 0]
    [result] = outputs["--dry-run"]["applied_works"]
    assert result["gate_passed"] and result["gate_blocking_errors"] == 0
    assert (result["pages_applied"], result["measure_mei_edits_applied"], result["zones_updated"]) == (2, 1, 1)
    assert not result["committed"] and (mei.read_bytes(), overrides.read_bytes()) == before
    print(
        "Real score: GET/POST/DELETE 200, cross-origin POST 403, summary-only exit 0, dry-run exit 0; "
        "clean_pass=1, issues_no_edits=1, edited_pages=2, edited_works=1, "
        "gate_passed=true, blocking_errors=0, tracked MEI and overrides unchanged."
    )


def test_server_rejects_invalid_grade_metadata_without_writing(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "index.html").write_text("Workbench")
    state = root / "validation/runs/local_review_state.json"
    key = storage_key("bsb00023110_00031", "test", 1)
    with http_requests(root, state) as (request, port):
        origin = {"Origin": f"http://localhost:{port}"}
        ok = {"storage_key": key, "payload": {"grades": {"m1": {"grade": "pass", "note": "", "seconds": 1.0, "note_resolved": False, "grading_method": "manual"}}}}
        assert request("POST", body=ok, headers=origin)[0] == 200
        before = state.read_bytes()
        bad_seconds = {"storage_key": key, "payload": {"grades": {"m1": {"grade": "pass", "note": "", "seconds": "oops"}}}}
        assert request("POST", body=bad_seconds, headers=origin)[0] == 400
        activity_less = {"storage_key": key, "payload": {"grades": {"m1": {"seconds": "oops"}}}}
        assert request("POST", body=activity_less, headers=origin)[0] == 400
        null_seconds = {"storage_key": key, "payload": {"grades": {"m1": {"grade": "pass", "note": "", "seconds": None}}}}
        assert request("POST", body=null_seconds, headers=origin)[0] == 400
        bad_note = {"storage_key": key, "payload": {"grades": {"m1": {"grade": "pass", "note": "x", "note_resolved": "false"}}}}
        assert request("POST", body=bad_note, headers=origin)[0] == 400
        assert state.read_bytes() == before


def test_calibration_symlink_run_dir_is_rejected(tmp_path):
    root = tmp_path / "repo"
    runs = root / "validation/runs/calibration"
    runs.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (runs / "demo").symlink_to(outside)
    with pytest.raises(ValueError):
        server.CalibrationStateStore(root, "demo")


def test_apply_live_mei_totals_override_bundle_meta(tmp_path):
    write_mei(tmp_path, "one")
    write_manifest(tmp_path, work("one"))
    payload = entry("one", 1, 98, system_grades={"1": {"grade": "pass"}, "2": {"grade": "pass"}})
    payload[1]["meta"]["total_bars"] = 1
    payload[1]["meta"]["total_systems"] = 1
    bundle = write_bundle(tmp_path / "reviews.json", payload)
    summary = apply.inspect_review_bundle(bundle, root=tmp_path)
    page = (summary["pages_clean_pass"] or summary["pages_in_progress"] or summary["pages_with_issues_no_edits"])[0]
    assert page["total_bars"] == 2
    assert page["total_systems"] == 2


def test_ready_works_blocks_stale_tracked_review_hash(tmp_path):
    mei = write_mei(tmp_path, "canon_01")
    from edition_pipeline.review_status import compute_mei_review_targets
    digest = compute_mei_review_targets(mei)["mei_sha256"]
    write_manifest(
        tmp_path,
        work(
            "canon_01",
            review={"input_sha256": "0" * 64, "reviewer": "Ada", "date": "2026-12-12"},
            page_reviews={
                "bsb00023110_00098": {"status": "pass", "issues": 0, "mei_edits": 0},
                "bsb00023110_00099": {"status": "pass", "issues": 0, "mei_edits": 0},
            },
        ),
    )
    bundle = write_bundle(tmp_path / "reviews.json")
    summary = apply.inspect_review_bundle(bundle, root=tmp_path)
    assert "canon_01" not in summary["ready_to_promote_works"]
    write_manifest(
        tmp_path,
        work(
            "canon_01",
            review={"input_sha256": digest, "reviewer": "Ada", "date": "2026-12-12"},
            page_reviews={
                "bsb00023110_00098": {"status": "pass", "issues": 0, "mei_edits": 0},
                "bsb00023110_00099": {"status": "pass", "issues": 0, "mei_edits": 0},
            },
        ),
    )
    summary = apply.inspect_review_bundle(bundle, root=tmp_path)
    assert summary["ready_to_promote_works"] == ["canon_01"]

    write_mei(tmp_path, "canon_01")
    write_manifest(
        tmp_path,
        work(
            "canon_01",
            page_reviews={
                "bsb00023110_00098": {"status": "pass", "issues": 0, "mei_edits": 0},
                "bsb00023110_00099": {"status": "pass", "issues": 0, "mei_edits": 0},
            },
        ),
    )
    unsigned = apply.inspect_review_bundle(write_bundle(tmp_path / "empty.json"), root=tmp_path)
    assert "canon_01" not in unsigned["ready_to_promote_works"]


def test_review3_server_clear_validates_before_delete_and_rejects_bad_types(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "index.html").write_text("Workbench")
    state = root / "validation/runs/local_review_state.json"
    key = storage_key("bsb00023110_00031", "test", 1)
    with http_requests(root, state) as (request, port):
        origin = {"Origin": f"http://localhost:{port}"}
        ok = {"storage_key": key, "payload": {"grades": {"m1": {"grade": "pass", "note": "", "seconds": 1.0}}}}
        assert request("POST", body=ok, headers=origin)[0] == 200
        before = state.read_bytes()
        # clear=True with invalid payload must reject 400 WITHOUT deleting the stored entry.
        bad_clear = {
            "storage_key": key,
            "clear": True,
            "payload": {"grades": {"m1": {"grade": "pass", "seconds": "oops"}}},
        }
        assert request("POST", body=bad_clear, headers=origin)[0] == 400
        assert state.read_bytes() == before
        # Unhashable grading_method list must return 400 (not 500 TypeError).
        bad_method = {"storage_key": key, "payload": {"grades": {"m1": {"grade": "pass", "grading_method": []}}}}
        assert request("POST", body=bad_method, headers=origin)[0] == 400
        # Huge integer seconds overflowing float() must return 400 (not 500 OverflowError).
        huge_seconds = {"storage_key": key, "payload": {"grades": {"m1": {"grade": "pass", "seconds": 10**400}}}}
        assert request("POST", body=huge_seconds, headers=origin)[0] == 400
        assert state.read_bytes() == before


def test_review3_apply_fails_closed_when_live_mei_unreadable(tmp_path):
    mei = write_mei(tmp_path, "broken")
    write_manifest(tmp_path, work("broken"))
    mei.write_text("<mei><broken", encoding="utf-8")
    payload = entry("broken", 1, 98, grades={"m1": {"grade": "pass", "grading_method": "manual"}})
    bundle = write_bundle(tmp_path / "reviews.json", payload)
    with pytest.raises(apply.ReviewApplyError, match="could not compute live MEI review targets"):
        apply.inspect_review_bundle(bundle, root=tmp_path)
