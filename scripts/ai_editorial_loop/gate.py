"""Deterministic multi-stage validation gate for closed-loop AI MEI editing.

Runs:
  1. XML well-formedness, attribute edge-whitespace, and unresolved placeholder checks
  2. Official MEI 5.1 CMN RELAX NG check (xmllint --noout --relaxng)
  3. Official MEI 5.1 CMN Schematron (244 rules via saxonche) + immediate LC_NUMERIC=C reset
  4. CAMAT consistency checks (check_mei_files: written durations, meter, IDs, pointers)
  5. @accid.ges conformance check (regenerate_accid_ges; optional --fix-accid-ges)
  6. Scheidt-adapted musical_lint (keyboard/organ ranges, clashes, ties, octave leaps)
  7. Verovio 6.4.1 render verification under LC_NUMERIC=C (+ optional PNG crops)
"""
from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any

from lxml import etree

from .locale_guard import c_locale_guard, ensure_c_locale
from .render import render_mei_page_and_crops, render_mei_to_svg_pages

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCHEMA = ROOT / "schemas" / "mei-CMN-5.1.rng"
DEFAULT_SCHEMATRON_CACHE = ROOT / "validation" / "runs" / ".schematron_cache"
DEFAULT_STAFF_ROLES = {"1": "organ_upper", "2": "organ_lower"}


def _infer_staff_roles_from_mei(mei_path: Path) -> dict[str, str]:
    """Infer sensible default staff roles from opening <staffDef> clefs for N-staff MEIs."""
    try:
        root = etree.parse(str(mei_path)).getroot()
    except Exception:
        return dict(DEFAULT_STAFF_ROLES)
    sdefs = root.findall(f".//{{{MEI_NS}}}score/{{{MEI_NS}}}scoreDef//{{{MEI_NS}}}staffDef")
    if not sdefs or len(sdefs) == 2:
        return dict(DEFAULT_STAFF_ROLES)
    clef_to_role = {
        ("G", "2"): "cantus",
        ("C", "1"): "cantus",
        ("C", "2"): "altus",
        ("C", "3"): "altus",
        ("C", "4"): "tenor",
        ("F", "4"): "bassus",
    }
    raw_roles: list[tuple[str, str]] = []
    for sd in sdefs:
        sn = sd.get("n")
        if not sn:
            continue
        sh = sd.get("clef.shape")
        ln = sd.get("clef.line")
        if not sh:
            cl = sd.find(f"{{{MEI_NS}}}clef")
            if cl is not None:
                sh, ln = cl.get("shape"), cl.get("line")
        raw_roles.append((sn, clef_to_role.get((sh or "", ln or ""), "organ_upper")))
    counts: dict[str, int] = defaultdict(int)
    for _, base in raw_roles:
        counts[base] += 1
    seen: dict[str, int] = defaultdict(int)
    roles: dict[str, str] = {}
    for sn, base in raw_roles:
        if counts[base] > 1:
            seen[base] += 1
            roles[sn] = f"{base}_{seen[base]}"
        else:
            roles[sn] = base
    return roles or dict(DEFAULT_STAFF_ROLES)

MEI_NS = "http://www.music-encoding.org/ns/mei"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"


def _ensure_scripts_on_path() -> None:
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)


