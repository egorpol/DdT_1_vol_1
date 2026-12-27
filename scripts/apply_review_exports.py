#!/usr/bin/env python3
"""Deterministically apply Review Workbench v2/v3 exported JSON edits back to MEI & zone overrides.

Transactional workflow:
  1. Resolve the target `<surface>` strictly (explicit `--surface-id` or `meta.surface_id`
     never silently falls back; fallback evidence must identify a unique surface) and partition
     `<section>` via the shared lossless `group_section_measure_slices` helper so system-local
     numbering on multi-page assembled works and intervening `<annot>`/`<dir>`/comments stay exact.
  2. Apply `measure_mei_edits` and `system_mei_edits` with overlap-conflict guarding
     (`--allow-overlap error|system|measure`), duplicate-xml:id check, and mixed-content-safe XML.
  3. Apply `zone_edits` (update/add/delete) and `facs_links` respecting exact MEI `<surface>`
     four-corner bounds (`ulx`, `uly`, `lrx`, `lry`).
  4. Stage the updated MEI in a temp file, run `@accid.ges` regeneration, deterministic gate,
     and (for assembled works) repository facsimile-topology & page-sequence checks BEFORE
     committing. Stage composed `validation/zone_overrides.json` (preserving `add` semantics
     across subsequent moves and removing deleted custom zones) and atomically commit both with
     rollback on failure so a failed gate or write NEVER corrupts the original MEI or overrides.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import json
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import regenerate_accid_ges  # noqa: E402
from ai_editorial_loop.dsl import MEI, MEI_NS, XML_ID  # noqa: E402
from ai_editorial_loop.gate import run_deterministic_gate  # noqa: E402
from ai_editorial_loop.locale_guard import ensure_c_locale  # noqa: E402
from ai_editorial_loop.review_3pane import (  # noqa: E402
    _indent_preserving_mixed,
    group_section_measure_slices,
)
from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config
from edition_pipeline.review_status import (  # noqa: E402
    classify_page_review,
    classify_work_review,
    compute_mei_review_targets,
)
from review_server import EDIT_KEYS, STORAGE_PREFIX, grade_and_note, has_review_activity, load_json, validate_bundle  # noqa: E402

VALID_XML_ID_RE = re.compile(r"^[A-Za-z_][\w.-]*$")
VALID_ZONE_ACTIONS = frozenset({"update", "add", "delete"})
PRIMARY_CANVAS_PREFIX = load_edition_config(ROOT).source.iiif_canvas_prefix
LEGACY_EXPORTED_SECTION_TAGS = frozenset({"measure", "scoreDef", "sb", "pb"})


@contextmanager
def _exclusive_file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class ReviewApplyError(ValueError):
    """Raised when a review export payload cannot be applied cleanly or safely."""


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _parse_mei_preserving_comments(path: Path) -> tuple[ET.Element, str]:
    raw_text = path.read_text(encoding="utf-8")
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    try:
        root = ET.fromstring(raw_text.encode("utf-8"), parser=parser)
    except ET.ParseError as exc:
        raise ReviewApplyError(f"Could not parse target MEI {path}: {exc}") from exc
    return root, raw_text


def _parse_section_fragment(fragment: str, label: str) -> list[ET.Element]:
    if not isinstance(fragment, str) or not fragment.strip():
        raise ReviewApplyError(f"{label}: empty MEI XML fragment")
    wrapped = f'<section xmlns="{MEI_NS}">{fragment}</section>'
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    try:
        sec = ET.fromstring(wrapped.encode("utf-8"), parser=parser)
    except ET.ParseError as exc:
        raise ReviewApplyError(f"{label}: malformed XML fragment ({exc})") from exc
    return list(sec)


def _select_target_surface(
    root: ET.Element,
    payload: dict[str, Any],
    *,
    surface_id_override: str | None = None,
    required: bool = False,
) -> ET.Element | None:
    """Resolve the target `<surface>` strictly without silent fallback on unmatched explicit IDs."""
    surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}

    explicit_sid = surface_id_override if surface_id_override is not None else (meta.get("surface_id") or "")
    if explicit_sid:
        matches = [s for s in surfaces if s.get(XML_ID) == explicit_sid]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ReviewApplyError(f"Multiple <surface> elements share xml:id={explicit_sid!r}")
        raise ReviewApplyError(f"Target <surface xml:id={explicit_sid!r}> not found in MEI")

    if not surfaces:
        if required:
            raise ReviewApplyError("Target MEI has no <surface> elements")
        return None
    if len(surfaces) == 1:
        return surfaces[0]

    # Multi-surface fallback: collect ALL evidence (including surface_index) and require a unique intersection.
    candidates: list[set[str]] = []
    surface_index = meta.get("surface_index")
    if isinstance(surface_index, int) and not isinstance(surface_index, bool):
        if 1 <= surface_index <= len(surfaces):
            sid_at_idx = surfaces[surface_index - 1].get(XML_ID, "")
            if sid_at_idx:
                candidates.append({sid_at_idx})
        else:
            raise ReviewApplyError(f"meta.surface_index={surface_index} out of range (1..{len(surfaces)})")
    bsb_stem = str(meta.get("physical_bsb_stem") or meta.get("bsb_stem") or "")
    if bsb_stem:
        stem_hits = {
            s.get(XML_ID, "")
            for s in surfaces
            if s.get(XML_ID)
            and (
                bsb_stem in ((s.find(f"{MEI}graphic").get("target", "") if s.find(f"{MEI}graphic") is not None else ""))
                or bsb_stem in (s.get("corresp") or "")
            )
        }
        if stem_hits:
            candidates.append(stem_hits)

    zone_edits = payload.get("zone_edits") if isinstance(payload.get("zone_edits"), dict) else {}
    facs_links = payload.get("facs_links") if isinstance(payload.get("facs_links"), dict) else {}
    ref_zids = {
        zid for zid, rec in zone_edits.items()
        if isinstance(rec, dict) and rec.get("action") in ("update", "delete")
    } | {str(v).removeprefix("#") for v in facs_links.values() if v}
    if ref_zids:
        z_hits = {
            s.get(XML_ID, "")
            for s in surfaces
            if s.get(XML_ID) and ({z.get(XML_ID, "") for z in s.findall(f"{MEI}zone")} & ref_zids)
        }
        if z_hits:
            candidates.append(z_hits)

    # Measure IDs referenced in measure_mei_edits or facs_links also pinpoint a surface via <pb>.
    meas_edits = payload.get("measure_mei_edits") if isinstance(payload.get("measure_mei_edits"), dict) else {}
    ref_mids = set(meas_edits.keys()) | set(facs_links.keys())
    if ref_mids:
        sec = root.find(f".//{MEI}section")
        if sec is not None:
            active_sid = ""
            m_surfs: set[str] = set()
            for ch in sec:
                if not isinstance(ch.tag, str):
                    continue
                tag = _local(ch.tag)
                if tag == "pb":
                    active_sid = (ch.get("facs") or "").removeprefix("#")
                elif tag == "measure" and ch.get(XML_ID) in ref_mids and active_sid:
                    m_surfs.add(active_sid)
            if m_surfs:
                candidates.append(m_surfs)

    if candidates:
        inter = set.intersection(*candidates)
        if len(inter) == 1:
            only_id = next(iter(inter))
            return next(s for s in surfaces if s.get(XML_ID) == only_id)
        if required:
            raise ReviewApplyError(
                f"Ambiguous or conflicting surface evidence on multi-page MEI (candidates={sorted(inter) or [sorted(c) for c in candidates]}); pass --surface-id explicitly."
            )
        return None

    if required:
        raise ReviewApplyError(
            "Cannot determine target <surface> on multi-page MEI; pass --surface-id explicitly."
        )
    return None


def _check_duplicate_xml_ids(root: ET.Element) -> list[str]:
    seen: set[str] = set()
    dups: list[str] = []
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        xid = el.get(XML_ID)
        if not xid:
            continue
        if xid in seen:
            dups.append(xid)
        else:
            seen.add(xid)
    return dups


def _validate_assembled_facsimile_rules(
    root: ET.Element,
    *,
    primary_canvas_prefix: str = PRIMARY_CANVAS_PREFIX,
) -> list[str]:
    """Enforce repository validation/rules.py primary-surface facsimile topology & page-sequence invariants."""
    errors: list[str] = []
    music = root.find(f"{MEI}music")
    if music is None:
        return errors
    all_surfaces = list(music.findall(f"{MEI}facsimile/{MEI}surface"))
    if not all_surfaces:
        return errors
    primary_surfaces = [
        s for s in all_surfaces
        if primary_canvas_prefix and (s.get("corresp") or "").startswith(primary_canvas_prefix)
    ]
    surfaces = primary_surfaces if primary_surfaces else all_surfaces

    surface_ids = [s.get(XML_ID, "") for s in surfaces]
    surface_id_set = set(surface_ids)
    zone_surface: dict[str, str] = {}
    for s in surfaces:
        sid = s.get(XML_ID, "")
        for z in s.findall(f"{MEI}zone"):
            if z.get("type") == "measure" and z.get(XML_ID):
                zone_surface[z.get(XML_ID, "")] = sid

    pagebreaks = [
        p for p in music.iter(f"{MEI}pb")
        if (p.get("facs") or "").removeprefix("#") in surface_id_set
    ]
    pb_surfs = [(p.get("facs") or "").removeprefix("#") for p in pagebreaks]
    if pb_surfs != surface_ids:
        errors.append(
            f"page_sequence: expected one <pb> per <surface> in order {surface_ids}, got {pb_surfs}"
        )

    active: str | None = None
    for el in music.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag == f"{MEI}pb":
            sid = (el.get("facs") or "").removeprefix("#")
            if sid in surface_id_set:
                active = sid
                expected_n = str(surface_ids.index(sid) + 1)
                if el.get("n") != expected_n:
                    errors.append(
                        f"page_number: <pb xml:id={el.get(XML_ID)!r}> has n={el.get('n')!r}, expected {expected_n!r}"
                    )
        elif el.tag == f"{MEI}measure":
            mid = el.get(XML_ID, "")
            facs = (el.get("facs") or "").split()
            if len(facs) != 1 or facs[0].removeprefix("#") not in zone_surface:
                errors.append(
                    f"measure_zone: <measure xml:id={mid!r}> must reference exactly one measure zone (got {facs!r})"
                )
            elif zone_surface[facs[0].removeprefix("#")] != active:
                errors.append(
                    f"measure_page: <measure xml:id={mid!r}> references zone on surface "
                    f"{zone_surface[facs[0].removeprefix('#')]!r}, active surface is {active!r}"
                )

    uses = Counter(
        tok.removeprefix("#")
        for m in music.iter(f"{MEI}measure")
        for tok in (m.get("facs") or "").split()
    )
    for s in surfaces:
        g = s.find(f"{MEI}graphic")
        raw_box = [s.get(k) for k in ("ulx", "uly", "lrx", "lry")]
        if None in raw_box and g is not None:
            raw_box = ["0", "0", g.get("width"), g.get("height")]
        try:
            left, top, right, bottom = (float(v) for v in raw_box)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            left = top = right = bottom = None
        for z in s.findall(f"{MEI}zone"):
            if z.get("type") != "measure":
                continue
            zid = z.get(XML_ID, "")
            cnt = uses[zid]
            if cnt == 0:
                errors.append(f"unused_measure_zone: zone {zid!r} is not referenced by any measure")
            elif cnt > 1:
                errors.append(f"shared_measure_zone: zone {zid!r} is referenced by {cnt} measures")
            if left is not None:
                try:
                    ulx, uly, lrx, lry = (float(z.get(k) or 0) for k in ("ulx", "uly", "lrx", "lry"))
                    if ulx < left or uly < top or lrx > right or lry > bottom or ulx >= lrx or uly >= lry:
                        errors.append(
                            f"zone_bounds: zone {zid!r} ({ulx:g},{uly:g},{lrx:g},{lry:g}) outside surface ({left:g},{top:g},{right:g},{bottom:g})"
                        )
                except ValueError:
                    errors.append(f"zone_bounds: zone {zid!r} has non-numeric coordinates")
    return errors


def _serialize_mei_preserving_mixed(root: ET.Element, original_text: str) -> str:
    ET.register_namespace("", MEI_NS)
    _indent_preserving_mixed(root, space="   ")
    pis = re.findall(r"<\?xml-model\s+.*?\?>", original_text, flags=re.S)
    if not pis:
        pis = [
            '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" type="application/xml" schematypens="http://relaxng.org/ns/structure/1.0"?>',
            '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" type="application/xml" schematypens="http://purl.oclc.org/dsdl/schematron"?>',
        ]
    body = ET.tostring(root, encoding="unicode")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + "\n".join(pis) + "\n" + body + "\n"


def _compose_zone_overrides_data(
    overrides_path: Path,
    *,
    bsb_stem: str,
    zone_edits: dict[str, dict[str, Any]],
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose new zone edits onto existing overrides relative to the immutable raw annotations."""
    if not bsb_stem and zone_edits:
        raise ReviewApplyError("Cannot persist zone overrides without physical BSB stem (pass --bsb-stem)")
    if data is None and overrides_path.is_file():
        raw_loaded = json.loads(overrides_path.read_text(encoding="utf-8"))
        if not isinstance(raw_loaded, dict):
            raise ReviewApplyError(f"Invalid zone overrides JSON: {overrides_path}")
        if "pages" in raw_loaded:
            data = raw_loaded
        else:
            # Normalize legacy flat stem -> {zone_id: ...} file accepted by Stage 0 into wrapped format
            # without hiding or losing existing per-page entries.
            promoted_pages = {
                str(k): dict(v)
                for k, v in raw_loaded.items()
                if k != "format_version" and isinstance(v, dict)
            }
            data = {"format_version": 1, "pages": promoted_pages}
    elif data is None:
        data = {"format_version": 1, "pages": {}}

    pages = data.setdefault("pages", {})
    if not isinstance(pages, dict):
        raise ReviewApplyError(f"Invalid pages map in {overrides_path}")
    page_map = pages.setdefault(bsb_stem, {}) if bsb_stem else {}
    if not isinstance(page_map, dict):
        raise ReviewApplyError(f"Invalid page entry for {bsb_stem} in {overrides_path}")

    # Update only edited entries so notes and merge directives on other zones survive.
    for zid, rec in zone_edits.items():
        new_action = rec.get("action", "update")
        prev = page_map.get(zid)
        prev_action = prev.get("action") if isinstance(prev, dict) else None

        if new_action == "delete":
            if prev_action == "add":
                # Custom zone never existed in raw annotations: simply drop the override.
                page_map.pop(zid, None)
            else:
                page_map[zid] = {"action": "delete"}
        else:
            # Moving/updating a previously added custom zone MUST keep action="add"
            # so Stage 0 recreates it on rebuild from raw annotations.
            effective_action = "add" if (new_action == "add" or prev_action == "add") else "update"
            page_map[zid] = {
                "action": effective_action,
                "ulx": int(rec["ulx"]),
                "uly": int(rec["uly"]),
                "lrx": int(rec["lrx"]),
                "lry": int(rec["lry"]),
            }

    return data


