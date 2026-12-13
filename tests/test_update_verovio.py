from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module():
    spec = importlib.util.spec_from_file_location("ddt_update_verovio", ROOT / "scripts/update_verovio.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_resolve_release_computes_exact_sri():
    mod = load_module()
    bundle = b"/* verovio wasm loader */" * 100
    expected_sri = "sha384-" + base64.b64encode(hashlib.sha384(bundle).digest()).decode("ascii")

    def fake_fetch(url: str) -> bytes:
        if url == mod.NPM_LATEST_URL:
            return json.dumps({"version": "6.5.0"}).encode()
        if url == mod.PYPI_JSON_URL:
            return json.dumps({"info": {"version": "6.5.0"}, "releases": {"6.5.0": []}}).encode()
        if url == mod.JSDELIVR_TEMPLATE.format(version="6.5.0"):
            return bundle
        raise AssertionError(f"unexpected URL {url}")

    rel = mod.resolve_release(fetcher=fake_fetch)
    assert rel.version == "6.5.0"
    assert rel.sri == expected_sri
    assert rel.pypi_has_version is True


def test_parse_verovio_options_from_repo_viewer():
    mod = load_module()
    viewer_js = (ROOT / "site/viewer.js").read_text(encoding="utf-8")
    opts = mod.parse_verovio_options(viewer_js)
    assert opts["breaks"] == "encoded"
    assert opts["condense"] == "none"
    assert opts["pageWidth"] >= 2600
    assert opts["adjustPageHeight"] is True


def test_viewer_and_requirements_stay_in_sync_in_this_repo():
    mod = load_module()
    viewer_ver, viewer_sri = mod.parse_viewer_pin((ROOT / "site/viewer.js").read_text(encoding="utf-8"))
    req_ver = mod.parse_requirements_pin((ROOT / "requirements.txt").read_text(encoding="utf-8"))
    assert viewer_ver == "6.4.1"
    assert viewer_sri is not None and viewer_sri.startswith("sha384-")
    assert viewer_ver == req_ver