def _check_xml_and_whitespace(mei_path: Path) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    """Parse XML strictly, check attribute edge whitespace, and build xml:id -> measure maps."""
    findings: list[dict[str, Any]] = []
    id_to_measure_id: dict[str, str] = {}
    id_to_measure_n: dict[str, str] = {}
    try:
        tree = etree.parse(str(mei_path))
    except etree.XMLSyntaxError as exc:
        findings.append({
            "stage": "xml",
            "severity": "error",
            "check": "xml_well_formed",
            "message": str(exc),
        })
        return findings, id_to_measure_id, id_to_measure_n

    root = tree.getroot()
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        xid = el.get(XML_ID)
        for attr, val in el.attrib.items():
            if val != val.strip():
                findings.append({
                    "stage": "xml",
                    "severity": "error",
                    "check": "attribute_edge_whitespace",
                    "line": el.sourceline,
                    "xml_id": xid or "",
                    "message": f"{etree.QName(el).localname}/@{etree.QName(attr).localname}={val!r} has edge whitespace",
                })
        if xid:
            for anc in (el, *el.iterancestors()):
                if isinstance(anc.tag, str) and etree.QName(anc).localname == "measure":
                    id_to_measure_id[xid] = anc.get(XML_ID, "")
                    id_to_measure_n[xid] = anc.get("n", "")
                    break
    return findings, id_to_measure_id, id_to_measure_n