def _extract_surface_bounds(surf: ET.Element) -> tuple[int, int, int, int]:
    g_el = surf.find(f"{MEI}graphic")
    gw = int(round(float(g_el.get("width") or 0))) if g_el is not None else 0
    gh = int(round(float(g_el.get("height") or 0))) if g_el is not None else 0
    if all(surf.get(k) is not None for k in ("ulx", "uly", "lrx", "lry")):
        return (
            int(round(float(surf.get("ulx") or 0))),
            int(round(float(surf.get("uly") or 0))),
            int(round(float(surf.get("lrx") or 0))),
            int(round(float(surf.get("lry") or 0))),
        )
    return (
        0,
        0,
        int(round(float(surf.get("lrx") or gw or 0))),
        int(round(float(surf.get("lry") or gh or 0))),
    )


def _validate_apply_options(payload: Any, allow_overlap: str) -> None:
    if allow_overlap not in ("error", "system", "measure"):
        raise ReviewApplyError(f"Invalid allow_overlap={allow_overlap!r}; expected error|system|measure")
    if not isinstance(payload, dict):
        raise ReviewApplyError("Review export payload must be a JSON object")


def _apply_page_edits(
    *,
    mei_in: Path,
    work_root: ET.Element,
    payload: dict[str, Any],
    allow_overlap: str,
    surface_id: str | None,
    clamp_zones: bool,
    scope_to_surface: bool = False,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Apply a page to a private XML tree and return counts and normalized zone edits."""
    sec = work_root.find(f".//{MEI}section")
    if sec is None:
        raise ReviewApplyError(f"Target MEI has no <section>: {mei_in}")

    sys_edits_raw = payload.get("system_mei_edits") or {}
    meas_edits_raw = payload.get("measure_mei_edits") or {}
    zone_edits_raw = payload.get("zone_edits") or {}
    facs_links_raw = payload.get("facs_links") or {}

    if not isinstance(sys_edits_raw, dict) or not isinstance(meas_edits_raw, dict):
        raise ReviewApplyError("system_mei_edits and measure_mei_edits must be JSON objects")
    if not isinstance(zone_edits_raw, dict) or not isinstance(facs_links_raw, dict):
        raise ReviewApplyError("zone_edits and facs_links must be JSON objects")

    surfaces = work_root.findall(f".//{MEI}facsimile/{MEI}surface")
    needs_surface = bool(zone_edits_raw or facs_links_raw or ((scope_to_surface or sys_edits_raw) and len(surfaces) > 1))
    target_surf = _select_target_surface(
        work_root,
        payload,
        surface_id_override=surface_id,
        required=needs_surface,
    )
    target_surface_id = target_surf.get(XML_ID, "") if target_surf is not None else None

    # 1. Partition <section> via shared lossless helper scoped to target_surface_id on multi-page works.
    measure_slices, sys_measure_lists = group_section_measure_slices(
        sec,
        surface_id=(target_surface_id if len(surfaces) > 1 else None),
    )
    if scope_to_surface and len(surfaces) > 1:
        page_measures = {mid for system in sys_measure_lists for mid in system}
        outside = (meas_edits_raw.keys() | facs_links_raw.keys()) - page_measures
        if outside:
            raise ReviewApplyError(f"Measure edits outside the target surface: {sorted(outside)}")

    sys_edits: dict[int, str] = {}
    sys_edit_keys: dict[int, str] = {}
    for sk, sv in sys_edits_raw.items():
        try:
            sn = int(sk)
        except ValueError as exc:
            raise ReviewApplyError(f"Invalid system key in system_mei_edits: {sk!r}") from exc
        sys_edits[sn] = sv
        sys_edit_keys[sn] = sk

    meas_edits: dict[str, str] = dict(meas_edits_raw)

    overlaps: list[tuple[int, list[str]]] = []
    for sn in sorted(sys_edits):
        if sn < 1 or sn > len(sys_measure_lists):
            raise ReviewApplyError(
                f"System {sn} in system_mei_edits out of range (target page has {len(sys_measure_lists)} system(s))"
            )
        sys_mids = set(sys_measure_lists[sn - 1])
        hit_bars = sorted(sys_mids & set(meas_edits))
        if hit_bars:
            overlaps.append((sn, hit_bars))

    if overlaps:
        if allow_overlap == "error":
            desc = "; ".join(f"System {sn} overlaps measures {bars}" for sn, bars in overlaps)
            raise ReviewApplyError(
                f"Overlapping system_mei_edits and measure_mei_edits ({desc}). "
                "Reconcile in the workbench or pass --allow-overlap system|measure."
            )
        if allow_overlap == "system":
            for _, bars in overlaps:
                for mid in bars:
                    meas_edits.pop(mid, None)
        elif allow_overlap == "measure":
            for sn, _ in overlaps:
                sys_edits.pop(sn, None)

    # 2. Prepare all XML replacements as non-overlapping (start, end, new_nodes) spans.
    replacements: list[tuple[int, int, list[ET.Element], str]] = []

    for sn, xml_text in sorted(sys_edits.items()):
        mids = sys_measure_lists[sn - 1]
        if not mids:
            raise ReviewApplyError(f"System {sn} has no measures in {mei_in}")
        start_idx = measure_slices[mids[0]][0]
        end_idx = measure_slices[mids[-1]][1]
        new_nodes = _parse_section_fragment(xml_text, f"system_mei_edits[{sn}]")
        if not any(isinstance(n.tag, str) and _local(n.tag) == "measure" for n in new_nodes):
            raise ReviewApplyError(f"system_mei_edits[{sn}] must contain at least one <measure>")
        replacements.append((start_idx, end_idx, new_nodes, f"system:{sys_edit_keys[sn]}"))

    for mid, xml_text in sorted(meas_edits.items()):
        if mid not in measure_slices:
            raise ReviewApplyError(f"measure_mei_edits[{mid!r}]: measure xml:id not found in {mei_in}")
        start_idx, end_idx = measure_slices[mid]
        new_nodes = _parse_section_fragment(xml_text, f"measure_mei_edits[{mid}]")
        if not any(isinstance(n.tag, str) and _local(n.tag) == "measure" for n in new_nodes):
            raise ReviewApplyError(f"measure_mei_edits[{mid}] must contain at least one <measure>")
        replacements.append((start_idx, end_idx, new_nodes, f"measure:{mid}"))

    replacements.sort(key=lambda r: r[0], reverse=True)
    for i in range(len(replacements) - 1):
        later_start = replacements[i][0]
        earlier_end = replacements[i + 1][1]
        if earlier_end > later_start:
            raise ReviewApplyError(
                f"Overlapping XML replacement spans: {replacements[i + 1][3]} and {replacements[i][3]}"
            )

    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    legacy_version = int(meta.get("workbench_version") or 2) < 3
    legacy_targets = payload.get("legacy_mei_edit_targets", {})
    if not isinstance(legacy_targets, dict) or any(
        kind not in {"systems", "measures"} or not isinstance(ids, list)
        or not all(isinstance(target_id, str) for target_id in ids)
        for kind, ids in legacy_targets.items()
    ):
        raise ReviewApplyError("legacy_mei_edit_targets must contain arrays of target IDs")

    def _preserve_legacy_intervening_nodes(
        orig_slice: list[ET.Element],
        new_nodes: list[ET.Element],
        target_kind: str,
        target_id: str,
    ) -> list[ET.Element]:
        """For legacy v2 exports (which omitted intervening non-measure section nodes like <annot>),
        preserve any untouched intervening section children before their original following <measure>.
        """
        if not legacy_version and target_id not in legacy_targets.get(target_kind + "s", []):
            return new_nodes
        new_ids = {el.get(XML_ID) for el in new_nodes if el.get(XML_ID)}
        new_comments = Counter(node.text for node in new_nodes if node.tag is ET.Comment)
        # Map each measure_id in orig_slice -> unexported non-measure nodes preceding it.
        preserved_before: dict[str, list[ET.Element]] = {}
        pending_extra: list[ET.Element] = []
        for node in orig_slice:
            if node.tag is ET.Comment:
                if new_comments[node.text]:
                    new_comments[node.text] -= 1
                else:
                    pending_extra.append(copy.deepcopy(node))
                continue
            if not isinstance(node.tag, str):
                continue
            tag = _local(node.tag)
            if tag == "measure":
                mid = node.get(XML_ID, "")
                if mid and pending_extra:
                    preserved_before[mid] = pending_extra
                pending_extra = []
            elif tag not in LEGACY_EXPORTED_SECTION_TAGS:
                nid = node.get(XML_ID)
                if not nid or nid not in new_ids:
                    pending_extra.append(copy.deepcopy(node))
        if not preserved_before:
            return new_nodes
        merged: list[ET.Element] = []
        for node in new_nodes:
            if isinstance(node.tag, str) and _local(node.tag) == "measure":
                mid = node.get(XML_ID, "")
                if mid in preserved_before:
                    merged.extend(preserved_before.pop(mid))
            merged.append(node)
        for leftover in preserved_before.values():
            merged.extend(leftover)
        return merged

    sec_children = list(sec)
    for start_idx, end_idx, new_nodes, label in replacements:
        target_kind, target_id = label.split(":", 1)
        final_nodes = _preserve_legacy_intervening_nodes(
            sec_children[start_idx:end_idx], new_nodes, target_kind, target_id
        )
        sec_children[start_idx:end_idx] = final_nodes
    sec[:] = sec_children

    # 3. Apply facsimile zone edits & <measure @facs> updates on target_surf.
    zones_updated = 0
    zones_added = 0
    zones_deleted = 0
    facs_updated = 0
    stale_facs_cleared: list[str] = []
    normalized_zone_edits: dict[str, dict[str, Any]] = {}

    if zone_edits_raw or facs_links_raw:
        if target_surf is None:
            raise ReviewApplyError(
                f"Could not uniquely locate target <surface> in {mei_in}; pass --surface-id explicitly."
            )
        min_x, min_y, max_x, max_y = _extract_surface_bounds(target_surf)
        has_surf_bounds = max_x > min_x and max_y > min_y
        existing_zones: dict[str, ET.Element] = {
            z.get(XML_ID, ""): z for z in target_surf.findall(f"{MEI}zone") if z.get(XML_ID)
        }
        deleted_zone_ids: set[str] = set()

        for zid, rec in zone_edits_raw.items():
            if not isinstance(zid, str) or not VALID_XML_ID_RE.match(zid):
                raise ReviewApplyError(f"zone_edits contains invalid xml:id: {zid!r}")
            if not isinstance(rec, dict):
                raise ReviewApplyError(f"zone_edits[{zid!r}] must be an object")
            action = str(rec.get("action") or "update")
            if action not in VALID_ZONE_ACTIONS:
                raise ReviewApplyError(f"zone_edits[{zid!r}].action={action!r} is invalid")

            if action == "delete":
                if zid not in existing_zones:
                    raise ReviewApplyError(f"zone_edits[{zid!r}]: cannot delete unknown zone")
                target_surf.remove(existing_zones.pop(zid))
                deleted_zone_ids.add(zid)
                normalized_zone_edits[zid] = {"action": "delete"}
                zones_deleted += 1
                continue

            raw_coords = [rec.get(k) for k in ("ulx", "uly", "lrx", "lry")]
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in raw_coords):
                raise ReviewApplyError(f"zone_edits[{zid!r}] requires numeric ulx/uly/lrx/lry")
            ulx, uly, lrx, lry = (int(round(float(v))) for v in raw_coords)  # type: ignore[arg-type]

            if clamp_zones and has_surf_bounds:
                ulx = max(min_x, min(max_x - 1, ulx))
                uly = max(min_y, min(max_y - 1, uly))
                lrx = max(ulx + 1, min(max_x, lrx))
                lry = max(uly + 1, min(max_y, lry))

            if ulx >= lrx or uly >= lry or (not has_surf_bounds and (ulx < 0 or uly < 0)):
                raise ReviewApplyError(f"zone_edits[{zid!r}] has invalid bounds ({ulx},{uly},{lrx},{lry})")
            if has_surf_bounds and (ulx < min_x or uly < min_y or lrx > max_x or lry > max_y):
                raise ReviewApplyError(
                    f"zone_edits[{zid!r}] ({ulx},{uly},{lrx},{lry}) exceeds surface ({min_x},{min_y},{max_x},{max_y}); pass --clamp-zones to clamp"
                )

            normalized_zone_edits[zid] = {
                "action": action,
                "ulx": ulx,
                "uly": uly,
                "lrx": lrx,
                "lry": lry,
            }
            if action == "update":
                if zid not in existing_zones:
                    raise ReviewApplyError(f"zone_edits[{zid!r}]: unknown zone for update")
                z_el = existing_zones[zid]
                z_el.set("ulx", str(ulx))
                z_el.set("uly", str(uly))
                z_el.set("lrx", str(lrx))
                z_el.set("lry", str(lry))
                zones_updated += 1
            elif action == "add":
                if zid in existing_zones:
                    raise ReviewApplyError(f"zone_edits[{zid!r}]: zone already exists for add")
                z_el = ET.SubElement(
                    target_surf,
                    f"{MEI}zone",
                    {
                        XML_ID: zid,
                        "type": "measure",
                        "ulx": str(ulx),
                        "uly": str(uly),
                        "lrx": str(lrx),
                        "lry": str(lry),
                    },
                )
                existing_zones[zid] = z_el
                zones_added += 1

        all_measures = {
            m.get(XML_ID, ""): m for m in work_root.findall(f".//{MEI}measure") if m.get(XML_ID)
        }
        for mid, raw_zid in facs_links_raw.items():
            if mid not in all_measures:
                raise ReviewApplyError(f"facs_links[{mid!r}]: measure not found in {mei_in}")
            if not isinstance(raw_zid, str):
                raise ReviewApplyError(f"facs_links[{mid!r}] must be a string")
            zid = raw_zid.removeprefix("#")
            m_el = all_measures[mid]
            if not zid:
                if "facs" in m_el.attrib:
                    del m_el.attrib["facs"]
                    facs_updated += 1
            else:
                if zid not in existing_zones:
                    raise ReviewApplyError(f"facs_links[{mid!r}]: target zone {zid!r} does not exist on surface")
                new_val = f"#{zid}"
                if m_el.get("facs") != new_val:
                    m_el.set("facs", new_val)
                    facs_updated += 1

        if deleted_zone_ids:
            for mid, m_el in all_measures.items():
                cur_facs = (m_el.get("facs") or "").split()
                if not cur_facs:
                    continue
                kept = [tok for tok in cur_facs if tok.removeprefix("#") not in deleted_zone_ids]
                if len(kept) != len(cur_facs):
                    if kept:
                        m_el.set("facs", " ".join(kept))
                    else:
                        m_el.attrib.pop("facs", None)
                    stale_facs_cleared.append(mid)

    # 4. Verify no duplicate xml:ids were introduced before staging anything to disk.
    dup_ids = _check_duplicate_xml_ids(work_root)
    if dup_ids:
        raise ReviewApplyError(f"Duplicate xml:id(s) introduced after applying review edits: {dup_ids[:10]}")

    return {
        "target_surface_id": target_surface_id,
        "system_mei_edits_applied": len(sys_edits),
        "measure_mei_edits_applied": len(meas_edits),
        "zones_updated": zones_updated,
        "zones_added": zones_added,
        "zones_deleted": zones_deleted,
        "facs_links_updated": facs_updated,
        "stale_facs_cleared": stale_facs_cleared,
    }, normalized_zone_edits


def _commit_review_files(
    staged_mei: Path, mei_out: Path, staged_overrides: Path | None, overrides_path: Path | None,
) -> None:
    """Replace the staged files, restoring the MEI if the overrides write fails."""
    original_exists = mei_out.exists()
    if original_exists:
        staged_mei.chmod(mei_out.stat().st_mode)
    if staged_overrides is None or overrides_path is None:
        staged_mei.replace(mei_out)
        return
    if overrides_path.exists():
        staged_overrides.chmod(overrides_path.stat().st_mode)
    backup_dir = Path(tempfile.mkdtemp(prefix=".review-backup-", dir=mei_out.parent))
    backup = backup_dir / mei_out.name
    keep_backup = False
    try:
        if original_exists:
            shutil.copy2(mei_out, backup)
        staged_mei.replace(mei_out)
        try:
            staged_overrides.replace(overrides_path)
        except BaseException:
            try:
                if original_exists:
                    backup.replace(mei_out)
                else:
                    mei_out.unlink()
            except OSError as exc:
                keep_backup = original_exists
                recovery = f" Original MEI retained at {backup}." if keep_backup else ""
                raise ReviewApplyError(f"Could not roll back {mei_out}: {exc}.{recovery}") from exc
            raise
    finally:
        if not keep_backup:
            shutil.rmtree(backup_dir, ignore_errors=True)


def apply_review_export(
    *,
    mei_in: Path,
    payload: dict[str, Any],
    mei_out: Path | None = None,
    allow_overlap: str = "error",
    surface_id: str | None = None,
    clamp_zones: bool = False,
    regen_accid_ges: bool = True,
    run_gate: bool = True,
    page_mode: bool | None = None,
    zone_overrides_path: Path | None = None,
    bsb_stem_override: str | None = None,
    position_gate: bool = False,
    position_scan: Path | None = None,
    position_holds_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Stage a single-page review, validate it, and commit its MEI and optional zone overrides."""
    _validate_apply_options(payload, allow_overlap)
    work_root, original_text = _parse_mei_preserving_comments(mei_in)
    before_root = ET.fromstring(original_text.encode("utf-8")) if (position_gate or position_scan is not None) else None
    page_result, normalized_zone_edits = _apply_page_edits(
        mei_in=mei_in, work_root=work_root, payload=payload, allow_overlap=allow_overlap,
        surface_id=surface_id, clamp_zones=clamp_zones,
    )
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    out_path = Path(mei_out or mei_in).resolve()
    serialized = _serialize_mei_preserving_mixed(work_root, original_text)

    overrides_stem = ""
    overrides_summary = None
    if zone_overrides_path is not None and (normalized_zone_edits or dry_run):
        overrides_stem = bsb_stem_override or str(meta.get("physical_bsb_stem") or meta.get("bsb_stem") or "")
        if not overrides_stem and normalized_zone_edits:
            raise ReviewApplyError("Cannot persist zone overrides without physical BSB stem (pass --bsb-stem)")
        # Pre-validate readable overrides JSON early (re-read under exclusive lock at commit time!).
        overrides_preview = _compose_zone_overrides_data(
            zone_overrides_path,
            bsb_stem=overrides_stem,
            zone_edits=normalized_zone_edits,
        )
        if dry_run:
            overrides_summary = {
                "overrides_path": str(zone_overrides_path),
                "bsb_stem": overrides_stem,
                "entries": len(overrides_preview["pages"].get(overrides_stem, {})),
            }

    def _infer_is_page_mode() -> bool:
        if page_mode is not None:
            return page_mode
        if len(work_root.findall(f".//{MEI}facsimile/{MEI}surface")) > 1:
            return False
        if work_root.find(f".//{MEI}mdiv[@decls]") is not None:
            return False
        if mei_in.name.endswith("_corr.mei"):
            return False
        return True

    tmp_mei: Path | None = None
    tmp_ov: Path | None = None
    committed = False
    staging_dir = None
    try:
        if dry_run:
            staging_dir = tempfile.TemporaryDirectory(prefix="review-apply-")
        else:
            out_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8",
            dir=staging_dir.name if staging_dir else out_path.parent, suffix=".mei.tmp", delete=False
        ) as f_mei:
            f_mei.write(serialized)
            tmp_mei = Path(f_mei.name)

        accid_report = None
        if regen_accid_ges:
            accid_report = regenerate_accid_ges.write_work({"key": out_path.stem, "file": str(tmp_mei)})

        is_page = _infer_is_page_mode()
        gate_report = None
        facs_rule_errors: list[str] = []
        if run_gate:
            gate_options = {"schematron_cache_dir": None} if dry_run else {}
            gate_report = run_deterministic_gate(tmp_mei, page_mode=is_page, **gate_options)
            if not is_page:
                staged_root = ET.parse(tmp_mei).getroot()
                facs_rule_errors = _validate_assembled_facsimile_rules(
                    staged_root, primary_canvas_prefix=load_edition_config(edition_root_for(mei_in)).source.iiif_canvas_prefix,
                )

        gate_ok = True
        if run_gate:
            gate_ok = bool(gate_report and gate_report["passed"] and not facs_rule_errors)

        position_gate_report: dict[str, Any] | None = None
        if position_gate or position_scan is not None:
            from ai_editorial_loop import notehead_geometry as ng

            # Use the resolved target surface from _apply_page_edits (honoring --surface-id, meta.surface_id, bsb_stem)
            resolved_surf_id = str(page_result.get("surface_id") or "")
            surfaces_before = before_root.findall(f".//{MEI}facsimile/{MEI}surface") if before_root is not None else []
            surf_idx = next(
                (i for i, s in enumerate(surfaces_before, start=1) if resolved_surf_id and s.get(XML_ID) == resolved_surf_id),
                int(meta.get("surface_index") or 1),
            )
            page = ng.load_page_for_mei(before_root, scan_path=position_scan, surface_index=surf_idx)
            if page is None:
                raise ReviewApplyError(
                    f"position_gate enabled for {mei_in}, but scan/zones could not be resolved for surface {surf_idx}."
                )
            judgment = ng.judge_edit(before_root, work_root, page)
            held_details = [d for d in judgment.details if d.get("status") != "accept"]
            if held_details:
                holds_file = Path(position_holds_path) if position_holds_path is not None else (out_path.parent / "position_holds.json")
                if not dry_run:
                    ng.append_position_holds(
                        holds_file,
                        [
                            {
                                "source": "workbench",
                                "mei_in": str(mei_in),
                                "mei_out": str(out_path),
                                "measure_id": str(d.get("measure_id") or ""),
                                "measure_n": str(d.get("measure_n") or ""),
                                "system": d.get("system"),
                                "reason": judgment.reason,
                                "ops": [],
                                "optical_details": d,
                            }
                            for d in held_details
                        ],
                    )
                gate_ok = False
                position_gate_report = {
                    "enabled": True,
                    "decision": "hold",
                    "reason": judgment.reason,
                    "held_measure_ids": sorted(str(d.get("measure_id") or "") for d in held_details),
                    "holds_file": str(holds_file),
                    "details": judgment.details,
                }
            else:
                position_gate_report = {
                    "enabled": True,
                    "decision": "accept",
                    "reason": judgment.reason,
                    "changed_measure_ids": judgment.changed_measure_ids,
                    "held_measure_ids": [],
                    "holds_file": None,
                    "details": judgment.details,
                }

        if gate_ok and not dry_run:
            if zone_overrides_path is not None and normalized_zone_edits:
                lock_path = zone_overrides_path.parent / f".{zone_overrides_path.name}.lock"
                with _exclusive_file_lock(lock_path):
                    overrides_data = _compose_zone_overrides_data(
                        zone_overrides_path,
                        bsb_stem=overrides_stem,
                        zone_edits=normalized_zone_edits,
                    )
                    zone_overrides_path.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(
                        mode="w", encoding="utf-8", dir=zone_overrides_path.parent, suffix=".json.tmp", delete=False
                    ) as f_ov:
                        f_ov.write(json.dumps(overrides_data, indent=2, ensure_ascii=False) + "\n")
                        tmp_ov = Path(f_ov.name)

                    _commit_review_files(tmp_mei, out_path, tmp_ov, zone_overrides_path)
                    overrides_summary = {
                        "overrides_path": str(zone_overrides_path),
                        "bsb_stem": overrides_stem,
                        "entries": len(overrides_data["pages"].get(overrides_stem, {})),
                    }
            else:
                _commit_review_files(tmp_mei, out_path, None, None)
            committed = True
    finally:
        for p in (tmp_mei, tmp_ov):
            if p is not None and p.exists():
                p.unlink()
        if staging_dir is not None:
            staging_dir.cleanup()

    return {
        "mei_in": str(mei_in),
        "mei_out": str(out_path),
        "committed": committed,
        "dry_run": dry_run,
        **page_result,
        "accid_ges": accid_report,
        "gate_passed": (gate_ok if run_gate else None),
        "gate_blocking_errors": (
            (gate_report["blocking_error_count"] + len(facs_rule_errors))
            if gate_report is not None
            else None
        ),
        "gate_warnings": gate_report["warning_count"] if gate_report is not None else None,
        "facsimile_rule_errors": facs_rule_errors,
        "zone_overrides": overrides_summary,
        **({"position_gate": position_gate_report} if position_gate_report is not None else {}),
    }


