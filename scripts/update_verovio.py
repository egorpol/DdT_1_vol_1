#!/usr/bin/env python3
"""Check, update, and test Verovio across CAMAT corpus edition viewers.

Standard library only. Supports checking a single repository, all sibling
checkouts under a corpora folder (--all-corpora), or the live public CAMAT
corpus repositories on GitHub (--check-github).

Examples:
  python scripts/update_verovio.py --check
  python scripts/update_verovio.py --check --check-github
  python scripts/update_verovio.py --all-corpora --apply --install-venv --test
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CORPORA_DIR = ROOT.parent
NPM_LATEST_URL = "https://registry.npmjs.org/verovio/latest"
PYPI_JSON_URL = "https://pypi.org/pypi/verovio/json"
JSDELIVR_TEMPLATE = "https://cdn.jsdelivr.net/npm/verovio@{version}/dist/verovio-toolkit-wasm.js"
RAW_GITHUB_TEMPLATE = "https://raw.githubusercontent.com/{repo}/main/{path}"

# Public CAMAT corpus repositories with live GitHub Pages Verovio viewers.
CAMAT_CORPORA_REPOS = (
    "egorpol/DdT_1_vol_1",
    "egorpol/DdT_1_vol_29_30",
    "egorpol/DdT_1_vol_11",
    "egorpol/webern_op27",
)

VEROVIO_URL_RE = re.compile(
    r"(const\s+VEROVIO_URL\s*=\s*['\"])https://cdn\.jsdelivr\.net/npm/verovio@([^/'\"]+)/dist/verovio-toolkit-wasm\.js(['\"];)"
)
VEROVIO_SRI_RE = re.compile(
    r"(const\s+VEROVIO_SRI\s*=\s*['\"])(sha384-[A-Za-z0-9+/=]+)(['\"];)"
)
REQ_VEROVIO_RE = re.compile(r"(?m)^(\s*verovio\s*==\s*)([^\s#;]+)(.*)$")
OPTIONS_BLOCK_RE = re.compile(r"const\s+VEROVIO_OPTIONS\s*=\s*\{(.*?)\};", re.S)


@dataclass
class ReleaseInfo:
    version: str
    url: str
    sri: str
    npm_version: str
    pypi_version: str | None
    pypi_has_version: bool


@dataclass
class RepoStatus:
    name: str
    location: str
    viewer_version: str | None
    viewer_sri: str | None
    requirements_version: str | None
    up_to_date: bool
    reasons: list[str]


def fetch_bytes(url: str, *, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "camat-verovio-updater/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_json(url: str, *, timeout: int = 30) -> dict:
    return json.loads(fetch_bytes(url, timeout=timeout).decode("utf-8"))


def compute_sri(data: bytes) -> str:
    digest = hashlib.sha384(data).digest()
    return "sha384-" + base64.b64encode(digest).decode("ascii")


def resolve_release(target_version: str | None = None, *, fetcher=fetch_bytes) -> ReleaseInfo:
    """Resolve the target Verovio version across npm, PyPI, and jsDelivr."""
    npm_meta = json.loads(fetcher(NPM_LATEST_URL).decode("utf-8"))
    npm_version = str(npm_meta["version"])
    version = target_version or npm_version

    pypi_version: str | None = None
    pypi_has_version = False
    try:
        pypi_meta = json.loads(fetcher(PYPI_JSON_URL).decode("utf-8"))
        pypi_version = str(pypi_meta["info"]["version"])
        pypi_has_version = version in pypi_meta.get("releases", {}) or pypi_version == version
    except (urllib.error.URLError, KeyError, json.JSONDecodeError):
        pypi_version = None
        pypi_has_version = False

    url = JSDELIVR_TEMPLATE.format(version=version)
    bundle = fetcher(url)
    if len(bundle) < 1024:
        raise ValueError(f"Unexpectedly small Verovio bundle ({len(bundle)} bytes) from {url}")
    sri = compute_sri(bundle)
    return ReleaseInfo(
        version=version,
        url=url,
        sri=sri,
        npm_version=npm_version,
        pypi_version=pypi_version,
        pypi_has_version=pypi_has_version,
    )


def parse_viewer_pin(text: str) -> tuple[str | None, str | None]:
    url_m = VEROVIO_URL_RE.search(text)
    sri_m = VEROVIO_SRI_RE.search(text)
    return (url_m.group(2) if url_m else None, sri_m.group(2) if sri_m else None)


def parse_requirements_pin(text: str) -> str | None:
    m = REQ_VEROVIO_RE.search(text)
    return m.group(2) if m else None


def parse_verovio_options(viewer_js: str) -> dict:
    """Parse the JS object literal assigned to VEROVIO_OPTIONS in viewer.js."""
    m = OPTIONS_BLOCK_RE.search(viewer_js)
    if not m:
        return {}
    body = re.sub(r"//[^\n]*", "", m.group(1))
    # Quote unquoted keys, convert single-quoted strings, strip trailing commas.
    body = re.sub(r"([{\[,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:", r'\1"\2":', "{" + body + "}")
    body = re.sub(r"'([^'\\]*)'", r'"\1"', body)
    body = re.sub(r",\s*([}\]])", r"\1", body)
    return json.loads(body)


def evaluate_status(
    name: str,
    location: str,
    viewer_text: str,
    req_text: str | None,
    release: ReleaseInfo,
) -> RepoStatus:
    viewer_ver, viewer_sri = parse_viewer_pin(viewer_text)
    req_ver = parse_requirements_pin(req_text) if req_text is not None else None
    reasons: list[str] = []
    if viewer_ver != release.version:
        reasons.append(f"viewer.js={viewer_ver or 'missing'} (want {release.version})")
    if viewer_sri != release.sri:
        reasons.append("viewer.js SRI mismatch")
    if req_ver is not None and req_ver != release.version:
        reasons.append(f"requirements.txt={req_ver} (want {release.version})")
    return RepoStatus(
        name=name,
        location=location,
        viewer_version=viewer_ver,
        viewer_sri=viewer_sri,
        requirements_version=req_ver,
        up_to_date=not reasons,
        reasons=reasons,
    )


def discover_local_corpora(corpora_dir: Path) -> list[Path]:
    found: list[Path] = []
    if not corpora_dir.is_dir():
        return found
    for child in sorted(corpora_dir.iterdir()):
        viewer = child / "site" / "viewer.js"
        if child.is_dir() and viewer.is_file():
            if VEROVIO_URL_RE.search(viewer.read_text(encoding="utf-8")):
                found.append(child.resolve())
    return found


def inspect_local_repo(repo_dir: Path, release: ReleaseInfo) -> RepoStatus:
    viewer_path = repo_dir / "site" / "viewer.js"
    if not viewer_path.is_file():
        raise FileNotFoundError(f"Missing {viewer_path}")
    viewer_text = viewer_path.read_text(encoding="utf-8")
    req_path = repo_dir / "requirements.txt"
    req_text = req_path.read_text(encoding="utf-8") if req_path.is_file() else None
    return evaluate_status(repo_dir.name, str(repo_dir), viewer_text, req_text, release)


def inspect_github_repo(slug: str, release: ReleaseInfo, *, fetcher=fetch_bytes) -> RepoStatus:
    viewer_url = RAW_GITHUB_TEMPLATE.format(repo=slug, path="site/viewer.js")
    viewer_text = fetcher(viewer_url).decode("utf-8")
    req_text: str | None = None
    req_url = RAW_GITHUB_TEMPLATE.format(repo=slug, path="requirements.txt")
    try:
        req_text = fetcher(req_url).decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    return evaluate_status(slug, f"https://github.com/{slug}", viewer_text, req_text, release)


def patch_viewer_text(text: str, release: ReleaseInfo) -> str:
    new_text, n_url = VEROVIO_URL_RE.subn(
        rf"\g<1>{release.url}\g<3>",
        text,
        count=1,
    )
    if n_url != 1:
        raise ValueError("Could not find VEROVIO_URL constant in site/viewer.js")
    new_text, n_sri = VEROVIO_SRI_RE.subn(
        rf"\g<1>{release.sri}\g<3>",
        new_text,
        count=1,
    )
    if n_sri != 1:
        raise ValueError("Could not find VEROVIO_SRI constant in site/viewer.js")
    return new_text


def patch_requirements_text(text: str, version: str) -> str:
    new_text, n = REQ_VEROVIO_RE.subn(rf"\g<1>{version}\g<3>", text, count=1)
    return new_text if n == 1 else text


def apply_to_repo(
    repo_dir: Path,
    release: ReleaseInfo,
    *,
    dry_run: bool = False,
    viewer_only: bool = False,
) -> list[str]:
    changed: list[str] = []
    viewer_path = repo_dir / "site" / "viewer.js"
    old_viewer = viewer_path.read_text(encoding="utf-8")
    new_viewer = patch_viewer_text(old_viewer, release)
    if new_viewer != old_viewer:
        changed.append(str(viewer_path))
        if not dry_run:
            viewer_path.write_text(new_viewer, encoding="utf-8")

    req_path = repo_dir / "requirements.txt"
    if not viewer_only and req_path.is_file():
        old_req = req_path.read_text(encoding="utf-8")
        if parse_requirements_pin(old_req) is not None:
            if not release.pypi_has_version:
                print(
                    f"  [warn] PyPI does not list verovio=={release.version} yet; leaving {req_path} unchanged",
                    file=sys.stderr,
                )
            else:
                new_req = patch_requirements_text(old_req, release.version)
                if new_req != old_req:
                    changed.append(str(req_path))
                    if not dry_run:
                        req_path.write_text(new_req, encoding="utf-8")
    return changed


def repo_python(repo_dir: Path) -> str:
    venv_py = repo_dir / ".venv" / "bin" / "python"
    return str(venv_py) if venv_py.is_file() else sys.executable


def install_venv_verovio(repo_dir: Path, version: str, *, dry_run: bool = False) -> None:
    py = repo_python(repo_dir)
    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "-p", py, f"verovio=={version}"]
    else:
        cmd = [py, "-m", "pip", "install", f"verovio=={version}"]
    print(f"  [venv] {' '.join(cmd)}")
    if not dry_run:
        subprocess.run(cmd, cwd=repo_dir, check=True)


def run_repo_tests(
    repo_dir: Path,
    release: ReleaseInfo,
    *,
    run_browser: bool = False,
) -> tuple[bool, list[str]]:
    """Build site, smoke-test MEI rendering with viewer options, and run pytest."""
    py = repo_python(repo_dir)
    notes: list[str] = []
    ok = True

    with tempfile.TemporaryDirectory(prefix=f"verovio-test-{repo_dir.name}-") as tmp:
        site_dir = Path(tmp) / "_site"
        build_script = repo_dir / "scripts" / "build_site.py"
        if build_script.is_file():
            res = subprocess.run(
                [py, str(build_script), str(site_dir)],
                cwd=repo_dir,
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                ok = False
                notes.append(f"build_site.py failed: {res.stderr.strip() or res.stdout.strip()}")
                return ok, notes
            built_viewer = (site_dir / "viewer.js").read_text(encoding="utf-8")
            ver, sri = parse_viewer_pin(built_viewer)
            if ver != release.version or sri != release.sri:
                ok = False
                notes.append(f"built viewer.js pin mismatch ({ver}, {sri})")
            else:
                notes.append(f"build_site.py ok (verovio@{ver})")

            # Verovio Python smoke test against built works.json + VEROVIO_OPTIONS
            works_json = site_dir / "works.json"
            if works_json.is_file():
                opts = parse_verovio_options(built_viewer)
                probe = (
                    "import json, locale, os, sys, xml.etree.ElementTree as ET, verovio\n"
                    "if os.environ.get('LC_ALL') not in (None, '', 'C', 'POSIX'): os.environ.setdefault('LANG', os.environ.pop('LC_ALL'))\n"
                    "os.environ['LC_NUMERIC'] = 'C'\n"
                    "locale.setlocale(locale.LC_NUMERIC, 'C')\n"
                    "verovio.enableLog(verovio.LOG_WARNING)\n"
                    "opts = json.loads(sys.argv[1])\n"
                    "site_dir = sys.argv[2]\n"
                    "works = json.loads(open(site_dir + '/works.json', encoding='utf-8').read())['works']\n"
                    "tk = verovio.toolkit()\n"
                    "tk.setOptions(opts)\n"
                    "print('VEROVIO_PY=' + tk.getVersion())\n"
                    "ns = {'m': 'http://www.music-encoding.org/ns/mei'}\n"
                    "for w in works:\n"
                    "    if not w.get('mei'): continue\n"
                    "    path = site_dir + '/' + w['mei']\n"
                    "    pb_count = len(ET.parse(path).findall('.//m:music//m:pb', ns))\n"
                    "    assert tk.loadFile(path), f'loadFile failed: {path}'\n"
                    "    pages = tk.getPageCount()\n"
                    "    assert pb_count == 0 or pages == pb_count, f'{w[\"id\"]}: pages={pages} != pb={pb_count}'\n"
                    "    for p in range(1, pages + 1): tk.renderToSVG(p)\n"
                    "    print(f'WORK_OK={w[\"id\"]}:{pages}')\n"
                )
                vres = subprocess.run(
                    [py, "-c", probe, json.dumps(opts), str(site_dir)],
                    cwd=repo_dir,
                    capture_output=True,
                    text=True,
                )
                combined = vres.stdout + "\n" + vres.stderr
                if vres.returncode != 0:
                    ok = False
                    notes.append(f"verovio render smoke test failed: {combined.strip()[:400]}")
                else:
                    compressed = [l for l in combined.splitlines() if "highly compressed" in l]
                    py_ver = next(
                        (l.split("=", 1)[1] for l in vres.stdout.splitlines() if l.startswith("VEROVIO_PY=")),
                        "unknown",
                    )
                    rendered = [l.split("=", 1)[1] for l in vres.stdout.splitlines() if l.startswith("WORK_OK=")]
                    notes.append(
                        f"verovio {py_ver} rendered {', '.join(rendered) or '0 works'} "
                        f"({len(compressed)} compressed systems)"
                    )

            if run_browser:
                check_site = repo_dir / "scripts" / "check_site.py"
                if check_site.is_file():
                    shots = Path(tmp) / "shots"
                    bres = subprocess.run(
                        [py, str(check_site), str(site_dir), str(shots)],
                        cwd=repo_dir,
                        capture_output=True,
                        text=True,
                    )
                    if bres.returncode != 0:
                        ok = False
                        notes.append(f"check_site.py failed: {(bres.stderr or bres.stdout).strip()[:400]}")
                    else:
                        notes.append("check_site.py ok")

    tests_dir = repo_dir / "tests"
    if tests_dir.is_dir():
        tres = subprocess.run(
            [py, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        summary = (tres.stdout.strip().splitlines() or [""])[-1]
        if tres.returncode != 0:
            ok = False
            notes.append(f"pytest failed: {summary or tres.stderr.strip()[:300]}")
        else:
            notes.append(f"pytest ok ({summary})")

    return ok, notes


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Pin a specific Verovio version instead of querying npm latest.")
    parser.add_argument("--repo", type=Path, action="append", default=[], help="Local corpus repository path (repeatable).")
    parser.add_argument(
        "--all-corpora",
        action="store_true",
        help=f"Discover all sibling repos with site/viewer.js under --corpora-dir (default: {DEFAULT_CORPORA_DIR}).",
    )
    parser.add_argument("--corpora-dir", type=Path, default=DEFAULT_CORPORA_DIR)
    parser.add_argument(
        "--check-github",
        action="store_true",
        help="Also inspect live public CAMAT corpus repos on GitHub (read-only).",
    )
    parser.add_argument(
        "--github-repo",
        action="append",
        default=[],
        help="Specific GitHub owner/repo slug(s) for --check-github (defaults to CAMAT_CORPORA_REPOS).",
    )
    parser.add_argument("--check", action="store_true", help="Exit 2 if any checked repository is outdated.")
    parser.add_argument("--apply", action="store_true", help="Update site/viewer.js and requirements.txt in local repos.")
    parser.add_argument("--viewer-only", action="store_true", help="With --apply, update site/viewer.js only.")
    parser.add_argument("--install-venv", action="store_true", help="With --apply, also install verovio==<ver> into each repo's venv.")
    parser.add_argument("--test", action="store_true", help="Run site build, Verovio render check, and pytest in each local repo.")
    parser.add_argument("--browser", action="store_true", help="With --test, also run scripts/check_site.py.")
    parser.add_argument("--dry-run", action="store_true", help="Report planned edits without writing files.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit machine-readable JSON output.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        release = resolve_release(args.version)
    except Exception as exc:
        print(f"Failed to resolve Verovio release: {exc}", file=sys.stderr)
        return 1

    local_repos: list[Path] = []
    if args.all_corpora:
        local_repos.extend(discover_local_corpora(args.corpora_dir.expanduser().resolve()))
    for r in args.repo:
        p = r.expanduser().resolve()
        if p not in local_repos:
            local_repos.append(p)
    if not local_repos and not args.check_github:
        local_repos.append(ROOT)

    statuses: list[RepoStatus] = []
    changes: dict[str, list[str]] = {}
    test_results: dict[str, dict] = {}
    all_tests_ok = True

    for repo_dir in local_repos:
        if args.apply:
            changed = apply_to_repo(repo_dir, release, dry_run=args.dry_run, viewer_only=args.viewer_only)
            changes[str(repo_dir)] = changed
            if args.install_venv and release.pypi_has_version:
                install_venv_verovio(repo_dir, release.version, dry_run=args.dry_run)
        statuses.append(inspect_local_repo(repo_dir, release))
        if args.test:
            ok, notes = run_repo_tests(repo_dir, release, run_browser=args.browser)
            test_results[repo_dir.name] = {"ok": ok, "notes": notes}
            all_tests_ok = all_tests_ok and ok

    if args.check_github:
        slugs = args.github_repo or list(CAMAT_CORPORA_REPOS)
        for slug in slugs:
            statuses.append(inspect_github_repo(slug, release))

    outdated = [s for s in statuses if not s.up_to_date]

    if args.as_json:
        payload = {
            "release": asdict(release),
            "repos": [asdict(s) for s in statuses],
            "changes": changes,
            "tests": test_results,
            "all_up_to_date": not outdated,
            "all_tests_ok": all_tests_ok,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"Latest Verovio: {release.version} "
            f"(npm={release.npm_version}, pypi={release.pypi_version or 'unavailable'})"
        )
        print(f"jsDelivr URL:   {release.url}")
        print(f"jsDelivr SRI:   {release.sri}")
        for s in statuses:
            state = "OK" if s.up_to_date else "OUTDATED"
            detail = "; ".join(s.reasons) if s.reasons else f"viewer={s.viewer_version}" + (
                f", req={s.requirements_version}" if s.requirements_version else ""
            )
            print(f"  [{state:8s}] {s.name}: {detail}")
        for repo_str, files in changes.items():
            if files:
                verb = "would update" if args.dry_run else "updated"
                print(f"  [{verb}] {repo_str}: {', '.join(files)}")
        for name, tr in test_results.items():
            tag = "PASS" if tr["ok"] else "FAIL"
            print(f"  [test:{tag}] {name}: " + " | ".join(tr["notes"]))

    if not all_tests_ok:
        return 1
    if args.check and outdated:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