def _run_relaxng(mei_path: Path, schema_path: Path) -> dict[str, Any]:
    xmllint = shutil.which("xmllint")
    if not xmllint:
        return {
            "status": "error",
            "errors": [{"stage": "relaxng", "severity": "error", "check": "xmllint_missing", "message": "xmllint not found on PATH"}],
        }
    proc = subprocess.run(
        [xmllint, "--noout", "--relaxng", str(schema_path), str(mei_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return {"status": "passed", "errors": []}
    lines = [l.strip() for l in (proc.stderr or proc.stdout).splitlines() if l.strip()]
    errors = [
        {"stage": "relaxng", "severity": "error", "check": "relaxng", "message": line}
        for line in lines
        if not line.endswith("fails to validate")
    ] or [{"stage": "relaxng", "severity": "error", "check": "relaxng", "message": "RELAX NG validation failed"}]
    return {"status": "failed", "errors": errors}


def _run_schematron_concurrency_safe(
    mei_path: Path,
    *,
    schema_path: Path,
    cache_dir: Path | None,
) -> dict[str, Any]:
    """Run CAMAT Schematron safely under parallel workers without sharing SVRL/rules.sch outputs."""
    from camat.mei_validation import run_schematron_validation

    with tempfile.TemporaryDirectory(prefix="sch-run-") as run_tmp:
        run_out = Path(run_tmp)
        if cache_dir is not None:
            cache_root = Path(cache_dir).resolve()
            cache_root.mkdir(parents=True, exist_ok=True)
            lock_path = cache_root / ".schematron_compile.lock"
            shared_cache = cache_root / "cache"

            # Seed per-call temp dir with read-only symlinks to any pre-compiled validator.xsl.
            # If none exist yet, compile once under an exclusive file lock.
            existing_xsls = list(shared_cache.glob("*/validator.xsl")) if shared_cache.is_dir() else []
            if not existing_xsls:
                with lock_path.open("w", encoding="utf-8") as lf:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                    try:
                        existing_xsls = list(shared_cache.glob("*/validator.xsl")) if shared_cache.is_dir() else []
                        if not existing_xsls:
                            with c_locale_guard():
                                res = run_schematron_validation([mei_path], schema=schema_path, output_dir=run_out)
                            ensure_c_locale()
                            for compiled in (run_out / "cache").glob("*/validator.xsl"):
                                dest_dir = shared_cache / compiled.parent.name
                                dest_dir.mkdir(parents=True, exist_ok=True)
                                tmp_dest = dest_dir / f".validator.{os.getpid()}.xsl"
                                shutil.copyfile(compiled, tmp_dest)
                                os.replace(tmp_dest, dest_dir / "validator.xsl")
                            return res
                    finally:
                        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

            for xsl in existing_xsls:
                dest_dir = run_out / "cache" / xsl.parent.name
                dest_dir.mkdir(parents=True, exist_ok=True)
                os.symlink(xsl.resolve(), dest_dir / "validator.xsl")

        with c_locale_guard():
            res = run_schematron_validation([mei_path], schema=schema_path, output_dir=run_out)
        ensure_c_locale()

        # If schema/processor hash changed, persist the newly compiled validator.xsl safely.
        if cache_dir is not None and (run_out / "cache").is_dir():
            cache_root = Path(cache_dir).resolve()
            shared_cache = cache_root / "cache"
            for compiled in (run_out / "cache").glob("*/validator.xsl"):
                if not compiled.is_symlink():
                    dest_dir = shared_cache / compiled.parent.name
                    if not (dest_dir / "validator.xsl").is_file():
                        with (cache_root / ".schematron_compile.lock").open("w", encoding="utf-8") as lf:
                            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                            try:
                                if not (dest_dir / "validator.xsl").is_file():
                                    dest_dir.mkdir(parents=True, exist_ok=True)
                                    tmp_dest = dest_dir / f".validator.{os.getpid()}.xsl"
                                    shutil.copyfile(compiled, tmp_dest)
                                    os.replace(tmp_dest, dest_dir / "validator.xsl")
                            finally:
                                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return res


def run_deterministic_gate(
    mei_path: Path,
    *,
    schema_path: Path = DEFAULT_SCHEMA,
    schematron_cache_dir: Path | None = DEFAULT_SCHEMATRON_CACHE,
    staff_roles: dict[str, str] | None = None,
    page_mode: bool = True,
    fix_accid_ges: bool = False,
    measure_ids: list[str] | None = None,
    expected_pages: int | None = None,
    expected_systems: int | None = None,
    render_dir: Path | None = None,
    render_prefix: str = "edited",
    render_measures: bool = True,
    allow_placeholders: bool = False,
) -> dict[str, Any]:
    """Run all deterministic editorial checks on an MEI file and return a structured JSON report."""
    ensure_c_locale()
    _ensure_scripts_on_path()
    mei_path = Path(mei_path).resolve()
    schema_path = Path(schema_path).resolve()
    roles = staff_roles if staff_roles is not None else _infer_staff_roles_from_mei(mei_path)

    if not mei_path.is_file():
        return {
            "file": str(mei_path),
            "passed": False,
            "blocking_errors": [{"stage": "io", "severity": "error", "check": "missing_file", "message": f"File not found: {mei_path}"}],
            "warnings": [],
            "stages": {},
        }

    # Optional in-place @accid.ges regeneration before checking.
    accid_fix_report = None
    if fix_accid_ges:
        import regenerate_accid_ges
        accid_fix_report = regenerate_accid_ges.write_work({"key": mei_path.stem, "file": str(mei_path)})

    blocking_errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    stages: dict[str, Any] = {}

    # 1. XML + attribute edge whitespace
    xml_findings, id_to_mid, id_to_mn = _check_xml_and_whitespace(mei_path)
    stages["xml"] = {"status": "passed" if not xml_findings else "failed", "count": len(xml_findings)}
    blocking_errors.extend(xml_findings)
    if any(f["check"] == "xml_well_formed" for f in xml_findings):
        return {
            "file": str(mei_path),
            "passed": False,
            "blocking_errors": blocking_errors,
            "warnings": warnings,
            "stages": stages,
        }

    placeholder_findings = [
        {
            "stage": "placeholders",
            "severity": "warning" if allow_placeholders else "error",
            "check": "omr_placeholder_pending_stage2" if allow_placeholders else "unresolved_omr_placeholder",
            "measure_id": m.get(XML_ID, ""),
            "measure_n": m.get("n", ""),
            "message": f"Measure {m.get('n', '')} needs transcription from the printed bar.",
        }
        for m in etree.parse(str(mei_path)).iter(f"{{{MEI_NS}}}measure")
        if m.get("type") == "omr-placeholder"
    ]
    stages["omr_placeholders"] = {
        "status": ("warnings" if allow_placeholders else "failed") if placeholder_findings else "passed",
        "count": len(placeholder_findings),
    }
    (warnings if allow_placeholders else blocking_errors).extend(placeholder_findings)

    # 2. RELAX NG via xmllint
    rng_res = _run_relaxng(mei_path, schema_path)
    stages["relaxng"] = {"status": rng_res["status"], "count": len(rng_res["errors"])}
    blocking_errors.extend(rng_res["errors"])

    # 3. Official MEI Schematron via saxonche, strictly guarded by LC_NUMERIC=C reset
    #    and isolated per-call temp dir so parallel workers never collide on SVRL/rules.sch.
    sch_res = _run_schematron_concurrency_safe(
        mei_path,
        schema_path=schema_path,
        cache_dir=schematron_cache_dir,
    )
    ensure_c_locale()

    sch_errors = [r for r in sch_res["rows"] if r.get("severity") == "error"]
    sch_warnings = [r for r in sch_res["rows"] if r.get("severity") != "error"]
    stages["schematron"] = {
        "status": "passed" if not sch_errors else "failed",
        "rule_count": sch_res.get("rule_count"),
        "error_count": len(sch_errors),
        "warning_count": len(sch_warnings),
    }
    for r in sch_errors:
        blocking_errors.append({**r, "stage": "schematron"})
    for r in sch_warnings:
        warnings.append({**r, "stage": "schematron"})

    # 4. CAMAT consistency check (written durations, meter fill, references, IDs)
    from camat.check_mei_consistency import check_mei_files

    camat_findings = [
        asdict(f)
        for f in check_mei_files(
            [mei_path],
            root_dir=mei_path.parent,
            check_ppq=True,
            editorial_diagnostics=True,
            group_diagnostics=False,
        )
    ]
    camat_errors = [f for f in camat_findings if f.get("severity") == "error"]
    camat_warns = [f for f in camat_findings if f.get("severity") != "error"]
    stages["camat_consistency"] = {
        "status": "passed" if not camat_errors else "failed",
        "error_count": len(camat_errors),
        "warning_count": len(camat_warns),
    }
    for f in camat_errors:
        blocking_errors.append({**f, "stage": "camat_consistency"})
    for f in camat_warns:
        warnings.append({**f, "stage": "camat_consistency"})

    # 5. @accid.ges conformance check
    import regenerate_accid_ges

    accid_diffs, accid_unresolved = regenerate_accid_ges.check_work({"key": mei_path.stem, "file": str(mei_path)})
    stages["accid_ges"] = {
        "status": "passed" if not accid_diffs else "failed",
        "diff_count": len(accid_diffs),
        "unresolved_count": len(accid_unresolved),
        "auto_fixed": {
            "kept": accid_fix_report["kept"],
            "added": accid_fix_report["added"],
            "removed": accid_fix_report["removed"],
        } if accid_fix_report else None,
    }
    for d in accid_diffs:
        warnings.append({
            "stage": "accid_ges",
            "severity": "warning",
            "check": "accid_ges_mismatch",
            "xml_id": d["id"],
            "measure_n": d["measure"],
            "staff_n": d["staff"],
            "message": f"note {d['id']}: target={regenerate_accid_ges.format_expected(d['keep'], d['add'])}",
        })
    for u in accid_unresolved:
        warnings.append({
            "stage": "accid_ges",
            "severity": "warning",
            "check": "accid_ges_unresolved",
            "xml_id": u["id"],
            "measure_n": u["measure"],
            "staff_n": u["staff"],
            "message": f"note {u['id']}: pitch/accidental could not be resolved by CAMAT",
        })

    # 6. Scheidt-adapted musical_lint
    import musical_lint

    lint_rows = musical_lint.lint_mei_path(
        mei_path,
        key=mei_path.stem,
        staff_roles=roles,
        page_mode=page_mode,
    )
    stages["musical_lint"] = {
        "status": "passed" if not lint_rows else "warnings",
        "suspect_count": len(lint_rows),
    }
    for row in lint_rows:
        warnings.append({
            "stage": "musical_lint",
            "severity": "warning",
            "check": row["check"],
            "measure_n": row.get("measure", ""),
            "staff_n": row.get("staff", ""),
            "xml_id": (row.get("xml_ids", "").split() or [""])[0],
            "xml_ids": row.get("xml_ids", ""),
            "message": row.get("detail", ""),
        })

    # 7. Verovio 6.4.1 render check under LC_NUMERIC=C (+ optional PNG crops)
    verovio_info: dict[str, Any] = {}
    try:
        if render_dir is not None:
            v_res = render_mei_page_and_crops(
                mei_path,
                Path(render_dir),
                prefix=render_prefix,
                render_measures=render_measures,
            )
            page_count = v_res["page_count"]
            sys_count = v_res["system_count"]
            v_warnings = v_res["warnings"]
            verovio_info = v_res
        else:
            svgs, v_warnings, v_version = render_mei_to_svg_pages(mei_path)
            page_count = len(svgs)
            sys_count = sum(s.count('class="system"') for s in svgs)
            verovio_info = {
                "verovio_version": v_version,
                "page_count": page_count,
                "system_count": sys_count,
                "warnings": v_warnings,
            }

        v_ok = True
        if expected_pages is not None and page_count != expected_pages:
            v_ok = False
            blocking_errors.append({
                "stage": "verovio",
                "severity": "error",
                "check": "verovio_page_count",
                "message": f"Expected {expected_pages} Verovio page(s), rendered {page_count}",
            })
        if expected_systems is not None and sys_count != expected_systems:
            v_ok = False
            blocking_errors.append({
                "stage": "verovio",
                "severity": "error",
                "check": "verovio_system_count",
                "message": f"Expected {expected_systems} Verovio system(s), rendered {sys_count}",
            })
        for w in v_warnings:
            warnings.append({"stage": "verovio", "severity": "warning", "check": "verovio_warning", "message": w})
        stages["verovio"] = {
            "status": "passed" if v_ok else "failed",
            "version": verovio_info.get("verovio_version"),
            "page_count": page_count,
            "system_count": sys_count,
            "warning_count": len(v_warnings),
            "locale_clean": True,
        }
    except Exception as exc:
        blocking_errors.append({
            "stage": "verovio",
            "severity": "error",
            "check": "verovio_render",
            "message": f"{type(exc).__name__}: {exc}",
        })
        stages["verovio"] = {"status": "failed", "error": str(exc)}

    # Index findings per measure_id and measure_n for per-system / per-bar inspection.
    per_measure: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in (*blocking_errors, *warnings):
        xid = item.get("xml_id", "")
        mid = item.get("measure_id") or id_to_mid.get(xid, "")
        mn = item.get("measure_n") or id_to_mn.get(xid, "")
        key = mid or (f"n:{mn}" if mn else "_global")
        per_measure[key].append(item)

    result: dict[str, Any] = {
        "file": str(mei_path),
        "passed": len(blocking_errors) == 0,
        "blocking_error_count": len(blocking_errors),
        "warning_count": len(warnings),
        "blocking_errors": blocking_errors,
        "warnings": warnings,
        "stages": stages,
        "verovio": verovio_info,
        "per_measure_findings": dict(per_measure),
    }

    if measure_ids is not None:
        wanted = set(measure_ids)
        wanted_ns = {id_to_mn[m] for m in wanted if m in id_to_mn}
        sys_errors = [
            f for f in blocking_errors
            if (f.get("measure_id") or id_to_mid.get(f.get("xml_id", ""))) in wanted
            or f.get("measure_n") in wanted_ns
        ]
        sys_warns = [
            f for f in warnings
            if (f.get("measure_id") or id_to_mid.get(f.get("xml_id", ""))) in wanted
            or f.get("measure_n") in wanted_ns
        ]
        result["system_filter"] = {
            "measure_ids": list(measure_ids),
            "blocking_errors": sys_errors,
            "warnings": sys_warns,
            "system_clean": len(sys_errors) == 0 and len(sys_warns) == 0,
        }

    return result