BUNDLE_PAGE_GROUPS = (
    "pages_with_edits", "pages_with_issues_no_edits", "pages_clean_pass", "pages_in_progress",
)
APPLIED_COUNTS = (
    "system_mei_edits_applied", "measure_mei_edits_applied", "zones_updated",
    "zones_added", "zones_deleted", "facs_links_updated",
)


def _read_bundle_json(path: Path) -> Any:
    try:
        return load_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ReviewApplyError(f"Could not load {path}: {exc}") from exc


def _path_under_root(root: Path, value: str | Path) -> Path:
    path = (root / value).resolve()
    if not path.is_relative_to(root):
        raise ReviewApplyError(f"Path outside the review root {root}: {value}")
    return path


def _resolve_bundle_work(
    root: Path, work_paths: list[tuple[dict[str, Any], Path]], storage_key: str, meta: dict[str, Any],
) -> tuple[dict[str, Any], Path]:
    explicit = meta.get("edited_mei_rel")
    if explicit and not isinstance(explicit, str):
        raise ReviewApplyError(f"{storage_key}: meta.edited_mei_rel must be a path string")
    target = _path_under_root(root, explicit) if explicit else None
    matches = [(work, path) for work, path in work_paths if path == target]
    if len(matches) == 1:
        return matches[0]
    if target is not None and not matches:
        raise ReviewApplyError(f"{storage_key}: target MEI is absent from the manifest: {explicit}")

    segments = storage_key.removeprefix(STORAGE_PREFIX).split(":")
    unit_id = meta.get("unit_id") or (segments[1] if len(segments) == 3 else "")
    review_id = meta.get("review_id") or segments[-1]
    candidates = matches if target is not None else work_paths
    if unit_id:
        matches = [(w, p) for w, p in candidates if unit_id in (w["key"], p.stem)]
        if len(matches) == 1:
            return matches[0]
        if matches:
            candidates = matches
    if isinstance(review_id, str) and review_id:
        matches = [
            (w, p) for w, p in candidates
            if re.fullmatch(rf"review_{re.escape(w['key'])}_p\d+_\d+", review_id)
            or any(r.get("review_id") == review_id for r in (w.get("page_reviews") or {}).values())
        ]
        if len(matches) == 1:
            return matches[0]
    raise ReviewApplyError(f"{storage_key}: cannot resolve a unique manifest work from the review metadata")


