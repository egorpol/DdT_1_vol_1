#!/usr/bin/env python3
"""Build an interactive MEI Review Workbench (v3) HTML page (Facsimile | AI-Edited MEI [| Raw OMR])."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config
from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.dsl import MEI, XML_ID, mei_measure_to_dsl
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.render import (
    VEROVIO_PAGE_OPTIONS,
    crop_facsimile_systems_and_measures,
    render_mei_page_and_crops,
)
from ai_editorial_loop.review_3pane import (
    VALID_CODE_MODES,
    VALID_LAYOUTS,
    VALID_RAW_MODES,
    VALID_SCOPES,
    VALID_ZONE_MODES,
    VALID_ZOOMS,
    build_3pane_review_html,
    extract_edited_mei_details,
    group_section_measure_slices,
    review_meta_sidecar_path,
)

RASTERIZER_WIDTH = 2000
RENDER_CACHE_VERSION = 1
GATE_CODE_FILES = (
    "schemas/mei-CMN-5.1.rng",
    "scripts/ai_editorial_loop/gate.py",
    "scripts/ai_editorial_loop/render.py",
    "scripts/musical_lint.py",
)


def _extract_raw_dsl(raw_mei: Path) -> dict[str, dict[str, list[str]]]:
    root = ET.parse(raw_mei).getroot()
    all_ties = list(root.findall(f".//{MEI}tie"))
    out: dict[str, dict[str, list[str]]] = {}
    for m in root.findall(f".//{MEI}measure"):
        mid = m.get(XML_ID, "")
        if mid:
            out[mid] = mei_measure_to_dsl(m, all_ties=all_ties, include_ids=False)
    return out


ZONE_COORDS = ("ulx", "uly", "lrx", "lry")


def _measure_zones(surface: ET.Element) -> dict[str, dict]:
    return {
        zid: {"zone_id": zid, **{key: int(round(float(zone.get(key) or 0))) for key in ZONE_COORDS}}
        for zone in surface.findall(f"{MEI}zone")
        if zone.get("type") in (None, "measure") and (zid := zone.get(XML_ID))
    }


def _facs_zone_id(measure: ET.Element) -> str:
    links = (measure.get("facs") or "").split()
    return links[0].removeprefix("#") if links else ""


def _crop_surface(
    surface: ET.Element, scan: Path, zone_systems: list[list[dict]], render_dir: Path, stem: str
) -> dict:
    from PIL import Image

    # Preserve the system indices even when a system has no linked scan boxes.
    crop_zones = [[z for z in system if all(k in z for k in ZONE_COORDS)] for system in zone_systems]
    graphic = surface.find(f"{MEI}graphic")
    g_w = int(round(float(graphic.get("width") or 0))) if graphic is not None else 0
    g_h = int(round(float(graphic.get("height") or 0))) if graphic is not None else 0
    has_four = all(surface.get(k) is not None for k in ZONE_COORDS)
    left = int(round(float(surface.get("ulx") or 0))) if has_four else 0
    top = int(round(float(surface.get("uly") or 0))) if has_four else 0
    right = int(round(float(surface.get("lrx") or g_w)))
    bottom = int(round(float(surface.get("lry") or g_h)))
    width, height = right - left, bottom - top
    if width > 0 and height > 0:
        with Image.open(scan) as image:
            image_width, image_height = image.size
        if (left, top, width, height) != (0, 0, image_width, image_height):
            crop_zones = [
                [
                    {
                        **z,
                        "ulx": round((z["ulx"] - left) * image_width / width),
                        "uly": round((z["uly"] - top) * image_height / height),
                        "lrx": round((z["lrx"] - left) * image_width / width),
                        "lry": round((z["lry"] - top) * image_height / height),
                    }
                    for z in system
                ]
                for system in crop_zones
            ]
    return crop_facsimile_systems_and_measures(scan, crop_zones, render_dir / "facs_crops", prefix=f"{stem}_facs")


def _stage_page_facs(
    args: argparse.Namespace, page_entry: dict, render_dir: Path, stem: str
) -> tuple[list[list[dict]], dict | None]:
    original = page_entry["zone_systems"]
    cached = (original, page_entry.get("facs_crops"))
    root = ET.parse(args.edited_mei).getroot()
    section = root.find(f".//{MEI}section")
    surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
    if section is None or not surfaces:
        return cached

    measures = {m.get(XML_ID): m for m in section.findall(f"{MEI}measure") if m.get(XML_ID)}
    links = {mid: zid for mid, measure in measures.items() if (zid := _facs_zone_id(measure))}
    prior_by_zone = {z["zone_id"]: z for system in original for z in system}
    prior_by_measure = {z["measure_id"]: z for z in prior_by_zone.values() if z.get("measure_id")}
    match_ids = set(prior_by_zone) | set(links.values())
    surface = max(surfaces, key=lambda s: len(_measure_zones(s).keys() & match_ids))
    zones = _measure_zones(surface)

    def geometry(records: dict[str, dict]) -> list[tuple]:
        return sorted((zid, *(z.get(key) for key in ZONE_COORDS)) for zid, z in records.items())

    if (links == {mid: z["zone_id"] for mid, z in prior_by_measure.items()}
            and geometry(zones) == geometry(prior_by_zone)):
        return cached
    repo_root = edition_root_for(args.stage0_dir)
    scan_path = page_entry.get("facs_image")
    candidates = [
        args.facs_image,
        Path(scan_path) if scan_path else None,
        args.stage0_dir / scan_path if scan_path else None,
        (page_entry.get("facs_crops") or {}).get("source_image"),
        load_edition_config(repo_root).img_path(repo_root, page_entry["bsb_stem"]),
    ]
    scan = next((Path(p) for p in candidates if p and Path(p).is_file()), None)
    if scan is None:
        return cached

    # Keep anonymous printed boxes from alignment-review manifests. Such boxes
    # provide facsimile context even when Stage 0 could not pair them to notation.
    if not prior_by_measure and not links:
        rebuilt = [[{**z, **zones[z["zone_id"]]} for z in system if z["zone_id"] in zones] for system in original]
        added = zones.keys() - prior_by_zone.keys()
        if added:
            rebuilt.append([zones[zid] for zid in sorted(added)])
    else:
        surface_id = surface.get(XML_ID) if len(surfaces) > 1 else None
        _, systems = group_section_measure_slices(section, surface_id=surface_id)
        rebuilt = []
        for mids in systems:
            system = []
            for mid in mids:
                zid = links.get(mid, "")
                previous = prior_by_measure.get(mid)
                if previous is None:
                    same_zone = prior_by_zone.get(zid, {})
                    previous = same_zone if same_zone.get("measure_id") not in measures else {}
                metadata = {k: v for k, v in previous.items() if k not in ZONE_COORDS}
                system.append({
                    **metadata, **zones.get(zid, {}),
                    "zone_id": zid, "measure_id": mid, "measure_n": measures[mid].get("n", ""),
                })
            rebuilt.append(system)

    return rebuilt, _crop_surface(surface, scan, rebuilt, render_dir, stem)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(Path(path).read_bytes())


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _atomic_write_json(path: Path, payload: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def default_work_key(work_mei: Path) -> str:
    return Path(work_mei).stem.removesuffix("_corr")


def shared_work_render_dir(base_dir: Path, work_key: str) -> Path:
    return Path(base_dir) / f"{work_key}_work_edited_renders"


def canonical_work_review_html_name(
    work_key: str, page_idx: int, page_no: int, *, edition_config: EditionConfig | None = None,
) -> str:
    digits = (edition_config or load_edition_config(ROOT)).source.page_digits
    return f"review_{work_key}_p{page_idx:02d}_{page_no:0{digits}d}.html"


def plan_work_review_outputs(
    mei_path: Path,
    *,
    work_key: str,
    out_dir: Path,
    edition_config: EditionConfig | None = None,
) -> list[dict[str, Any]]:
    """Return the canonical HTML/sidecar paths ``--all-pages`` will write for ``mei_path``."""
    mei_path = Path(mei_path)
    out_dir = Path(out_dir)
    mei_root = ET.parse(mei_path).getroot()
    surfaces = mei_root.findall(f".//{MEI}facsimile/{MEI}surface")
    if not surfaces:
        raise ValueError(f"No <surface> found in {mei_path}")
    cfg = edition_config or load_edition_config(edition_root_for(mei_path))
    planned: list[dict[str, Any]] = []
    for page_idx, surf in enumerate(surfaces, start=1):
        meta = _surface_page_meta(mei_path, surf, page_idx, edition_config=cfg)
        html_name = canonical_work_review_html_name(work_key, page_idx, int(meta["page_no"]), edition_config=cfg)
        html_path = out_dir / html_name
        planned.append({
            "page_idx": page_idx,
            "page_no": int(meta["page_no"]),
            "html": html_path,
            "sidecar": html_path.with_suffix(".meta.json"),
            "html_name": html_name,
        })
    return planned


def _canonical_staff_roles(staff_roles: dict[str, Any] | None) -> dict[str, str] | None:
    if staff_roles is None or not isinstance(staff_roles, dict):
        return None
    return {str(k): str(v) for k, v in sorted(staff_roles.items(), key=lambda item: str(item[0]))}


def _manifest_staff_roles(work_mei: Path, work_key: str, root: Path) -> dict[str, str] | None:
    names = {work_mei.name, f"{work_key}.mei", f"{work_key}_corr.mei"}
    paths = load_edition_config(root).paths
    for rel in (paths.editorial_works, paths.works_manifest):
        path = root / rel
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for work in data.get("works") or []:
            if not isinstance(work, dict):
                continue
            file_name = Path(str(work.get("file") or "")).name
            if work.get("key") == work_key or file_name in names:
                return _canonical_staff_roles(work.get("staff_roles"))
    return None


def resolve_work_staff_roles(
    work_mei: Path,
    *,
    work_key: str,
    staff_roles: dict[str, Any] | None = None,
    root: Path = ROOT,
) -> dict[str, str] | None:
    if staff_roles is not None:
        return _canonical_staff_roles(staff_roles) or {}
    return _manifest_staff_roles(work_mei, work_key, root)


def _camat_version() -> str:
    try:
        from importlib.metadata import version

        return version("camat")
    except Exception:
        try:
            from camat.mei_validation import camat_provenance

            return str(camat_provenance().get("module_version") or camat_provenance().get("distribution_version") or "")
        except Exception:
            return ""


def _gate_code_hashes(root: Path = ROOT) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for rel in GATE_CODE_FILES:
        path = Path(root) / rel
        if not path.is_file():
            path = ROOT / rel
        hashes[rel] = _sha256_file(path) if path.is_file() else ""
    hashes["camat"] = _camat_version()
    return hashes


def _tool_identity(name: str) -> dict[str, Any]:
    path = shutil.which(name)
    version = ""
    if path:
        try:
            proc = subprocess.run([path, "--version"], capture_output=True, text=True)
            text = (proc.stdout or proc.stderr or "").strip().splitlines()
            version = text[0] if text else ""
        except OSError:
            version = ""
    return {"available": bool(path), "path": path or "", "version": version}


def _verovio_version() -> str:
    try:
        import verovio

        return str(verovio.toolkit().getVersion())
    except Exception:
        return ""


def extract_surface_zone_systems(
    root_el: ET.Element,
    surf: ET.Element,
    page_idx: int,
) -> list[list[dict[str, Any]]]:
    """Walk ``<section>`` and group measures belonging to ``surf`` into ``<sb/>`` systems."""
    surf_id = surf.get(XML_ID, "")
    zones_by_id = _measure_zones(surf)
    sec = root_el.find(f".//{MEI}section")
    if sec is None:
        raise ValueError("No <section> found in work MEI")

    in_page = False
    cur_sys: list[dict[str, Any]] = []
    zone_systems: list[list[dict[str, Any]]] = []
    for ch in sec:
        if not isinstance(ch.tag, str):
            continue
        tag = ch.tag.rsplit("}", 1)[-1]
        if tag == "pb":
            pb_surf = (ch.get("facs") or "").removeprefix("#")
            if in_page and cur_sys:
                zone_systems.append(cur_sys)
                cur_sys = []
            in_page = (pb_surf == surf_id) if surf_id else (ch.get("n") == str(page_idx))
        elif tag == "sb" and in_page:
            if cur_sys:
                zone_systems.append(cur_sys)
                cur_sys = []
        elif tag == "measure" and in_page:
            mid = ch.get(XML_ID, "")
            zid = _facs_zone_id(ch)
            zrec = dict(zones_by_id.get(zid, {"zone_id": zid, "ulx": 0, "uly": 0, "lrx": 100, "lry": 100}))
            zrec["measure_id"] = mid
            zrec["measure_n"] = ch.get("n", "")
            cur_sys.append(zrec)
    if cur_sys:
        zone_systems.append(cur_sys)
    return zone_systems


def detect_system_offset(
    bsb_stem: str,
    zone_systems: list[list[dict[str, Any]]],
    root: Path = ROOT,
) -> int:
    """Auto-detect 0-based printed-page system offset for split works (e.g. Canones aliquot)."""
    if not zone_systems:
        return 0
    cfg = load_edition_config(root)
    ann_xml = cfg.corpus_path(root) / f"{bsb_stem}_measure_annotations.xml"
    if not ann_xml.is_file():
        return 0
    try:
        import stage0_prepass as s0

        overrides = s0.load_zone_overrides(root=root, edition_config=cfg)
        all_zones, _ = s0.load_annotation_zones(ann_xml, bsb_stem, zone_overrides=overrides.get(bsb_stem, {}))
        all_page_systems, _ = s0.cluster_zones_into_systems(all_zones, stage0=cfg.stage0)
        first_sys_zids = {z.get("zone_id", "") for z in zone_systems[0] if z.get("zone_id")}
        for idx0, p_sys in enumerate(all_page_systems):
            p_zids = {z.get("zone_id", "") for z in p_sys}
            if first_sys_zids & p_zids:
                return idx0
    except Exception:
        return 0
    return 0


def _surface_page_meta(work_mei: Path, surf: ET.Element, page_idx: int, *, edition_config: EditionConfig | None = None) -> dict[str, Any]:
    g_el = surf.find(f"{MEI}graphic")
    g_target = g_el.get("target", "") if g_el is not None else ""
    cfg = edition_config or load_edition_config(edition_root_for(work_mei))
    number = cfg.parse_page_number(g_target)
    bsb_stem = cfg.page_stem(number) if number is not None else work_mei.stem
    page_no = number if number is not None else page_idx
    printed_page = cfg.printed_page(number) if number is not None else page_idx
    return {
        "bsb_stem": bsb_stem,
        "page_no": page_no,
        "printed_page": printed_page,
        "graphic_target": g_target,
    }


def _resolve_local_scan(
    *,
    bsb_stem: str,
    facs_image: Path | None,
    root: Path,
) -> Path | None:
    candidates = [
        Path(os.path.abspath(str(facs_image))) if facs_image is not None else None,
        load_edition_config(root).img_path(root, bsb_stem),
    ]
    return next((path for path in candidates if path is not None and path.is_file()), None)


def _surface_bounds(surf: ET.Element) -> dict[str, Any]:
    graphic = surf.find(f"{MEI}graphic")
    return {
        "ulx": surf.get("ulx"),
        "uly": surf.get("uly"),
        "lrx": surf.get("lrx"),
        "lry": surf.get("lry"),
        "graphic_width": graphic.get("width") if graphic is not None else None,
        "graphic_height": graphic.get("height") if graphic is not None else None,
    }


def _zone_geometry(zone_systems: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    return [
        [
            {"zone_id": z.get("zone_id"), **{key: z.get(key) for key in ZONE_COORDS}}
            for z in system
        ]
        for system in zone_systems
    ]


def _facs_crop_cache_key(
    *,
    scan: Path | None,
    surf: ET.Element,
    zone_systems: list[list[dict[str, Any]]],
) -> dict[str, Any]:
    return {
        "scan_sha256": _sha256_file(scan) if scan is not None and scan.is_file() else None,
        "surface_bounds": _surface_bounds(surf),
        "zone_coords": _zone_geometry(zone_systems),
    }


def _iter_render_files(verovio_info: dict[str, Any], facs_crops_by_surface: dict[str, Any]) -> list[Path]:
    files: list[Path] = []
    for raw in verovio_info.get("page_svgs") or []:
        if raw:
            files.append(Path(raw))
    for raw in verovio_info.get("page_pngs") or []:
        if raw:
            files.append(Path(raw))
    for system in verovio_info.get("systems") or []:
        if not isinstance(system, dict):
            continue
        for key in ("png", "svg"):
            raw = system.get(key)
            if raw:
                files.append(Path(raw))
    measure_pngs = verovio_info.get("measure_pngs") or {}
    if isinstance(measure_pngs, dict):
        files.extend(Path(p) for p in measure_pngs.values() if p)
    for crops in (facs_crops_by_surface or {}).values():
        if not isinstance(crops, dict):
            continue
        for system in crops.get("systems") or []:
            png = system.get("png") if isinstance(system, dict) else None
            if png:
                files.append(Path(png))
        measure_map = crops.get("measure_pngs") or {}
        if isinstance(measure_map, dict):
            files.extend(Path(p) for p in measure_map.values() if p)
    # Preserve order while dropping duplicates.
    seen: set[str] = set()
    out: list[Path] = []
    for path in files:
        key = str(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def _file_hashes_for(paths: list[Path], render_dir: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(f"Rendered file missing: {path}")
        try:
            key = path.resolve().relative_to(render_dir.resolve()).as_posix()
        except ValueError:
            key = str(path.resolve())
        hashes[key] = _sha256_file(path)
    return hashes


def _cached_files_intact(manifest: dict[str, Any], render_dir: Path) -> bool:
    hashes = manifest.get("file_hashes") or {}
    if not isinstance(hashes, dict) or not hashes:
        return False
    for rel, expected in hashes.items():
        path = Path(rel)
        if not path.is_absolute():
            path = render_dir / rel
        if not path.is_file():
            return False
        try:
            if _sha256_file(path) != expected:
                return False
        except OSError:
            return False
    verovio_info = manifest.get("verovio") or {}
    facs = manifest.get("facs_crops_by_surface") or {}
    if not isinstance(verovio_info, dict) or not isinstance(facs, dict):
        return False
    for path in _iter_render_files(verovio_info, facs):
        if not path.is_file():
            return False
        try:
            rel = path.resolve().relative_to(render_dir.resolve()).as_posix()
        except ValueError:
            rel = str(path.resolve())
        recorded = hashes.get(rel) or hashes.get(str(path)) or hashes.get(str(path.resolve()))
        if recorded is None or _sha256_file(path) != recorded:
            return False
    return True


def _read_render_manifest(render_dir: Path) -> dict[str, Any] | None:
    manifest_path = Path(render_dir) / "render_cache_manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _prune_stale_renders(
    render_dir: Path,
    render_prefix: str,
    *,
    prior_manifest: dict[str, Any] | None,
    keep_paths: list[Path],
) -> None:
    """Drop previously generated prefix renders inside render_dir not in the newly generated set."""
    render_dir_resolved = Path(render_dir).resolve()
    keep: set[Path] = set()
    for raw in keep_paths:
        path = Path(raw)
        try:
            keep.add(path.resolve())
        except OSError:
            keep.add(path)
    candidates: list[Path] = []
    if isinstance(prior_manifest, dict):
        verovio = prior_manifest.get("verovio") if isinstance(prior_manifest.get("verovio"), dict) else {}
        facs = (
            prior_manifest.get("facs_crops_by_surface")
            if isinstance(prior_manifest.get("facs_crops_by_surface"), dict)
            else {}
        )
        candidates.extend(_iter_render_files(verovio, facs))
    for pattern in (
        f"{render_prefix}_p*.svg",
        f"{render_prefix}_p*.png",
        f"{render_prefix}_sys*.png",
        f"{render_prefix}_m*.png",
    ):
        candidates.extend(Path(render_dir).glob(pattern))
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if path.is_symlink():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(render_dir_resolved) or resolved == render_dir_resolved:
            continue
        if resolved in keep or path.name in {".render_cache.lock", "render_cache_manifest.json"}:
            continue
        if path.is_file():
            path.unlink()


def _guard_leipzig_svgs(page_svgs: list[Any], work_key: str) -> None:
    for raw_svg in page_svgs or []:
        svg_path = Path(raw_svg) if raw_svg else None
        if svg_path and svg_path.is_file() and "Leipzig" in svg_path.read_text(encoding="utf-8", errors="replace"):
            raise RuntimeError(f"Leipzig glyph detected in Verovio SVG for {work_key}: {svg_path.name}")


def _work_cache_inputs(
    *,
    work_mei: Path,
    staff_roles: dict[str, str] | None,
    render_prefix: str,
    facs_keys: dict[str, Any],
    root: Path,
) -> dict[str, Any]:
    return {
        "mei_sha256": _sha256_file(work_mei),
        "staff_roles": staff_roles,
        "render_prefix": render_prefix,
        "render_measures": True,
        "verovio_options": dict(VEROVIO_PAGE_OPTIONS),
        "verovio_version": _verovio_version(),
        "font": VEROVIO_PAGE_OPTIONS.get("font", "default"),
        "rasterizer_width": RASTERIZER_WIDTH,
        "gate_code_hashes": _gate_code_hashes(root),
        "xmllint": _tool_identity("xmllint"),
        "rsvg_convert": _tool_identity("rsvg-convert"),
        "facs_crops": facs_keys,
    }


def _load_work_cache(render_dir: Path, cache_key: str, inputs: dict[str, Any]) -> dict[str, Any] | None:
    manifest_path = render_dir / "render_cache_manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None
    if manifest.get("cache_version") != RENDER_CACHE_VERSION:
        return None
    if manifest.get("cache_key") != cache_key:
        return None
    if _canonical_json(manifest.get("inputs")) != _canonical_json(inputs):
        return None
    if not isinstance(manifest.get("verovio"), dict):
        return None
    if not isinstance(manifest.get("gate_report"), dict):
        return None
    if not isinstance(manifest.get("facs_crops_by_surface"), dict):
        return None
    if not isinstance(manifest.get("file_hashes"), dict):
        return None
    if not _cached_files_intact(manifest, render_dir):
        return None
    return manifest


def render_work_review_bundle(
    work_mei: Path,
    *,
    work_key: str | None = None,
    pages: list[int] | None = None,
    all_pages: bool = False,
    work_page: int = 1,
    out: Path | None = None,
    out_dir: Path | None = None,
    render_dir: Path | None = None,
    staff_roles: dict[str, Any] | None = None,
    use_cache: bool = True,
    require_pass: bool = False,
    system_offset: int | None = None,
    facs_image: Path | None = None,
    position_check: bool = False,
    position_json: Path | None = None,
    title: str | None = None,
    default_scope: str = "both",
    default_layout: str = "stacked",
    default_raw: str = "hidden",
    default_code: str = "mei",
    default_zoom: str = "m",
    default_zones: str = "view",
    root: Path | None = None,
) -> dict[str, Any]:
    """Render one or all work-mode Review Workbench pages from a shared whole-work gate/render."""
    t0 = time.monotonic()
    work_mei = Path(work_mei).resolve()
    if not work_mei.is_file():
        raise FileNotFoundError(f"Work MEI not found: {work_mei}")
    root = root or edition_root_for(work_mei)
    work_key = work_key or default_work_key(work_mei)
    resolved_roles = resolve_work_staff_roles(work_mei, work_key=work_key, staff_roles=staff_roles, root=root)

    mei_root = ET.parse(work_mei).getroot()
    surfaces = mei_root.findall(f".//{MEI}facsimile/{MEI}surface")
    if not surfaces:
        raise ValueError(f"No <surface> found in {work_mei}")

    if all_pages:
        page_indices = list(range(1, len(surfaces) + 1))
        if out_dir is None:
            raise ValueError("--out-dir is required when rendering all work pages")
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        if pages:
            page_indices = [int(p) for p in pages]
        else:
            page_indices = [int(work_page)]
        for page_idx in page_indices:
            if page_idx < 1 or page_idx > len(surfaces):
                raise ValueError(f"work page {page_idx} out of range (1..{len(surfaces)})")
        if out is None and out_dir is None:
            raise ValueError("Single-page work rendering requires --out or --out-dir")
        if out_dir is not None:
            Path(out_dir).mkdir(parents=True, exist_ok=True)

    if render_dir is None:
        if all_pages:
            render_dir = shared_work_render_dir(Path(out_dir), work_key)
        elif out is not None:
            render_dir = shared_work_render_dir(Path(out).resolve().parent, work_key)
        else:
            render_dir = shared_work_render_dir(Path(out_dir), work_key)
    render_dir = Path(render_dir)
    render_dir.mkdir(parents=True, exist_ok=True)

    lock_fd = os.open(str(render_dir / ".render_cache.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
        return _render_work_review_bundle_locked(
            work_mei,
            work_key=work_key,
            page_indices=page_indices,
            all_pages=all_pages,
            out=out,
            out_dir=out_dir,
            render_dir=render_dir,
            resolved_roles=resolved_roles,
            surfaces=surfaces,
            mei_root=mei_root,
            use_cache=use_cache,
            require_pass=require_pass,
            system_offset=system_offset,
            facs_image=facs_image,
            position_check=position_check,
            position_json=position_json,
            title=title,
            default_scope=default_scope,
            default_layout=default_layout,
            default_raw=default_raw,
            default_code=default_code,
            default_zoom=default_zoom,
            default_zones=default_zones,
            root=root,
            t0=t0,
        )
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def _render_work_review_bundle_locked(
    work_mei: Path,
    *,
    work_key: str,
    page_indices: list[int],
    all_pages: bool,
    out: Path | None,
    out_dir: Path | None,
    render_dir: Path,
    resolved_roles: dict[str, str] | None,
    surfaces: list[ET.Element],
    mei_root: ET.Element,
    use_cache: bool,
    require_pass: bool,
    system_offset: int | None,
    facs_image: Path | None,
    position_check: bool,
    position_json: Path | None,
    title: str | None,
    default_scope: str,
    default_layout: str,
    default_raw: str,
    default_code: str,
    default_zoom: str,
    default_zones: str,
    root: Path,
    t0: float,
) -> dict[str, Any]:
    cfg = load_edition_config(root)
    render_prefix = f"{work_mei.stem}_work"
    page_specs: list[dict[str, Any]] = []
    facs_keys: dict[str, Any] = {}
    for page_idx in range(1, len(surfaces) + 1):
        surf = surfaces[page_idx - 1]
        meta = _surface_page_meta(work_mei, surf, page_idx, edition_config=cfg)
        zone_systems = extract_surface_zone_systems(mei_root, surf, page_idx)
        scan = _resolve_local_scan(
            bsb_stem=meta["bsb_stem"],
            facs_image=facs_image if (not all_pages and page_idx == page_indices[0]) else None,
            root=root,
        )
        facs_keys[str(page_idx)] = _facs_crop_cache_key(scan=scan, surf=surf, zone_systems=zone_systems)
        page_specs.append({
            "page_idx": page_idx,
            "surf": surf,
            "zone_systems": zone_systems,
            "scan": scan,
            **meta,
        })

    inputs = _work_cache_inputs(
        work_mei=work_mei,
        staff_roles=resolved_roles,
        render_prefix=render_prefix,
        facs_keys=facs_keys,
        root=root,
    )
    cache_key = _sha256_bytes(_canonical_json(inputs).encode("utf-8"))
    cache_hit = False
    gate: dict[str, Any]
    edited_all: dict[str, Any]
    facs_crops_by_surface: dict[str, Any] = {}

    prior_manifest = _read_render_manifest(render_dir)
    cached = _load_work_cache(render_dir, cache_key, inputs) if use_cache else None
    facs_updated = False
    if cached is not None:
        gate = dict(cached.get("gate_report") or {})
        edited_all = dict(cached.get("verovio") or gate.get("verovio") or {})
        facs_crops_by_surface = dict(cached.get("facs_crops_by_surface") or {})
        cache_hit = True
    else:
        gate = run_deterministic_gate(
            work_mei,
            staff_roles=resolved_roles,
            page_mode=False,
            render_dir=render_dir,
            render_prefix=render_prefix,
            render_measures=True,
            expected_pages=len(surfaces),
        )
        edited_all = gate.get("verovio") or render_mei_page_and_crops(
            work_mei,
            render_dir,
            prefix=render_prefix,
            render_measures=True,
            width=RASTERIZER_WIDTH,
        )

    page_svgs = edited_all.get("page_svgs") or []
    if len(page_svgs) != len(surfaces):
        raise RuntimeError(
            f"Rendered page count {len(page_svgs)} != surface count {len(surfaces)} for {work_key}"
        )

    if require_pass and not gate.get("passed"):
        raise RuntimeError(
            f"Deterministic gate failed for {work_key} "
            f"({gate.get('blocking_error_count')} blocking): {gate.get('blocking_errors', [])[:3]}"
        )

    _guard_leipzig_svgs(page_svgs, work_key)

    rendered_pages: list[dict[str, Any]] = []
    for spec in page_specs:
        page_idx = spec["page_idx"]
        zone_systems = spec["zone_systems"]
        scan = spec["scan"]
        facs_crops = facs_crops_by_surface.get(str(page_idx))
        if (
            page_idx in page_indices
            and facs_crops is None
            and scan is not None
            and zone_systems
        ):
            facs_crops = _crop_surface(spec["surf"], scan, zone_systems, render_dir, spec["bsb_stem"])
            if facs_crops is not None:
                facs_updated = True
        if facs_crops is not None:
            facs_crops_by_surface[str(page_idx)] = facs_crops

        if page_idx not in page_indices:
            continue

        page_sys_crops = [dict(s) for s in edited_all.get("systems", []) if int(s.get("page", 1)) == page_idx]
        for local_idx, system in enumerate(page_sys_crops, start=1):
            system["system"] = local_idx
        edited_crops = {**edited_all, "systems": page_sys_crops}

        if system_offset is not None and not all_pages:
            resolved_offset = int(system_offset)
        else:
            resolved_offset = detect_system_offset(spec["bsb_stem"], zone_systems, root=root)

        bundles = build_page_system_bundles(
            work_mei,
            printed_page=spec["printed_page"],
            bsb_stem=spec["bsb_stem"],
            zone_systems=zone_systems,
            facs_crops=facs_crops,
            verovio_crops=edited_crops,
            gate_report=gate,
            system_offset=resolved_offset,
        )
        m_mei, m_ev, s_mei, s_ev = extract_edited_mei_details(work_mei, bundles)

        position_data = None
        if position_json is not None and Path(position_json).is_file() and not all_pages:
            position_data = json.loads(Path(position_json).read_text(encoding="utf-8"))
        elif position_check and scan is not None and zone_systems:
            from ai_editorial_loop import notehead_geometry as ng

            page_geom = ng.load_page_for_mei(mei_root, scan_path=scan, surface_index=page_idx)
            if page_geom is not None:
                page_mids = {m["measure_id"] for b in bundles for m in b.get("measures", []) if m.get("measure_id")}
                pos_res = ng.score_notes(mei_root, page_geom, measure_ids=page_mids or None)
                position_data = ng.build_workbench_position_data(mei_root, page_geom, pos_res)

        if all_pages or out is None:
            dest_dir = Path(out_dir) if out_dir is not None else Path(out).resolve().parent
            out_html = dest_dir / canonical_work_review_html_name(work_key, page_idx, spec["page_no"], edition_config=cfg)
        else:
            out_html = Path(out)

        page_title = title or (
            f"MEI Review Workbench · {work_mei.stem} p.{page_idx} ({spec['bsb_stem']}, DdT p. {spec['printed_page']})"
        )
        out_path = build_3pane_review_html(
            title=page_title,
            bsb_stem=spec["bsb_stem"],
            physical_bsb_stem=spec["bsb_stem"] if cfg.parse_page_number(spec["bsb_stem"]) is not None else "",
            unit_id=work_mei.stem,
            printed_page=spec["printed_page"],
            bundles=bundles,
            raw_crops=None,
            edited_crops=edited_crops,
            raw_dsl_by_measure={},
            edited_mei_path=work_mei,
            edited_mei_by_measure=m_mei,
            events_by_measure=m_ev,
            edited_mei_by_system=s_mei,
            events_by_system=s_ev,
            facs_crops=facs_crops,
            surface_index=page_idx,
            render_mode="work",
            facs_image_path=facs_image if not all_pages else None,
            gate_report=gate,
            out_html=out_html,
            default_scope=default_scope,
            default_layout=default_layout,
            default_raw=default_raw,
            default_code=default_code,
            default_zoom=default_zoom,
            default_zones=default_zones,
            position_data=position_data,
        )
        try:
            out_rel = str(out_path.resolve().relative_to(root.resolve()))
        except ValueError:
            out_rel = str(out_path)
        rendered_pages.append({
            "work_key": work_key,
            "page_idx": page_idx,
            "page_no": spec["page_no"],
            "printed_page": spec["printed_page"],
            "bsb_stem": spec["bsb_stem"],
            "out_html": out_rel,
            "bytes": out_path.stat().st_size,
            "systems": len(bundles),
            "bars": sum(len(b.get("measures", [])) for b in bundles),
            "system_offset": resolved_offset,
            "sidecar": str(review_meta_sidecar_path(out_path)),
        })

    keep_files = _iter_render_files(edited_all, facs_crops_by_surface)
    if not cache_hit:
        _prune_stale_renders(
            render_dir,
            render_prefix,
            prior_manifest=prior_manifest,
            keep_paths=keep_files,
        )
    if not cache_hit or facs_updated:
        file_hashes = _file_hashes_for(keep_files, render_dir)
        _atomic_write_json(
            render_dir / "render_cache_manifest.json",
            {
                "cache_version": RENDER_CACHE_VERSION,
                "cache_key": cache_key,
                "inputs": inputs,
                "gate_report": gate,
                "verovio": edited_all,
                "file_hashes": file_hashes,
                "facs_crops_by_surface": facs_crops_by_surface,
            },
        )

    return {
        "work_key": work_key,
        "cache_hit": cache_hit,
        "render_dir": str(render_dir),
        "pages": rendered_pages,
        "gate_passed": bool(gate.get("passed")),
        "blocking_error_count": int(gate.get("blocking_error_count", 0)),
        "warning_count": int(gate.get("warning_count", 0)),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "staff_roles": resolved_roles,
        "gate_report": gate,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", type=int, default=None, help="Source image number")
    parser.add_argument("--unit", default=None, help="Optional unit_id key in stage0_manifest.json (for split canon units)")
    parser.add_argument("--stage0-dir", type=Path, default=None, help="Stage 0 output directory containing stage0_manifest.json")
    parser.add_argument("--edited-mei", type=Path, default=None, help="Stage 0 or AI-edited MEI file to review")
    parser.add_argument("--work-mei", type=Path, default=None, help="Optional assembled *_corr.mei work file to review directly (no --stage0-dir required)")
    parser.add_argument("--work-page", type=int, default=1, help="1-based page/surface index within --work-mei (default: 1)")
    parser.add_argument("--all-pages", action="store_true", help="Render every surface of --work-mei in one invocation")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory for canonical review_<work_key>_pXX_YYYYY.html files when --all-pages is used")
    parser.add_argument("--work-key", default=None, help="Canonical work key for filenames and the shared render directory")
    parser.add_argument("--staff-roles", default=None, help="JSON dict of staff_n -> role passed through to run_deterministic_gate")
    parser.add_argument("--no-cache", action="store_true", help="Bypass the work-level render cache and force a fresh gate + Verovio render")
    parser.add_argument("--require-pass", action="store_true", help="Fail non-zero if the deterministic gate fails")
    parser.add_argument("--system-offset", type=int, default=None, help="Optional 0-based printed-page system offset for --work-mei split canons (auto-detected if omitted)")
    parser.add_argument("--facs-image", type=Path, default=None, help="Optional local BSB scan image path")
    parser.add_argument("--out", type=Path, default=None, help="Output HTML file path (required unless --all-pages)")
    parser.add_argument("--render-dir", type=Path, default=None, help="Directory for edited MEI PNG/SVG renders (default: shared <work_key>_work_edited_renders in work mode)")
    parser.add_argument("--title", default=None, help="Custom page title")
    parser.add_argument("--default-scope", choices=sorted(VALID_SCOPES), default="both", help="Initial review scope (default: both)")
    parser.add_argument("--default-layout", choices=sorted(VALID_LAYOUTS), default="stacked", help="Initial pane layout (default: stacked)")
    parser.add_argument("--default-raw", choices=sorted(VALID_RAW_MODES), default="hidden", help="Initial Raw OMR pane visibility (default: hidden)")
    parser.add_argument("--default-code", choices=sorted(VALID_CODE_MODES), default="mei", help="Initial code drawer view (default: mei)")
    parser.add_argument("--default-zoom", choices=sorted(VALID_ZOOMS), default="m", help="Initial image zoom preset (default: m)")
    parser.add_argument("--default-zones", choices=sorted(VALID_ZONE_MODES), default="view", help="Initial facsimile bounding-box mode (default: view)")
    parser.add_argument("--position-check", action="store_true", help="Compute CV notehead-position flags and Staff Ruler overlay")
    parser.add_argument("--position-json", type=Path, default=None, help="Optional precomputed position-check JSON payload")
    args = parser.parse_args(argv)

    if args.work_mei is not None:
        return _run_work_mei_mode(args, parser)

    if args.out is None:
        parser.error("--out is required unless --work-mei --all-pages is used")
    if args.stage0_dir is None or args.edited_mei is None:
        parser.error("Either --work-mei OR (--stage0-dir and --edited-mei) must be provided")

    repo_root = edition_root_for(args.stage0_dir)
    cfg = load_edition_config(repo_root)
    manifest = json.loads((args.stage0_dir / "stage0_manifest.json").read_text(encoding="utf-8"))
    if args.unit:
        page_entry = next((p for p in manifest["pages"] if p.get("unit_id") == args.unit or p["bsb_stem"] == args.unit), None)
        if page_entry is None:
            parser.error(f"Unit {args.unit} not found in {args.stage0_dir / 'stage0_manifest.json'}")
        stem = page_entry.get("unit_id") or page_entry["bsb_stem"]
    elif args.page is not None:
        stem = cfg.page_stem(args.page)
        page_entry = next((p for p in manifest["pages"] if p["bsb_stem"] == stem), None)
        if page_entry is None:
            parser.error(f"Page {stem} not found in {args.stage0_dir / 'stage0_manifest.json'}")
    else:
        parser.error("Either --page or --unit must be provided")

    aligned = page_entry.get("facs_systems_aligned", not page_entry.get("zone_mismatch"))
    render_dir = args.render_dir or (args.out.parent / f"{args.out.stem}_edited_renders")
    gate = run_deterministic_gate(
        args.edited_mei,
        staff_roles=page_entry.get("staff_roles"),
        page_mode=True,
        expected_pages=1 if aligned else None,
        expected_systems=page_entry["zone_system_count"] if aligned else None,
        render_dir=render_dir,
        render_prefix=f"{stem}_edited",
        render_measures=True,
    )
    edited_crops = gate.get("verovio") or render_mei_page_and_crops(
        args.edited_mei, render_dir, prefix=f"{stem}_edited", render_measures=True
    )
    zone_systems, facs_crops = _stage_page_facs(args, page_entry, render_dir, stem)
    bundles = build_page_system_bundles(
        args.edited_mei,
        printed_page=page_entry["printed_page"],
        bsb_stem=page_entry["bsb_stem"],
        zone_systems=zone_systems,
        facs_crops=facs_crops,
        verovio_crops=edited_crops,
        gate_report=gate,
        system_offset=int(page_entry.get("system_offset", 0)),
    )
    raw_mei_raw = page_entry.get("raw_mei")
    raw_mei_path = Path(raw_mei_raw) if raw_mei_raw else None
    raw_dsl = _extract_raw_dsl(raw_mei_path) if raw_mei_path and raw_mei_path.is_file() else {}
    m_mei, m_ev, s_mei, s_ev = extract_edited_mei_details(args.edited_mei, bundles)

    position_data = None
    if args.position_json is not None and args.position_json.is_file():
        position_data = json.loads(args.position_json.read_text(encoding="utf-8"))
    elif args.position_check:
        scan_cand = next(
            (
                Path(p)
                for p in (
                    args.facs_image,
                    page_entry.get("facs_image"),
                    (facs_crops or {}).get("source_image"),
                    load_edition_config(repo_root).img_path(repo_root, page_entry["bsb_stem"]),
                )
                if p and Path(p).is_file()
            ),
            None,
        )
        if scan_cand is not None:
            from ai_editorial_loop import notehead_geometry as ng

            page_geom = ng.load_page(scan_cand, zone_systems)
            pos_res = ng.score_notes(args.edited_mei, page_geom)
            position_data = ng.build_workbench_position_data(args.edited_mei, page_geom, pos_res)

    title = args.title or f"MEI Review Workbench · {stem} (DdT p. {page_entry['printed_page']})"
    out_path = build_3pane_review_html(
        title=title,
        bsb_stem=stem,
        physical_bsb_stem=page_entry["bsb_stem"],
        unit_id=page_entry.get("unit_id") or "",
        printed_page=page_entry["printed_page"],
        bundles=bundles,
        raw_crops=page_entry.get("raw_crops"),
        edited_crops=edited_crops,
        raw_dsl_by_measure=raw_dsl,
        edited_mei_path=args.edited_mei,
        edited_mei_by_measure=m_mei,
        events_by_measure=m_ev,
        edited_mei_by_system=s_mei,
        events_by_system=s_ev,
        facs_crops=facs_crops,
        stage0_dir=args.stage0_dir,
        render_mode="page",
        facs_image_path=args.facs_image,
        gate_report=gate,
        out_html=args.out,
        default_scope=args.default_scope,
        default_layout=args.default_layout,
        default_raw=args.default_raw,
        default_code=args.default_code,
        default_zoom=args.default_zoom,
        default_zones=args.default_zones,
        position_data=position_data,
    )
    print(f"Wrote 3-pane review HTML: {out_path} ({out_path.stat().st_size:,} bytes)")
    print(f"Gate passed={gate['passed']} blocking={gate['blocking_error_count']} warnings={gate['warning_count']}")
    return 0


def _run_work_mei_mode(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Render Review Workbench v3 for one page or every surface of an assembled *_corr.mei work."""
    work_mei = Path(args.work_mei).resolve()
    if not work_mei.is_file():
        parser.error(f"Work MEI not found: {work_mei}")
    if args.all_pages:
        if args.out_dir is None:
            parser.error("--out-dir is required with --work-mei --all-pages")
    elif args.out is None:
        parser.error("--out is required for single-page --work-mei rendering")

    staff_roles = None
    if args.staff_roles:
        try:
            parsed_roles = json.loads(args.staff_roles)
        except json.JSONDecodeError as exc:
            parser.error(f"--staff-roles must be a JSON object: {exc}")
        if not isinstance(parsed_roles, dict):
            parser.error("--staff-roles must be a JSON object of staff_n -> role")
        staff_roles = parsed_roles

    try:
        summary = render_work_review_bundle(
            work_mei,
            work_key=args.work_key,
            all_pages=bool(args.all_pages),
            work_page=int(args.work_page),
            out=args.out,
            out_dir=args.out_dir,
            render_dir=args.render_dir,
            staff_roles=staff_roles,
            use_cache=not args.no_cache,
            require_pass=bool(args.require_pass),
            system_offset=args.system_offset,
            facs_image=args.facs_image,
            position_check=bool(args.position_check),
            position_json=args.position_json,
            title=args.title,
            default_scope=args.default_scope,
            default_layout=args.default_layout,
            default_raw=args.default_raw,
            default_code=args.default_code,
            default_zoom=args.default_zoom,
            default_zones=args.default_zones,
            root=edition_root_for(work_mei),
        )
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (FileNotFoundError, ValueError) as exc:
        parser.error(str(exc))

    for page in summary["pages"]:
        out_path = Path(page["out_html"])
        if not out_path.is_file():
            out_path = ROOT / page["out_html"]
        size = out_path.stat().st_size if out_path.is_file() else page.get("bytes", 0)
        print(f"Wrote work review HTML: {out_path} ({size:,} bytes)")
    print(
        f"Gate passed={summary['gate_passed']} blocking={summary['blocking_error_count']} "
        f"warnings={summary['warning_count']} cache_hit={summary['cache_hit']}"
    )
    if args.require_pass and not summary["gate_passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