def _page_number(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _page_by_surface_index(pages: list[dict[str, Any]], index: int) -> dict[str, Any] | None:
    for cand in pages:
        if int(cand.get("surface_index") or 0) == index:
            return cand
    if 1 <= index <= len(pages):
        return pages[index - 1]
    return None


def _resolve_live_page(
    pages: list[dict[str, Any]],
    *,
    surface_index: Any = None,
    surface_id: Any = None,
    bsb_stem: Any = None,
    printed_page: Any = None,
    review_id: Any = None,
    mei_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve a live MEI surface from every supplied identifier; conflict is an error."""
    resolved: list[tuple[str, dict[str, Any]]] = []
    index = _page_number(surface_index)
    if index is not None:
        page = _page_by_surface_index(pages, index)
        if page is not None:
            resolved.append(("surface_index", page))
    if surface_id:
        page = next((cand for cand in pages if str(cand.get("surface_id") or "") == str(surface_id)), None)
        if page is not None:
            resolved.append(("surface_id", page))
    stem = str(bsb_stem or "")
    if stem:
        page = next((cand for cand in pages if str(cand.get("bsb_stem") or "") == stem), None)
        if page is not None:
            resolved.append(("bsb_stem", page))
    printed = _page_number(printed_page)
    if printed is not None:
        page = next((cand for cand in pages if _page_number(cand.get("printed_page")) == printed), None)
        if page is not None:
            resolved.append(("printed_page", page))
    if isinstance(review_id, str) and review_id:
        match = re.search(r"_p(\d+)(?:_(\d+))?$", review_id)
        if match:
            page = _page_by_surface_index(pages, int(match.group(1)))
            if page is not None:
                resolved.append(("review_id", page))
            if match.group(2):
                page = next((cand for cand in pages
                             if str(cand.get("bsb_stem") or "").endswith(f"_{match.group(2)}")), None)
                if page is not None:
                    resolved.append(("review_id_stem", page))
    if not resolved:
        where = f"{mei_path}: " if mei_path is not None else ""
        raise ReviewApplyError(f"{where}no live MEI surface matches the supplied page identifiers")
    first_label, first_page = resolved[0]
    for label, page in resolved[1:]:
        if int(page.get("surface_index") or 0) != int(first_page.get("surface_index") or 0):
            where = f"{mei_path}: " if mei_path is not None else ""
            raise ReviewApplyError(
                f"{where}{first_label} and {label} identify different live MEI surfaces"
            )
    return first_page


def _live_page_targets(
    mei_path: Path,
    surface_index: Any = None,
    surface_id: Any = None,
    cache: dict[Path, dict[str, Any]] | None = None,
    *,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not mei_path.is_file():
        return {}
    try:
        if cache is not None and mei_path in cache:
            targets = cache[mei_path]
        else:
            targets = compute_mei_review_targets(mei_path)
            if cache is not None:
                cache[mei_path] = targets
    except (OSError, ValueError, ET.ParseError) as exc:
        raise ReviewApplyError(f"{mei_path}: could not compute live MEI review targets: {exc}") from exc
    pages = targets.get("pages") or []
    meta = meta if isinstance(meta, dict) else {}
    page = _resolve_live_page(
        pages,
        surface_index=surface_index if surface_index is not None else meta.get("surface_index"),
        surface_id=surface_id if surface_id is not None else meta.get("surface_id"),
        bsb_stem=meta.get("physical_bsb_stem") or meta.get("bsb_stem"),
        printed_page=meta.get("printed_page"),
        review_id=meta.get("review_id"),
        mei_path=mei_path,
    )
    return {
        "mei_sha256": targets.get("mei_sha256"),
        "music_sha256": targets.get("music_sha256"),
        "measure_target_hashes": page.get("measure_target_hashes") or {},
        "system_target_hashes": page.get("system_target_hashes") or {},
        "total_bars": page.get("total_bars"),
        "total_systems": page.get("total_systems"),
        "surface_id": page.get("surface_id"),
        "surface_index": page.get("surface_index"),
        "targets": targets,
        "page": page,
    }


def _classify_bundle_entry(
    key: str,
    entry: dict[str, Any],
    work_key: str,
    mei_rel: str,
    mei_path: Path | None = None,
    cache: dict[Path, dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any]]:
    meta = entry["meta"]
    counts = entry.get("summary") if isinstance(entry.get("summary"), dict) else {}
    live = (
        _live_page_targets(mei_path, cache=cache, meta=meta)
        if mei_path is not None and mei_path.is_file()
        else {}
    )
    if live:
        total_systems = int(live.get("total_systems") or 0)
        total_bars = int(live.get("total_bars") or 0)
    else:
        total_systems = _page_number(meta.get("total_systems", counts.get("total_systems"))) or 0
        total_bars = _page_number(meta.get("total_bars", counts.get("total"))) or 0
    classified = classify_page_review(
        total_bars=total_bars,
        total_systems=total_systems,
        grades=entry.get("grades") if isinstance(entry.get("grades"), dict) else {},
        system_grades=entry.get("system_grades") if isinstance(entry.get("system_grades"), dict) else {},
        measure_mei_edits=entry.get("measure_mei_edits") if isinstance(entry.get("measure_mei_edits"), dict) else {},
        system_mei_edits=entry.get("system_mei_edits") if isinstance(entry.get("system_mei_edits"), dict) else {},
        zone_edits=entry.get("zone_edits") if isinstance(entry.get("zone_edits"), dict) else {},
        facs_links=entry.get("facs_links") if isinstance(entry.get("facs_links"), dict) else {},
        measure_target_hashes=live.get("measure_target_hashes") or meta.get("measure_target_hashes") or {},
        system_target_hashes=live.get("system_target_hashes") or meta.get("system_target_hashes") or {},
        mei_sha256=live.get("mei_sha256") or meta.get("mei_sha256"),
        bundle_mei_sha256=meta.get("mei_sha256"),
    )
    issues = list(classified.get("issues") or [])
    mei_edits = sum(len(entry.get(key, {})) for key in EDIT_KEYS[:2])
    zone_edits = len(entry.get("zone_edits", {}))
    facs_links = len(entry.get("facs_links", {}))
    systems_graded = classified["systems_graded"]
    systems_passed = classified["systems_passed"]
    bars_graded = classified["bars_graded"]
    bars_passed = classified["bars_passed"]
    if mei_edits or zone_edits or facs_links:
        group = "pages_with_edits"
    elif issues or classified.get("unresolved_notes"):
        group = "pages_with_issues_no_edits"
    elif classified.get("has_stale_targets") or classified.get("bulk_only_unverified"):
        group = "pages_in_progress"
    elif classified.get("acceptance_state") in {
        "system_reviewed", "bar_reviewed", "editorially_approved", "release_approved",
    }:
        group = "pages_clean_pass"
    else:
        group = "pages_in_progress"
    return group, {
        "storage_key": key, "work_key": work_key, "mei_rel": mei_rel,
        "bsb_stem": meta.get("bsb_stem"), "physical_bsb_stem": meta.get("physical_bsb_stem"),
        "printed_page": meta.get("printed_page"), "review_id": meta.get("review_id"),
        "surface_id": meta.get("surface_id"), "surface_index": meta.get("surface_index"),
        "saved_utc": entry.get("saved_utc"), "total_systems": total_systems, "total_bars": total_bars,
        "systems_graded": systems_graded, "systems_passed": systems_passed,
        "bars_graded": bars_graded, "bars_passed": bars_passed,
        "mei_edits": mei_edits, "zone_edits": zone_edits, "facs_links": facs_links, "issues": issues,
        "acceptance_state": classified["acceptance_state"],
        "review_tier": classified["review_tier"],
        "bars_passed_manual": classified["bars_passed_manual"],
        "bars_passed_bulk": classified["bars_passed_bulk"],
        "stale_bars": classified["stale_bars"],
        "stale_systems": classified["stale_systems"],
        "unresolved_notes": classified["unresolved_notes"],
        "seconds_total": classified["seconds_total"],
        "changed_since_review": classified["changed_since_review"],
        "bulk_only_unverified": classified["bulk_only_unverified"],
    }


def _reviewed_printed_page(
    review: dict[str, Any], fallback_key: str = "", *, edition_config: EditionConfig | None = None,
) -> int | None:
    printed = _page_number(review.get("printed_page"))
    if printed is not None:
        return printed
    cfg = edition_config or load_edition_config(ROOT)
    for value in (review.get("physical_bsb_stem"), review.get("bsb_stem"), review.get("review_id"), fallback_key):
        if not isinstance(value, str):
            continue
        page = cfg.parse_page_number(value)
        if page is None:
            match = re.fullmatch(r"review_.+_p\d+_(\d+)", value)
            page = int(match[1]) if match else None
        if page is not None:
            return cfg.printed_page(page)
    return _page_number(fallback_key)


def _ready_works(root: Path, works: list[dict[str, Any]], summary: dict[str, Any]) -> list[str]:
    cfg = load_edition_config(root)
    blocked = {page["work_key"] for group in BUNDLE_PAGE_GROUPS[:2] for page in summary[group]}
    for group in BUNDLE_PAGE_GROUPS:
        for page in summary[group]:
            if page.get("changed_since_review") or page.get("unresolved_notes") or page.get("bulk_only_unverified"):
                blocked.add(page["work_key"])
    clean = {}
    for page in summary["pages_clean_pass"]:
        if page.get("changed_since_review") or page.get("bulk_only_unverified"):
            continue
        clean.setdefault(page["work_key"], []).append(page)
    ready = []
    target_cache: dict[Path, dict[str, Any]] = {}
    for work in works:
        key = work["key"]
        if work.get("editorial_status") == "corrected" or key in blocked:
            continue
        mei_path = _path_under_root(root, work["file"])
        live_sha = None
        if mei_path.is_file():
            try:
                targets = target_cache.get(mei_path) or compute_mei_review_targets(mei_path)
                target_cache[mei_path] = targets
                live_sha = targets.get("mei_sha256")
            except (OSError, ValueError, ET.ParseError) as exc:
                raise ReviewApplyError(f"{mei_path}: could not compute live MEI review targets: {exc}") from exc
        else:
            targets = None
        recorded = (work.get("review") or {}).get("input_sha256") if isinstance(work.get("review"), dict) else None
        hash_bound = bool(live_sha and recorded == live_sha)
        hash_mismatch = bool(live_sha and isinstance(recorded, str) and recorded and recorded != live_sha)
        mei_on_disk = mei_path.is_file()
        if mei_on_disk:
            tracked_allowed = hash_bound and not hash_mismatch
        else:
            tracked_allowed = not hash_mismatch
        tracked = [] if not tracked_allowed else [
            {**review, "tracked_key": name, "bsb_stem": review.get("bsb_stem") or name}
            for name, review in (work.get("page_reviews") or {}).items()
            if isinstance(review, dict)
            and review.get("status") == "pass"
            and int(review.get("issues") or 0) == 0
            and int(review.get("mei_edits") or 0) == 0
        ]
        reviewed = clean.get(key, []) + tracked
        if not reviewed:
            continue
        if targets is not None:
            page_rows = []
            live_pages = list(targets.get("pages") or [])
            by_index: dict[int, dict[str, Any]] = {}
            for overlay in reviewed:
                try:
                    live_page = _resolve_live_page(
                        live_pages,
                        surface_index=overlay.get("surface_index"),
                        surface_id=overlay.get("surface_id"),
                        bsb_stem=overlay.get("physical_bsb_stem") or overlay.get("bsb_stem") or overlay.get("tracked_key"),
                        printed_page=overlay.get("printed_page"),
                        review_id=overlay.get("review_id"),
                        mei_path=mei_path,
                    )
                except ReviewApplyError:
                    continue
                by_index[int(live_page.get("surface_index") or 0)] = overlay
            for page in live_pages:
                overlay = by_index.get(int(page.get("surface_index") or 0), {})
                if overlay.get("acceptance_state"):
                    unresolved = overlay.get("unresolved_notes")
                    page_rows.append({
                        "acceptance_state": overlay.get("acceptance_state"),
                        "review_tier": overlay.get("review_tier"),
                        "total_bars": page["total_bars"],
                        "total_systems": page["total_systems"],
                        "systems_passed": overlay.get("systems_passed") or 0,
                        "bars_passed_manual": overlay.get("bars_passed_manual") or 0,
                        "bars_passed_bulk": overlay.get("bars_passed_bulk") or 0,
                        "unresolved_notes_count": unresolved if isinstance(unresolved, int) else len(unresolved or []),
                        "issues_count": len(overlay.get("issues") or []),
                        "pending_edits_count": int(overlay.get("mei_edits") or 0),
                        "has_stale_targets": overlay.get("changed_since_review"),
                        "bulk_only_unverified": overlay.get("bulk_only_unverified"),
                    })
                else:
                    tracked_review = overlay if overlay.get("status") == "pass" else None
                    page_rows.append(classify_page_review(
                        total_bars=page["total_bars"],
                        total_systems=page["total_systems"],
                        measure_target_hashes=page.get("measure_target_hashes"),
                        system_target_hashes=page.get("system_target_hashes"),
                        mei_sha256=targets["mei_sha256"],
                        tracked_review=tracked_review,
                        work_hash_bound=hash_bound,
                    ))
            work_status = classify_work_review(
                work, pages=page_rows, mei_sha256=targets["mei_sha256"], music_sha256=targets.get("music_sha256"),
            )
            blocking_pages = any(
                page.get("has_stale_targets")
                or page.get("bulk_only_unverified")
                or int(page.get("unresolved_notes_count") or 0)
                or int(page.get("issues_count") or 0)
                or int(page.get("pending_edits_count") or 0)
                for page in page_rows
            )
            if (
                work_status.get("acceptance_state") not in {"system_reviewed", "bar_reviewed"}
                or work_status.get("has_stale_targets")
                or work_status.get("unresolved_notes_count")
                or work_status.get("issues_count")
                or work_status.get("has_pending_edits")
                or blocking_pages
                or len(page_rows) != len(live_pages)
            ):
                continue
            ready.append(key)
            continue
        page_range = work.get("printed_page_range") or {}
        first, last = _page_number(page_range.get("from")), _page_number(page_range.get("to"))
        if first is not None and last is not None and first <= last:
            covered = set()
            for page in reviewed:
                printed = _reviewed_printed_page(page, page.get("tracked_key", ""), edition_config=cfg)
                index = _page_number(page.get("surface_index"))
                if printed is not None and first <= printed <= last:
                    covered.add(printed)
                elif page.get("printed_page") is None and index is not None and 1 <= index <= last - first + 1:
                    covered.add(first + index - 1)
            if len(covered) == last - first + 1:
                ready.append(key)
            continue

        # Some manifests omit a printed range. Use the actual facsimile surfaces in that case.
        mei_path = _path_under_root(root, work["file"])
        if not mei_path.is_file():
            continue
        mei, _ = _parse_mei_preserving_comments(mei_path)
        surfaces = mei.findall(f".//{MEI}facsimile/{MEI}surface")
        surface_ids = {page.get("surface_id") for page in reviewed if page.get("surface_id")}
        surface_indices = {_page_number(page.get("surface_index")) for page in reviewed}
        stems = {
            page.get("physical_bsb_stem") or page.get("bsb_stem") or page.get("tracked_key")
            for page in reviewed
        } - {None, ""}
        graphics = [surface.find(f"{MEI}graphic") for surface in surfaces]
        if surfaces and all(
            surface.get(XML_ID) in surface_ids or i in surface_indices
            or (graphic is not None and Path(graphic.get("target", "")).stem in stems)
            for i, (surface, graphic) in enumerate(zip(surfaces, graphics), 1)
        ):
            ready.append(key)
    return ready


def _inspect_bundle(
    bundle_path: Path, root: Path, manifest_path: Path | None, work_keys: list[str] | None,
) -> tuple[dict[str, Any], dict[Path, list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]]]:
    raw_bundle = _read_bundle_json(bundle_path)
    try:
        bundle = validate_bundle(raw_bundle)
    except ValueError as exc:
        raise ReviewApplyError(f"{bundle_path}: {exc}") from exc
    manifest = _read_bundle_json(manifest_path or root / load_edition_config(root).paths.editorial_works)
    works = manifest.get("works") if isinstance(manifest, dict) else None
    if not isinstance(works, list) or not all(
        isinstance(w, dict) and isinstance(w.get("key"), str) and isinstance(w.get("file"), str)
        for w in works
    ):
        raise ReviewApplyError("Manifest must contain a works list with a key and file for each work")
    selected = set(work_keys or [])
    unknown = selected - {w["key"] for w in works}
    if unknown:
        raise ReviewApplyError(f"Unknown manifest work(s): {', '.join(sorted(unknown))}")
    work_paths = [(work, _path_under_root(root, work["file"])) for work in works]

    summary = {
        "bundle_path": str(bundle_path), "source": bundle.get("source"),
        "total_entries": len(bundle["entries"]) if not selected else 0,
        **{group: [] for group in BUNDLE_PAGE_GROUPS},
    }
    edits_by_mei = {}
    target_cache: dict[Path, dict[str, Any]] = {}
    for key, entry in sorted(bundle["entries"].items()):
        if not has_review_activity(entry):
            continue
        meta = entry.get("meta", {})
        if not isinstance(meta, dict):
            raise ReviewApplyError(f"{key}: meta must be an object")
        work, mei_path = _resolve_bundle_work(root, work_paths, key, meta)
        if selected and work["key"] not in selected:
            continue
        if selected:
            summary["total_entries"] += 1
        segments = key.removeprefix(STORAGE_PREFIX).split(":")
        effective = {**entry, "meta": {"bsb_stem": segments[0], "review_id": segments[-1], **meta}}
        group, page = _classify_bundle_entry(
            key, effective, work["key"], mei_path.relative_to(root).as_posix(), mei_path,
            cache=target_cache,
        )
        summary[group].append(page)
        if group == "pages_with_edits":
            edits_by_mei.setdefault(mei_path, []).append((page, effective, work))
    for group in BUNDLE_PAGE_GROUPS:
        summary[group].sort(key=lambda p: (
            p["work_key"], _page_number(p.get("surface_index")) or 0, _page_number(p.get("printed_page")) or 0, p["storage_key"],
        ))
    edits_by_mei = dict(sorted(edits_by_mei.items(), key=lambda item: (item[1][0][2]["key"], str(item[0]))))
    summary["ready_to_promote_works"] = _ready_works(
        root, [w for w in works if not selected or w["key"] in selected], summary,
    )
    return summary, edits_by_mei


def inspect_review_bundle(
    bundle_path: Path, *, root: Path = ROOT, manifest_path: Path | None = None,
    work_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Classify a review bundle and identify works with complete clean coverage."""
    summary, _ = _inspect_bundle(bundle_path, root.resolve(), manifest_path, work_keys)
    return summary


def _apply_bundle_work(
    mei_path: Path,
    edits: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    overrides_path: Path,
    overrides_preview: dict[str, Any] | None,
    *,
    dry_run: bool,
    allow_overlap: str,
    clamp_zones: bool,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    work = edits[0][2]
    result = {
        "work_key": work["key"], "mei_in": str(mei_path), "mei_out": str(mei_path),
        "dry_run": dry_run, "committed": False, "pages_applied": 0,
        **dict.fromkeys(APPLIED_COUNTS, 0), "gate_passed": False, "gate_blocking_errors": 0,
        "gate_warnings": 0, "zone_overrides": None, "facsimile_rule_errors": [],
    }
    staged_overrides = None
    edited_stems = set()
    working_overrides = copy.deepcopy(overrides_preview)
    current_key = None
    try:
        work_root, original_text = _parse_mei_preserving_comments(mei_path)
        counts = Counter()
        for page, entry, _ in sorted(edits, key=lambda edit: (
            _page_number(edit[0]["surface_index"]) or 0, edit[0]["storage_key"],
        )):
            current_key = page["storage_key"]
            _validate_apply_options(entry, allow_overlap)
            applied, zone_edits = _apply_page_edits(
                mei_in=mei_path, work_root=work_root, payload=entry, allow_overlap=allow_overlap,
                surface_id=None, clamp_zones=clamp_zones, scope_to_surface=True,
            )
            counts.update({key: applied[key] for key in APPLIED_COUNTS})
            if zone_edits:
                stem = str(page["physical_bsb_stem"] or page["bsb_stem"] or "")
                working_overrides = _compose_zone_overrides_data(
                    overrides_path, bsb_stem=stem, zone_edits=zone_edits, data=working_overrides,
                )
                edited_stems.add(stem)
        current_key = None

        with tempfile.TemporaryDirectory(
            prefix=".review-bundle-", dir=mei_path.parent if not dry_run else None,
        ) as staging_dir:
            staged_mei = Path(staging_dir) / mei_path.name
            staged_mei.write_text(_serialize_mei_preserving_mixed(work_root, original_text), encoding="utf-8")
            result["accid_ges"] = regenerate_accid_ges.write_work({"key": work["key"], "file": str(staged_mei)})
            gate = run_deterministic_gate(
                staged_mei, page_mode=False, staff_roles=work.get("staff_roles"),
                **({"schematron_cache_dir": None} if dry_run else {}),
            )
            facs_errors = _validate_assembled_facsimile_rules(
                ET.parse(staged_mei).getroot(),
                primary_canvas_prefix=work.get("primary_canvas_prefix") or load_edition_config(edition_root_for(mei_path)).source.iiif_canvas_prefix,
            )
            result.update(
                gate_blocking_errors=gate["blocking_error_count"] + len(facs_errors),
                gate_warnings=gate["warning_count"], facsimile_rule_errors=facs_errors,
            )
            if not gate["passed"] or facs_errors:
                result["blocking_errors"] = gate.get("blocking_errors", [])
                return result, overrides_preview

            if edited_stems:
                result["zone_overrides"] = {
                    "overrides_path": str(overrides_path),
                    "pages": {stem: len(working_overrides["pages"][stem]) for stem in sorted(edited_stems)},
                }
                if not dry_run:
                    overrides_path.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.NamedTemporaryFile(
                        mode="w", encoding="utf-8", dir=overrides_path.parent,
                        suffix=".json.tmp", delete=False,
                    ) as handle:
                        staged_overrides = Path(handle.name)
                        handle.write(json.dumps(working_overrides, indent=2, ensure_ascii=False) + "\n")
            if not dry_run:
                _commit_review_files(staged_mei, mei_path, staged_overrides, overrides_path)
                result["committed"] = True
        result.update(counts, pages_applied=len(edits), gate_passed=True)
        return result, working_overrides
    except (ValueError, OSError, ET.ParseError, RuntimeError, OverflowError) as exc:
        result["gate_blocking_errors"] += 1
        result["error"] = f"{current_key}: {exc}" if current_key else str(exc)
        return result, overrides_preview
    finally:
        if staged_overrides is not None:
            staged_overrides.unlink(missing_ok=True)


def apply_review_bundle(
    bundle_path: Path, *, root: Path = ROOT, manifest_path: Path | None = None,
    work_keys: list[str] | None = None, dry_run: bool = True,
    zone_overrides_path: Path | None = None, allow_overlap: str = "error", clamp_zones: bool = False,
) -> dict[str, Any]:
    """Stage, gate and optionally commit all edited pages of each work together."""
    root = root.resolve()
    summary, edits_by_mei = _inspect_bundle(bundle_path, root, manifest_path, work_keys)
    overrides = _path_under_root(root, zone_overrides_path or load_edition_config(root).paths.zone_overrides)
    if overrides in edits_by_mei:
        raise ReviewApplyError("Zone overrides path must differ from the target MEI")
    applied_works = summary["applied_works"] = []
    if edits_by_mei:
        lock_path = overrides.with_name(f".{overrides.name}.lock")
        with nullcontext() if dry_run else _exclusive_file_lock(lock_path):
            preview = None
            for mei_path, edits in edits_by_mei.items():
                applied, preview = _apply_bundle_work(
                    mei_path, edits, overrides, preview, dry_run=dry_run,
                    allow_overlap=allow_overlap, clamp_zones=clamp_zones,
                )
                applied_works.append(applied)
    return summary


def main(argv: list[str] | None = None) -> int:
    ensure_c_locale()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--review-json", type=Path, help="Exported Review Workbench v2/v3 JSON file")
    source.add_argument("--review-bundle", type=Path, help="Review server state or bundle exported from the index")
    parser.add_argument("--mei", type=Path, help="Target Stage 3 page MEI or assembled *_corr.mei")
    parser.add_argument("--summary-only", action="store_true", help="Classify bundle reviews without running gates")
    parser.add_argument("--work", action="append", help="Select a manifest work when using a review bundle (repeatable)")
    parser.add_argument("--manifest", type=Path, help="Editorial works manifest for review bundles")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root for review bundles")
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--out", type=Path, help="Write to a separate MEI path")
    destination.add_argument("--in-place", action="store_true", help="Overwrite --mei in place")
    parser.add_argument("--dry-run", action="store_true", help="Run all validation without writing MEI or zone overrides")
    parser.add_argument(
        "--allow-overlap",
        choices=("error", "system", "measure"),
        default="error",
        help="How to handle overlapping system_mei_edits + child measure_mei_edits (default: error)",
    )
    parser.add_argument("--surface-id", default=None, help="Explicit <surface xml:id> when targeting a multi-page MEI")
    parser.add_argument("--clamp-zones", action="store_true", help="Clamp out-of-bounds zone coordinates to surface bounds")
    parser.add_argument("--zone-overrides", type=Path, default=None, help="Optional validation/zone_overrides.json to update")
    parser.add_argument("--bsb-stem", default=None, help="Override physical BSB stem when writing --zone-overrides")
    parser.add_argument("--skip-accid-ges", action="store_true", help="Skip @accid.ges regeneration")
    parser.add_argument("--skip-gate", action="store_true", help="Skip deterministic gate & assembled facsimile topology checks")
    parser.add_argument("--work-mode", action="store_true", help="Force assembled-work gate & facsimile topology checks (page_mode=False)")
    parser.add_argument("--page-mode", action="store_true", help="Force standalone page gate mode (page_mode=True)")
    parser.add_argument("--position-gate", action="store_true", help="Hold Workbench pitch edits unsupported by printed noteheads")
    parser.add_argument("--scan", type=Path, default=None, help="Optional BSB scan path for --position-gate")
    parser.add_argument("--holds-out", type=Path, default=None, help="Path to position_holds.json (default: next to output MEI)")
    args = parser.parse_args(argv)

    if args.review_bundle is not None:
        if args.mei is not None:
            parser.error("--mei cannot be used with --review-bundle")
        if args.out is not None:
            parser.error("--review-bundle supports --summary-only, --dry-run, or --in-place")
        if sum((args.summary_only, args.dry_run, args.in_place)) != 1:
            parser.error("Provide exactly one of --summary-only, --dry-run, or --in-place with --review-bundle")
        if any((args.surface_id, args.bsb_stem, args.skip_gate, args.skip_accid_ges, args.page_mode, args.work_mode)):
            parser.error("Bundle apply uses per-page metadata, accidental regeneration and assembled-work gates")
        options = {"root": args.root, "manifest_path": args.manifest, "work_keys": args.work}
        try:
            if args.summary_only:
                summary = inspect_review_bundle(args.review_bundle, **options)
            else:
                summary = apply_review_bundle(
                    args.review_bundle, **options, dry_run=args.dry_run,
                    zone_overrides_path=args.zone_overrides, allow_overlap=args.allow_overlap, clamp_zones=args.clamp_zones,
                )
        except (ReviewApplyError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return int(any(not work["gate_passed"] for work in summary.get("applied_works", [])))

    if args.mei is None:
        parser.error("--mei is required with --review-json")
    if args.summary_only or args.work or args.manifest:
        parser.error("--summary-only, --work, and --manifest require --review-bundle")
    if args.work_mode and args.page_mode:
        parser.error("--work-mode and --page-mode are mutually exclusive")
    if args.out is None and not args.in_place and not args.dry_run:
        parser.error("Provide --out <path>, --in-place, or --dry-run")

    payload = json.loads(args.review_json.read_text(encoding="utf-8"))
    resolved_page_mode = False if args.work_mode else (True if args.page_mode else None)
    summary = apply_review_export(
        mei_in=args.mei.resolve(),
        payload=payload,
        mei_out=args.out.resolve() if args.out is not None else None,
        allow_overlap=args.allow_overlap,
        surface_id=args.surface_id,
        clamp_zones=args.clamp_zones,
        regen_accid_ges=not args.skip_accid_ges,
        run_gate=not args.skip_gate,
        page_mode=resolved_page_mode,
        zone_overrides_path=args.zone_overrides,
        bsb_stem_override=args.bsb_stem,
        position_gate=args.position_gate or args.scan is not None,
        position_scan=args.scan,
        position_holds_path=args.holds_out,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    if summary["gate_passed"] is False or (summary.get("position_gate") or {}).get("decision") == "hold":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
