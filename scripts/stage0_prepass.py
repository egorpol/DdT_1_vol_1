#!/usr/bin/env python3
"""Stage 0 deterministic pre-pass for DdT 1, Vol. 1 (Samuel Scheidt, Tabulatura Nova).

Transforms raw OMR page files into clean, layout-faithful Stage 0 MEI pages and
generates facsimile crops, aligned raw-OMR strips, Stage 0 Verovio renders,
deterministic gate baselines, and per-system context bundles ready for Stage 2
vision-assisted editing.

Deterministic transformations:
  1. Parse *_measure_annotations.xml and cluster zones into printed systems by y-band
     overlap (filtering known/geometric spurious header boxes such as 00071 zone 1).
  2. Align raw measures to printed zones, routing ambiguous pages to alignment review.
     On aligned pages strip raw <sb>/<pb> elements and insert one opening <pb>
     linked to <surface> and exact zone-system <sb/> breaks (before any system-opening
     mid-section <scoreDef>).
  3. Normalize Staff 2 layer numbers 5–8 -> 1–4.
  4. Normalize cut time (2/2 sym="cut" -> 4/2 sym="cut", never form="sym") and
     propagate active meter across continuation pages whose opening <scoreDef>
     carries no printed @sym (e.g. bsb00023110_00025 -> 00026 mm. 1–5 in 4/2 cut,
     switching at 00026 m. 6 to 4/4 common).
  5. Upgrade schema PIs / meiversion to 5.1+CMN, add IIIF canvas @corresp on <surface>,
     strip stale @ppq / @dur.ppq and bogus OMR metcon="false", strip attribute edge
     whitespace, and regenerate @accid.ges from written notation.
  6. Render BSB facsimile crops, aligned raw-OMR strips, and Stage 0 Verovio renders
     under strict LC_NUMERIC=C, plus run the deterministic gate and emit per-system
     context bundles.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from edition_pipeline.edition_config import EditionConfig, Stage0, edition_root_for, load_edition_config
from edition_pipeline.receipts import atomic_write_json, build_stage0_receipt, write_receipt

from ai_editorial_loop.aligner import (
    DEFAULT_MARGIN_THRESHOLD,
    align_page,
    apply_alignment,
    normalize_facsimile,
)
from ai_editorial_loop.context_bundle import build_page_system_bundles, load_kritische_bemerkungen
from ai_editorial_loop.dsl import MEI, MEI_NS, XML_ID
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.locale_guard import ensure_c_locale
from ai_editorial_loop.patch_ops import serialize_mei_with_pis
from ai_editorial_loop.render import (
    crop_facsimile_systems_and_measures,
    render_mei_page_and_crops,
    render_raw_omr_system_strips,
)

DEFAULT_EDITION_CONFIG = load_edition_config(ROOT)
DEFAULT_CORPUS_DIR = DEFAULT_EDITION_CONFIG.corpus_path(ROOT)
DEFAULT_ZONE_OVERRIDES_PATH = DEFAULT_EDITION_CONFIG.zone_overrides_path(ROOT)
DEFAULT_ALIGNMENT_OVERRIDES_PATH = DEFAULT_EDITION_CONFIG.alignment_overrides_path(ROOT)
PAGE_OFFSET = DEFAULT_EDITION_CONFIG.source.page_offset


def parse_page_spec(spec: str) -> list[int]:
    """Parse page lists/ranges such as '25-30', '25,26,71', or '25-27,30'."""
    pages: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo, hi = int(lo_s.strip()), int(hi_s.strip())
            if hi < lo:
                raise ValueError(f"Invalid descending page range: {part!r}")
            pages.extend(range(lo, hi + 1))
        else:
            pages.append(int(part))
    return sorted(set(pages))


def parse_meter_spec(spec: str | None) -> dict[str, Any] | None:
    """Parse CLI meter spec like '4/2:cut', '4/4:common', or '3/2'."""
    if not spec:
        return None
    sym = None
    frac = spec
    if ":" in spec:
        frac, sym = spec.split(":", 1)
        sym = sym.strip() or None
    count_s, unit_s = frac.split("/", 1)
    return {"count": count_s.strip(), "unit": unit_s.strip(), "sym": sym}


def parse_meter_overrides(specs: list[str] | None) -> dict[int, dict[str, dict[str, Any]]]:
    """Parse repeatable CLI overrides like '36:22=4/2:cut' -> {36: {'22': {...}}}."""
    out: dict[int, dict[str, dict[str, Any]]] = {}
    for raw in specs or []:
        if "=" not in raw or ":" not in raw.split("=", 1)[0]:
            raise ValueError(f"Invalid --meter-override {raw!r}; expected PAGE:MEASURE=COUNT/UNIT[:SYM]")
        lhs, rhs = raw.split("=", 1)
        page_s, meas_s = lhs.split(":", 1)
        meter = parse_meter_spec(rhs.strip())
        if meter is None:
            raise ValueError(f"Empty meter spec in --meter-override {raw!r}")
        out.setdefault(int(page_s.strip()), {})[meas_s.strip()] = meter
    return out


def _load_override_pages(path: Path | None, default: Path, label: str) -> dict:
    target = Path(path) if path is not None else default
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if path is not None:
            raise
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label} overrides must be a JSON object: {target}")
    pages = raw.get("pages", {stem: page for stem, page in raw.items() if stem != "format_version"})
    version = raw.get("format_version", 1)
    if type(version) is not int or version != 1:
        raise ValueError(f"Unsupported {label.lower()} overrides format_version: {target}")
    if not isinstance(pages, dict) or any(not isinstance(page, dict) for page in pages.values()):
        raise ValueError(f"{label} overrides must contain page objects: {target}")
    return pages


def load_zone_overrides(
    path: Path | None = None, *, root: Path | None = None, edition_config: EditionConfig | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Load per-page corrections to raw measure zones."""
    root = Path(root) if root is not None else ROOT
    cfg = edition_config or load_edition_config(root)
    return _load_override_pages(path, cfg.zone_overrides_path(root), "Zone")


_ALIGNMENT_MAP_KEYS = {"zone_alignments", "drop_raw_measures"}
_ALIGNMENT_KEYS = _ALIGNMENT_MAP_KEYS | {
    "allow_drop_closing_barlines", "drop_scoredefs_before", "drop_leading_scoredefs", "opening_clefs", "note",
}


def _validate_alignment_entry(stem: str, entry: dict) -> None:
    if not isinstance(entry, dict):
        raise ValueError(f"{stem}: alignment override must be an object")
    if unknown := entry.keys() - _ALIGNMENT_KEYS:
        raise ValueError(f"{stem}: unknown alignment override keys: {sorted(unknown)}")
    if entry.keys() & _ALIGNMENT_MAP_KEYS and not _ALIGNMENT_MAP_KEYS <= entry.keys():
        raise ValueError(f"{stem}: alignment override needs both zone_alignments and drop_raw_measures")
    if "drop_scoredefs_before" in entry and not (
        isinstance(entry["drop_scoredefs_before"], list)
        and all(
            (type(n) is int) or (isinstance(n, str) and bool(n.strip()))
            for n in entry["drop_scoredefs_before"]
        )
    ):
        raise ValueError(f"{stem}: drop_scoredefs_before must be a list of non-empty measure numbers")
    for flag in ("drop_leading_scoredefs", "allow_drop_closing_barlines"):
        if flag in entry and type(entry[flag]) is not bool:
            raise ValueError(f"{stem}: {flag} must be a boolean")
    if "note" in entry and not isinstance(entry["note"], str):
        raise ValueError(f"{stem}: note must be a string")
    if "opening_clefs" in entry and not isinstance(entry["opening_clefs"], dict):
        raise ValueError(f"{stem}: opening_clefs must be an object")


def load_alignment_overrides(
    path: Path | None = None, *, root: Path | None = None, edition_config: EditionConfig | None = None,
) -> dict[str, dict[str, Any]]:
    """Load complete page alignments and sparse structural corrections."""
    root = Path(root) if root is not None else ROOT
    cfg = edition_config or load_edition_config(root)
    pages = _load_override_pages(path, cfg.alignment_overrides_path(root), "Alignment")
    for stem, entry in pages.items():
        _validate_alignment_entry(stem, entry)
    return pages


def load_annotation_zones(
    ann_path: Path,
    bsb_stem: str,
    *,
    zone_overrides: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read measure zones from *_measure_annotations.xml, applying known filters & manual overrides."""
    root = ET.parse(ann_path).getroot()
    raw_zones: list[dict[str, Any]] = []
    for z in root.findall(f".//{MEI}zone"):
        if z.get("type") not in (None, "measure"):
            continue
        zid = z.get(XML_ID, "")
        ulx = int(float(z.get("ulx", "0")))
        uly = int(float(z.get("uly", "0")))
        lrx = int(float(z.get("lrx", "0")))
        lry = int(float(z.get("lry", "0")))
        raw_zones.append({
            "zone_id": zid,
            "ulx": ulx,
            "uly": uly,
            "lrx": lrx,
            "lry": lry,
            "width": lrx - ulx,
            "height": lry - uly,
        })

    by_id = {z["zone_id"]: z for z in raw_zones}
    overrides = zone_overrides
    if overrides is None:
        overrides = load_zone_overrides(root=edition_root_for(ann_path)).get(bsb_stem, {})
    boxes = {}
    axes = ("ulx", "uly", "lrx", "lry")
    for zid, override in overrides.items():
        action = override.get("action") if isinstance(override, dict) else None
        if action not in ("update", "add", "delete", "merge_into"):
            raise ValueError(f"{bsb_stem}: invalid zone override action for {zid}: {action!r}")
        if action == "add" and zid in by_id:
            raise ValueError(f"{bsb_stem}: add collides with existing raw zone {zid}")
        if action != "add" and zid not in by_id:
            raise ValueError(f"{bsb_stem}: {action} references unknown raw zone {zid}")
        if action in ("add", "update"):
            try:
                box = {axis: int(override[axis]) for axis in axes}
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{bsb_stem}: invalid box coordinates for {zid}") from exc
            if box["ulx"] >= box["lrx"] or box["uly"] >= box["lry"]:
                raise ValueError(f"{bsb_stem}: invalid box coordinates for {zid}")
            boxes[zid] = box

    for zid, override in overrides.items():
        if override["action"] != "merge_into":
            continue
        target = override.get("target")
        if (not isinstance(target, str) or target not in by_id or target == zid
                or overrides.get(target, {}).get("action") in ("delete", "merge_into")):
            raise ValueError(f"{bsb_stem}: invalid merge target {target!r} for {zid}")
        dest, source = by_id[target], by_id[zid]
        for axis, combine in zip(axes, (min, min, max, max)):
            dest[axis] = combine(dest[axis], source[axis])

    kept: list[dict[str, Any]] = []
    filtered: list[dict[str, Any]] = []
    for zid, zone in by_id.items():
        override = overrides.get(zid, {})
        action = override.get("action")
        if action == "delete":
            filtered.append({**zone, "reason": "manual_zone_override_delete"})
        elif action == "merge_into":
            filtered.append({**zone, "reason": f"zone_override_merged_into:{override['target']}"})
        else:
            zone.update(boxes.get(zid, {}))
            kept.append(zone)
    kept.extend({"zone_id": zid, **box} for zid, box in boxes.items() if overrides[zid]["action"] == "add")
    for zone in kept:
        zone.update(width=zone["lrx"] - zone["ulx"], height=zone["lry"] - zone["uly"])
    return kept, filtered


def cluster_zones_into_systems(
    zones: list[dict[str, Any]],
    *,
    filter_geometric_header: bool | None = None,
    stage0: Stage0 = DEFAULT_EDITION_CONFIG.stage0,
) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """Cluster measure zones into horizontal systems by y-band overlap.

    Returns ``(systems, extra_filtered)`` where each system is sorted left-to-right
    by ``ulx`` and systems are sorted top-to-bottom by mean ``uly``.
    """
    if not zones:
        return [], []
    if filter_geometric_header is None:
        filter_geometric_header = stage0.header_filter_enabled

    # Sort primarily by vertical midpoint so rows cluster cleanly regardless of XML order.
    ordered = sorted(zones, key=lambda z: ((z["uly"] + z["lry"]) / 2.0, z["ulx"]))
    raw_systems: list[list[dict[str, Any]]] = []

    for z in ordered:
        ymid = (z["uly"] + z["lry"]) / 2.0
        placed = False
        for sys_group in raw_systems:
            avg_y1 = sum(b["uly"] for b in sys_group) / len(sys_group)
            avg_y2 = sum(b["lry"] for b in sys_group) / len(sys_group)
            # Overlap check: midpoint lies inside the row's vertical band (with 10% tolerance).
            tol = (avg_y2 - avg_y1) * stage0.system_y_tolerance
            if (avg_y1 - tol) <= ymid <= (avg_y2 + tol):
                sys_group.append(z)
                placed = True
                break
        if not placed:
            raw_systems.append([z])

    for sys_group in raw_systems:
        sys_group.sort(key=lambda z: z["ulx"])
    raw_systems.sort(key=lambda g: sum(b["uly"] for b in g) / len(g))

    extra_filtered: list[dict[str, Any]] = []
    if filter_geometric_header and len(raw_systems) >= 2:
        first = raw_systems[0]
        if len(first) == 1 and first[0]["uly"] < stage0.header_filter_max_uly and first[0]["width"] < stage0.header_filter_max_width:
            # Verify it is an isolated header box above a normal wide system.
            second_w = max(b["lrx"] for b in raw_systems[1]) - min(b["ulx"] for b in raw_systems[1])
            if second_w > first[0]["width"] * stage0.header_filter_min_width_ratio:
                extra_filtered.append({**first[0], "reason": "geometric_spurious_header_box"})
                raw_systems = raw_systems[1:]

    return raw_systems, extra_filtered


def _set_meter_sig(ms: ET.Element, count: str, unit: str, sym: str | None) -> None:
    ms.set("count", str(count))
    ms.set("unit", str(unit))
    ms.attrib.pop("form", None)
    if sym:
        ms.set("sym", sym)
    else:
        ms.attrib.pop("sym", None)


def _normalize_meter_attrs(ms: ET.Element, *, normalize_cut_time: bool = True) -> dict[str, Any]:
    """Normalize raw OMR meterSig: 2/2 sym='cut' -> 4/2 sym='cut', never form='sym'."""
    count = ms.get("count") or "4"
    unit = ms.get("unit") or "4"
    sym = ms.get("sym")
    ms.attrib.pop("form", None)
    if normalize_cut_time and sym == "cut" and count == "2" and unit == "2":
        count, unit = "4", "2"
    _set_meter_sig(ms, count, unit, sym)
    return {"count": count, "unit": unit, "sym": sym}


def _strip_edge_whitespace_on_tree(root: ET.Element) -> int:
    fixed = 0
    for el in root.iter():
        for k, v in list(el.attrib.items()):
            stripped = v.strip()
            if stripped != v:
                el.set(k, stripped)
                fixed += 1
    return fixed


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _key_alters(sig: str | None) -> dict[str, int] | None:
    import re
    match = re.fullmatch(r"(0)([sf]?)|([1-7])([sf])", sig or "")
    if not match:
        return None
    if match.group(1) is not None:
        return {}
    count, accidental = int(match.group(3)), match.group(4)
    letters = "fcgdaeb" if accidental == "s" else "beadgcf"
    return {letter: (1 if accidental == "s" else -1) for letter in letters[:count]}


def _element_key_sig(element: ET.Element) -> dict[str, int] | None:
    signature = element.find(f"{MEI}keySig")
    if signature is not None:
        parsed = _key_alters(signature.get("sig"))
        if parsed is not None:
            return parsed
    for attr in ("keysig", "key.sig"):
        parsed = _key_alters(element.get(attr))
        if parsed is not None:
            return parsed
    return None


def _measure_event_onsets(measure: ET.Element) -> dict[str, Fraction]:
    onsets: dict[str, Fraction] = {}

    def duration(el: ET.Element) -> Fraction:
        tag = _local_tag(el.tag)
        durs = {
            "long": Fraction(16), "breve": Fraction(8), "1": Fraction(4), "2": Fraction(2),
            "4": Fraction(1), "8": Fraction(1, 2), "16": Fraction(1, 4), "32": Fraction(1, 8),
            "64": Fraction(1, 16),
        }
        if el.get("grace") is not None:
            return Fraction(0)
        dur = el.get("dur") or ("1" if tag in {"mRest", "mSpace"} else "4")
        if tag == "chord" and not el.get("dur"):
            member = el.find(f"{MEI}note")
            dur = (member.get("dur") if member is not None else None) or "4"
        dots = int(el.get("dots") or 0) if str(el.get("dots") or "0").isdigit() else 0
        return durs.get(dur, Fraction(0)) * (2 - Fraction(1, 2 ** dots))

    def walk(container: ET.Element, onset: Fraction, scale: Fraction, in_grace: bool = False) -> Fraction:
        for child in container:
            tag = _local_tag(child.tag)
            if tag == "graceGrp":
                onset = walk(child, onset, scale, True)
            elif tag in {"beam", "bTrem"}:
                onset = walk(child, onset, scale, in_grace)
            elif tag == "fTrem":
                event_children = sum(1 for c in child if _local_tag(c.tag) in {"note", "chord"})
                trem_scale = scale * Fraction(1, 2) if event_children == 2 else scale
                onset = walk(child, onset, trem_scale, in_grace)
            elif tag == "tuplet":
                try:
                    numbase, num = int(child.get("numbase") or "2"), int(child.get("num") or "3")
                    ratio = Fraction(numbase, num) if numbase > 0 and num > 0 else Fraction(1)
                except (TypeError, ValueError, ZeroDivisionError):
                    ratio = Fraction(1)
                onset = walk(child, onset, scale * ratio, in_grace)
            elif tag in {"note", "chord", "rest", "space", "mRest", "mSpace"}:
                xid = child.get(XML_ID)
                if xid:
                    onsets[xid] = onset
                if tag == "chord":
                    for note in child.findall(f"{MEI}note"):
                        nid = note.get(XML_ID)
                        if nid:
                            onsets[nid] = onset
                grace = in_grace or child.get("grace") is not None
                if tag == "chord" and not grace:
                    members = child.findall(f"{MEI}note")
                    grace = bool(members) and all(n.get("grace") is not None for n in members)
                if not grace:
                    onset += duration(child) * scale
        return onset

    for staff in measure.findall(f"{MEI}staff"):
        for layer in staff.findall(f"{MEI}layer"):
            walk(layer, Fraction(0), Fraction(1))
    return onsets


def _has_opening_tempo(measure: ET.Element) -> bool:
    onsets = _measure_event_onsets(measure)
    for tempo in measure.findall(f"{MEI}tempo"):
        tstamp = tempo.get("tstamp")
        if tstamp is None:
            startid = (tempo.get("startid") or "").removeprefix("#")
            if startid and startid in onsets:
                if onsets[startid] == 0:
                    return True
                continue
            return True
        try:
            if Fraction(tstamp) <= 1:
                return True
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    return False


def normalize_internal_end_barlines(root: ET.Element) -> int:
    """Normalize internal raw-OMR right=\"end\" barlines using musical_lint movement rules."""
    music = root.find(f"{MEI}music")
    if music is None:
        return 0
    parents = {child: parent for parent in music.iter() for child in parent}

    def enclosing_id(element: ET.Element, tag_name: str) -> int | None:
        cur = element
        while cur in parents:
            cur = parents[cur]
            if _local_tag(cur.tag) == tag_name:
                return id(cur)
        return None

    all_staves = (
        {d.get("n") for d in music.iter(f"{MEI}staffDef") if d.get("n")}
        | {s.get("n") for s in music.iter(f"{MEI}staff") if s.get("n")}
    )
    count, unit = 4, 4
    keys = {staff: {} for staff in all_staves}
    measures: list[tuple[ET.Element, int, int, dict[str, dict[str, int]], tuple[int | None, int | None, int | None]]] = []
    for element in music.iter():
        tag = _local_tag(element.tag)
        if tag in {"scoreDef", "staffDef"}:
            meter = element.find(f"{MEI}meterSig")
            for source in (element, meter):
                if source is None:
                    continue
                mc = source.get("meter.count") or source.get("count")
                mu = source.get("meter.unit") or source.get("unit")
                if mc and mu and str(mc).isdigit() and str(mu).isdigit():
                    count, unit = int(mc), int(mu)
            sig = _element_key_sig(element)
            if tag == "scoreDef" and sig is not None:
                for staff in all_staves | set(keys):
                    keys[staff] = dict(sig)
            elif tag == "staffDef" and sig is not None and element.get("n"):
                keys[element.get("n")] = dict(sig)
        elif tag == "measure":
            measures.append((
                element, count, unit, {n: dict(k) for n, k in keys.items()},
                (enclosing_id(element, "mdiv"), enclosing_id(element, "section")),
            ))

    normalized = 0
    for index, (measure, m_count, m_unit, m_keys, containers) in enumerate(measures):
        if index >= len(measures) - 1:
            continue
        if measure.get("right") != "end":
            continue
        held = measure.find(f".//{MEI}fermata") is not None or any(el.get("fermata") for el in measure.iter())
        nxt, next_count, next_unit, next_keys, next_containers = measures[index + 1]
        closes_movement = (
            containers != next_containers
            or (m_count, m_unit) != (next_count, next_unit)
            or m_keys != next_keys
            or _has_opening_tempo(nxt)
        )
        if held or closes_movement:
            continue
        measure.set("right", "dbl")
        normalized += 1
    return normalized


def _apply_structural_override(
    root: ET.Element, section: ET.Element, stem: str, override: dict[str, Any],
) -> None:
    targets = {str(n) for n in override.get("drop_scoredefs_before", [])}
    matched = set()
    next_measure = None
    for child in reversed(list(section)):
        if child.tag == f"{MEI}measure":
            next_measure = child.get("n")
        elif child.tag == f"{MEI}scoreDef" and next_measure in targets:
            section.remove(child)
            matched.add(next_measure)
    if unmatched := targets - matched:
        raise ValueError(f"{stem}: drop_scoredefs_before matched no preceding scoreDef for {sorted(unmatched)}")
    if override.get("drop_leading_scoredefs"):
        for child in list(section):
            if child.tag == f"{MEI}measure":
                break
            if child.tag == f"{MEI}scoreDef":
                section.remove(child)

    staves = {sd.get("n"): sd for sd in root.findall(f".//{MEI}score/{MEI}scoreDef//{MEI}staffDef")}
    for n, token in override.get("opening_clefs", {}).items():
        if n not in staves or not isinstance(token, str) or not re.fullmatch(r"[GFC][1-5]", token):
            raise ValueError(f"{stem}: invalid opening_clefs entry for staff {n!r}: {token!r}")
        staff = staves[n]
        if "clef.shape" in staff.attrib or "clef.line" in staff.attrib:
            staff.set("clef.shape", token[0])
            staff.set("clef.line", token[1])
        clef = staff.find(f"{MEI}clef")
        if clef is None:
            clef = ET.Element(f"{MEI}clef", {XML_ID: f"clef_{stem}_s{n}"})
            staff.insert(0, clef)
        clef.set("shape", token[0])
        clef.set("line", token[1])


def preprocess_page_mei(
    raw_mei_path: Path,
    ann_path: Path,
    *,
    bsb_stem: str,
    page_num: int,
    out_mei_path: Path,
    incoming_meter: dict[str, Any] | None = None,
    force_initial_meter: bool = False,
    meter_overrides: dict[str, dict[str, Any]] | None = None,
    key_sig: str | None = None,
    regen_accid_ges: bool = True,
    alignment_override: dict[str, Any] | None = None,
    alignment_review_dir: Path | None = None,
    margin_threshold: float = DEFAULT_MARGIN_THRESHOLD,
    zone_overrides: dict[str, dict[str, Any]] | None = None,
    edition_config: EditionConfig | None = None,
) -> dict[str, Any]:
    """Run all deterministic Stage 0 transforms on one page MEI and write the cleaned file."""
    ET.register_namespace("", MEI_NS)
    root = ET.parse(raw_mei_path).getroot()
    root.set("meiversion", "5.1+CMN")

    repo_root = edition_root_for(raw_mei_path)
    cfg = edition_config or load_edition_config(repo_root)
    cleanup = cfg.stage0
    if zone_overrides is None:
        zone_overrides = load_zone_overrides(root=repo_root, edition_config=cfg).get(bsb_stem, {})
    if alignment_override is not None:
        _validate_alignment_entry(bsb_stem, alignment_override)

    # 1. Zones -> ground-truth systems
    zones, filtered_zones = load_annotation_zones(ann_path, bsb_stem, zone_overrides=zone_overrides)
    zone_systems, geom_filtered = cluster_zones_into_systems(zones, stage0=cleanup)
    filtered_zones.extend(geom_filtered)
    total_zones = sum(len(s) for s in zone_systems)

    sec = root.find(f".//{MEI}section")
    if sec is None:
        raise ValueError(f"Missing <section> in {raw_mei_path}")

    raw_sbs = len(sec.findall(f"{MEI}sb"))
    raw_pbs = len(sec.findall(f"{MEI}pb"))
    raw_measures = sec.findall(f"{MEI}measure")
    # Inspect the original facsimile before injection and retain raw break anchors for DP.
    alignment = align_page(
        root, sec, zone_systems, margin_threshold=margin_threshold,
        normalize_cut_time=cleanup.normalize_cut_time_2_2_to_4_2,
        override=alignment_override if alignment_override and _ALIGNMENT_MAP_KEYS <= alignment_override.keys() else None,
    )
    surface_id = normalize_facsimile(
        root, ET.parse(ann_path).getroot(), zone_systems, bsb_stem, page_num, edition_config=cfg,
    )
    needs_review = alignment.status == "needs_review"
    zone_mismatch = (
        len(raw_measures) != total_zones
        or [m.get("facs") for m in raw_measures]
        != [f"#{z['zone_id']}" for system in zone_systems for z in system]
    )
    rebuilt_sbs = placeholder_count = 0
    review_path = None
    if needs_review:
        for m in raw_measures:
            m.attrib.pop("facs", None)
        for system in zone_systems:
            for z in system:
                z.update(
                    measure_id="", measure_n="", raw_measure_id=None, raw_measure_n=None,
                    alignment_op=None, omr_dropped=False, omr_merged_source=False,
                    omr_merged_continuation=False, paired_measure_id=None,
                )
        review_dir = alignment_review_dir or out_mei_path.parent / "alignment_review"
        review_path = (review_dir / f"{bsb_stem}_alignment.json").resolve()
        review_path.parent.mkdir(parents=True, exist_ok=True)
        kept_zones = [z for system in zone_systems for z in system]
        diagnostic = {
            "bsb_stem": bsb_stem,
            "reasons": alignment.reasons,
            "score_margin": alignment.score_margin,
            "margin_threshold": margin_threshold,
            "raw_measure_count": len(raw_measures),
            "zone_count": total_zones,
            "candidates": [
                {"score": candidate.score, "steps": [
                    {
                        "op": step.op,
                        "raw_measure_n": raw_measures[step.raw_index].get("n") if step.op != "dropped" else None,
                        "zone_id": kept_zones[step.zone_index]["zone_id"] if step.op != "phantom" else None,
                        **({"continuation_zone_id": kept_zones[step.zone_index + 1]["zone_id"]}
                           if step.op == "merged" else {}),
                    }
                    for step in candidate.steps
                ]}
                for candidate in alignment.candidates
            ],
        }
        review_path.write_text(json.dumps(diagnostic, indent=2) + "\n", encoding="utf-8")
    else:
        placeholder_count = apply_alignment(root, sec, zone_systems, alignment.candidates[0], bsb_stem)
        for child in list(sec):
            if child.tag in (f"{MEI}sb", f"{MEI}pb"):
                sec.remove(child)

        sec.insert(0, ET.Element(f"{MEI}pb", {
            XML_ID: f"pb_{bsb_stem}", "n": "1", "facs": f"#{surface_id}",
        }))
        measures_by_id = {m.get(XML_ID): m for m in sec.findall(f"{MEI}measure")}
        for idx, (previous, system) in enumerate(zip(zone_systems, zone_systems[1:]), start=2):
            children = list(sec)
            end = children.index(measures_by_id[system[0]["measure_id"]])
            start = children.index(measures_by_id[previous[-1]["measure_id"]]) + 1
            # A scoreDef can be separated from the measure by another section element.
            target_pos = next((i for i in range(start, end) if children[i].tag == f"{MEI}scoreDef"), end)
            sec.insert(target_pos, ET.Element(f"{MEI}sb", {XML_ID: f"sb_{bsb_stem}_s{idx:02d}"}))
            rebuilt_sbs += 1

    measures = sec.findall(f"{MEI}measure")
    best = alignment.candidates[0] if alignment.candidates else None
    operation_counts = {
        op: sum(step.op == op for step in best.steps) for op in ("match", "merged", "dropped", "phantom")
    } if best else {}

    # 4. Normalize Staff 2 layers 5–8 -> 1–4 (generalized: any staff whose numeric layers are all >= 5)
    normalized_layers = 0
    for st in root.findall(f".//{MEI}staff"):
        layers = st.findall(f"{MEI}layer")
        nums = [int(ly.get("n")) for ly in layers if (ly.get("n") or "").isdigit()]
        if nums and min(nums) >= 5:
            for ly in layers:
                n_s = ly.get("n") or ""
                if n_s.isdigit() and int(n_s) >= 5:
                    ly.set("n", str(int(n_s) - 4))
                    normalized_layers += 1

    # 4b. Strip generic OMR "Piano" / "Pno." staffGrp labels (Scheidt is organ/keyboard with no printed label)
    stripped_generic_labels = 0
    generic_labels = {label.casefold() for label in cleanup.strip_generic_labels}
    for sg in root.findall(f".//{MEI}staffGrp"):
        for tag_name in ("label", "labelAbbr"):
            for lbl in list(sg.findall(f"{MEI}{tag_name}")):
                txt = "".join(lbl.itertext()).strip().casefold()
                if txt in generic_labels:
                    sg.remove(lbl)
                    stripped_generic_labels += 1

    # 4c. Strip only orphaned <clef sameas="..."/> stubs whose target xml:id is missing
    # (valid sameas clefs are required by Verovio to apply mid-bar clef changes to sibling layers)
    all_doc_ids = {el.get(XML_ID) for el in root.iter() if el.get(XML_ID)}
    stripped_sameas_clefs = 0
    for parent in root.iter():
        for ch in list(parent):
            if ch.tag == f"{MEI}clef" and ch.get("sameas") and not ch.get("shape"):
                target = ch.get("sameas", "").lstrip("#")
                if target not in all_doc_ids:
                    parent.remove(ch)
                    stripped_sameas_clefs += 1

    # Apply structural overrides against post-alignment measure numbers.
    if alignment_override is not None:
        _apply_structural_override(root, sec, bsb_stem, alignment_override)

    # 4d. Strip OMR-hallucinated mid-section keySig-only <scoreDef> (accidental-after-clef misreads with no meter/staffDef)
    stripped_mid_keysigs = 0
    for ch in list(sec):
        if cleanup.strip_mid_keysigs and ch.tag == f"{MEI}scoreDef":
            kids = list(ch)
            if kids and all(k.tag == f"{MEI}keySig" for k in kids):
                sec.remove(ch)
                stripped_mid_keysigs += 1

    # 4e. Strip OMR-hallucinated <hairpin> elements (Scheidt 1624 / DdT 1892 has no crescendo/decrescendo hairpins)
    stripped_hairpins = 0
    for m in measures if cleanup.strip_hairpins else []:
        for hp in list(m.findall(f"{MEI}hairpin")):
            m.remove(hp)
            stripped_hairpins += 1

    # 5. Normalize opening & mid-section meterSigs + keySig + propagate incoming meter on continuation pages
    top_sd = root.find(f".//{MEI}score/{MEI}scoreDef")
    opening_key_sig = "0"
    if top_sd is not None:
        top_ks_list = top_sd.findall(f".//{MEI}keySig")
        if key_sig is not None:
            if top_ks_list:
                for ks in top_ks_list:
                    ks.set("sig", key_sig)
            else:
                for sdef in top_sd.findall(f".//{MEI}staffDef"):
                    ET.SubElement(sdef, f"{MEI}keySig", {XML_ID: f"ks_{bsb_stem}_s{sdef.get('n', '1')}", "sig": key_sig})
            opening_key_sig = key_sig
        elif top_ks_list:
            opening_key_sig = top_ks_list[0].get("sig") or "0"
    opening_meter: dict[str, Any] = {"count": "4", "unit": "4", "sym": None}
    inherited_meter = False
    first_meas_n = measures[0].get("n") if measures else "1"
    top_override = (meter_overrides or {}).get(first_meas_n or "1")
    if top_sd is not None:
        top_ms_list = top_sd.findall(f".//{MEI}meterSig")
        if top_ms_list:
            # Check if OMR detected an explicit printed symbol (cut / common).
            has_printed_sym = any(ms.get("sym") in ("cut", "common") for ms in top_ms_list)
            if top_override is not None:
                for ms in top_ms_list:
                    _set_meter_sig(ms, top_override["count"], top_override["unit"], top_override.get("sym"))
                opening_meter = dict(top_override)
            elif incoming_meter is not None and (force_initial_meter or not has_printed_sym):
                inherited_meter = True
                for ms in top_ms_list:
                    _set_meter_sig(ms, incoming_meter["count"], incoming_meter["unit"], incoming_meter.get("sym"))
                opening_meter = dict(incoming_meter)
            else:
                for ms in top_ms_list:
                    opening_meter = _normalize_meter_attrs(ms, normalize_cut_time=cleanup.normalize_cut_time_2_2_to_4_2)

    active_meter = dict(opening_meter)
    sec_children = list(sec)
    applied_mid_overrides: set[str] = set()
    for idx, ch in enumerate(sec_children):
        if ch.tag == f"{MEI}scoreDef":
            nxt_n = next((c.get("n") for c in sec_children[idx + 1:] if c.tag == f"{MEI}measure"), None)
            override = (meter_overrides or {}).get(nxt_n) if nxt_n else None
            ms_list = ch.findall(f".//{MEI}meterSig")
            if override is not None:
                applied_mid_overrides.add(nxt_n)
                if not ms_list:
                    ms_el = ET.SubElement(ch, f"{MEI}meterSig", {XML_ID: f"ms_{bsb_stem}_m{nxt_n}"})
                    ms_list = [ms_el]
                for ms in ms_list:
                    _set_meter_sig(ms, override["count"], override["unit"], override.get("sym"))
                active_meter = dict(override)
            else:
                for ms in ms_list:
                    active_meter = _normalize_meter_attrs(ms, normalize_cut_time=cleanup.normalize_cut_time_2_2_to_4_2)
    # If a mid-page meter override targeted a measure without an existing preceding <scoreDef>, insert one.
    for meas_n, override in (meter_overrides or {}).items():
        if meas_n == (first_meas_n or "1") or meas_n in applied_mid_overrides:
            continue
        sec_children = list(sec)
        m_idx = next((i for i, c in enumerate(sec_children) if c.tag == f"{MEI}measure" and c.get("n") == meas_n), None)
        if m_idx is None:
            raise ValueError(f"{bsb_stem}: meter override measure n={meas_n!r} not found")
        sd = ET.Element(f"{MEI}scoreDef", {XML_ID: f"sd_{bsb_stem}_m{meas_n}"})
        ms_el = ET.SubElement(sd, f"{MEI}meterSig", {XML_ID: f"ms_{bsb_stem}_m{meas_n}"})
        _set_meter_sig(ms_el, override["count"], override["unit"], override.get("sym"))
        sec.insert(m_idx, sd)
    # Recompute final active_meter in document order after any insertions.
    active_meter = dict(opening_meter)
    for ch in sec:
        if ch.tag == f"{MEI}scoreDef":
            for ms in ch.findall(f".//{MEI}meterSig"):
                active_meter = {"count": ms.get("count") or "4", "unit": ms.get("unit") or "4", "sym": ms.get("sym")}

    # Determine whether the page ends on a movement-closing final barline (dbl/end)
    last_right = measures[-1].get("right") if measures else None
    outgoing_meter = None if last_right in ("end", "dbl") else dict(active_meter)

    # Normalize internal raw-OMR right="end" barlines that are not movement boundaries.
    normalized_internal_end_barlines = normalize_internal_end_barlines(root) if cleanup.normalize_internal_end_barlines else 0

    # 6. Drop raw OMR metcon="false" (artifact of mis-encoded 2/2 vs 4/2 meter) and strip edge whitespace
    stripped_metcon = 0
    for m in measures:
        if cleanup.strip_metcon_false and m.attrib.pop("metcon", None) is not None:
            stripped_metcon += 1

    trimmed_ws = _strip_edge_whitespace_on_tree(root)

    # Serialize with MEI 5.1+CMN xml-model PIs and strip @ppq/@dur.ppq
    xml_out = serialize_mei_with_pis(root, original_text=None)
    from camat.check_mei_consistency import strip_ppq_text
    xml_out, stripped_ppq = strip_ppq_text(xml_out)

    out_mei_path.parent.mkdir(parents=True, exist_ok=True)
    out_mei_path.write_text(xml_out, encoding="utf-8")

    accid_report = None
    if regen_accid_ges:
        import regenerate_accid_ges
        accid_report = regenerate_accid_ges.write_work({"key": bsb_stem, "file": str(out_mei_path.resolve())})

    return {
        "bsb_stem": bsb_stem,
        "bsb_image_number": page_num,
        "printed_page": cfg.printed_page(page_num),
        "raw_mei": str(raw_mei_path.resolve()),
        "annotations_xml": str(ann_path.resolve()),
        "stage0_mei": str(out_mei_path.absolute()),
        "measure_count": len(measures),
        "zone_count": total_zones,
        "zone_mismatch": zone_mismatch,
        "facs_systems_aligned": not needs_review,
        "unmatched_zone_count": total_zones if needs_review else 0,
        "alignment_status": alignment.status,
        "alignment_needs_review": needs_review,
        "stage2_ready": not needs_review,
        "placeholder_count": placeholder_count,
        "alignment_summary": {
            "raw_measure_count": len(raw_measures),
            "zone_count": total_zones,
            "delta": len(raw_measures) - total_zones,
            "best_score": best.score if best else None,
            "second_best_score": alignment.candidates[1].score if len(alignment.candidates) == 2 else None,
            "score_margin": alignment.score_margin,
            "margin_threshold": margin_threshold,
            "operation_counts": operation_counts,
            "reasons": list(alignment.reasons),
        },
        **({"alignment_review_json": str(review_path)} if review_path else {}),
        "filtered_zones": filtered_zones,
        "raw_sb_count": raw_sbs,
        "raw_pb_count": raw_pbs,
        "rebuilt_sb_count": rebuilt_sbs,
        "zone_system_count": len(zone_systems),
        "bars_per_system": [len(s) for s in zone_systems],
        "zone_systems": zone_systems,
        "normalized_layers": normalized_layers,
        "opening_key_sig": opening_key_sig,
        "opening_meter": opening_meter,
        "inherited_opening_meter": inherited_meter,
        "ending_meter": active_meter,
        "outgoing_meter_for_next_page": outgoing_meter,
        "stripped_metcon": stripped_metcon,
        "normalized_internal_end_barlines": normalized_internal_end_barlines,
        "stripped_sameas_clefs": stripped_sameas_clefs,
        "stripped_mid_keysigs": stripped_mid_keysigs,
        "stripped_hairpins": stripped_hairpins,
        "stripped_ppq_attrs": stripped_ppq,
        "trimmed_edge_whitespace": trimmed_ws,
        "accid_ges": {
            "kept": accid_report["kept"],
            "added": accid_report["added"],
            "removed": accid_report["removed"],
            "unresolved": len(accid_report["unresolved"]),
        } if accid_report else None,
    }


def add_staff_ruler_crops(
    facs_crops: dict[str, Any], img_path: Path, mei_path: Path, zone_systems: list[list[dict[str, Any]]],
    out_dir: Path, *, prefix: str, stage0: Stage0, enabled: bool,
) -> None:
    unruled = dict(facs_crops["measure_pngs"])
    facs_crops["unruled_measure_pngs"] = unruled
    facs_crops["ruler_measure_pngs"] = {}
    facs_crops["staff_ruler"] = {"enabled": enabled}
    if not enabled:
        return

    from ai_editorial_loop.notehead_geometry import render_page_staff_ruler_crops

    result = render_page_staff_ruler_crops(
        img_path, mei_path, zone_systems, out_dir, prefix=prefix,
        scale=stage0.staff_ruler_scale, pad_x=stage0.staff_ruler_pad_x, pad_y=stage0.staff_ruler_pad_y,
    )
    ruler = result.pop("measure_pngs")
    facs_crops["ruler_measure_pngs"] = ruler
    facs_crops["measure_pngs"] = {**unruled, **ruler}
    facs_crops["staff_ruler"].update(result)


def run_stage0_on_pages(
    pages: list[int],
    *,
    corpus_dir: Path | None = None,
    out_dir: Path,
    initial_meter: dict[str, Any] | None = None,
    meter_overrides: dict[int, dict[str, dict[str, Any]]] | None = None,
    key_sig: str | None = None,
    render_crops: bool = True,
    run_gate: bool = True,
    alignment_overrides: dict[str, Any] | None = None,
    margin_threshold: float = DEFAULT_MARGIN_THRESHOLD,
    zone_overrides: dict[str, dict[str, dict[str, Any]]] | None = None,
    staff_ruler: bool | None = None,
    root: Path | None = None,
    edition_config: EditionConfig | None = None,
) -> dict[str, Any]:
    """Run Stage 0 deterministic pre-pass across a sequence of BSB image numbers."""
    ensure_c_locale()
    root = Path(root).absolute() if root is not None else edition_root_for(corpus_dir or out_dir)
    cfg = edition_config or load_edition_config(root)
    corpus_dir = Path(corpus_dir or cfg.corpus_path(root)).resolve()
    use_ruler = cfg.stage0.staff_ruler if staff_ruler is None else staff_ruler
    out_dir = Path(out_dir).absolute()
    out_dir.mkdir(parents=True, exist_ok=True)
    kb_entries = load_kritische_bemerkungen(cfg.kb_path(root))
    resolved_zone_overrides = zone_overrides if zone_overrides is not None else load_zone_overrides(root=root, edition_config=cfg)
    if alignment_overrides is None:
        alignment_overrides = load_alignment_overrides(root=root, edition_config=cfg)
    else:
        for stem, entry in alignment_overrides.items():
            _validate_alignment_entry(stem, entry)

    page_results: list[dict[str, Any]] = []
    receipt_artifacts = []
    carry_meter = dict(initial_meter) if initial_meter else None
    prev_page_num: int | None = None

    for page_num in pages:
        stem = cfg.page_stem(page_num)
        (out_dir / "receipts" / f"{stem}_stage0_receipt.json").unlink(missing_ok=True)
        facs_mei = corpus_dir / f"{stem}_facs_zones.mei"
        raw_mei = facs_mei if facs_mei.is_file() else (corpus_dir / f"{stem}.mei")
        ann_path = corpus_dir / f"{stem}_measure_annotations.xml"
        img_path = corpus_dir / cfg.paths.img_subdir / f"{stem}{cfg.source.image_ext}"

        if not raw_mei.is_file():
            raise FileNotFoundError(f"Missing raw MEI: {raw_mei}")
        if not ann_path.is_file():
            raise FileNotFoundError(f"Missing measure annotations XML: {ann_path}")

        # Only propagate meter across consecutive pages.
        effective_incoming = carry_meter if (prev_page_num is None or page_num == prev_page_num + 1) else None
        force_first = initial_meter is not None and prev_page_num is None
        out_mei = out_dir / "mei" / f"{stem}_stage0.mei"

        info = preprocess_page_mei(
            raw_mei,
            ann_path,
            bsb_stem=stem,
            page_num=page_num,
            out_mei_path=out_mei,
            incoming_meter=effective_incoming,
            force_initial_meter=force_first,
            meter_overrides=(meter_overrides or {}).get(page_num),
            key_sig=key_sig,
            alignment_override=(alignment_overrides or {}).get(stem),
            alignment_review_dir=out_dir / "alignment_review",
            margin_threshold=margin_threshold,
            zone_overrides=resolved_zone_overrides.get(stem, {}),
            edition_config=cfg,
        )
        carry_meter = info["outgoing_meter_for_next_page"]
        prev_page_num = page_num

        facs_crops = None
        raw_crops = None
        stage0_crops = None
        if render_crops:
            if img_path.is_file():
                facs_crops = crop_facsimile_systems_and_measures(
                    img_path,
                    info["zone_systems"],
                    out_dir / "crops" / "facs" / stem,
                    prefix=f"{stem}_facs",
                )
                add_staff_ruler_crops(
                    facs_crops, img_path, out_mei, info["zone_systems"], out_dir / "crops" / "facs_ruler" / stem,
                    prefix=f"{stem}_ruler", stage0=cfg.stage0, enabled=bool(use_ruler and info["facs_systems_aligned"]),
                )
            if info["facs_systems_aligned"]:
                sys_mids = [
                    [z["raw_measure_id"] for z in system
                     if z["raw_measure_id"] and not z["omr_merged_continuation"]]
                    for system in info["zone_systems"]
                ]
                raw_crops = render_raw_omr_system_strips(
                    raw_mei,
                    sys_mids,
                    out_dir / "crops" / "raw" / stem,
                    prefix=f"{stem}_raw",
                    render_measures=True,
                )
            stage0_crops = render_mei_page_and_crops(
                out_mei,
                out_dir / "crops" / "stage0" / stem,
                prefix=f"{stem}_stage0",
                render_measures=True,
            )

        gate_report = None
        if run_gate:
            gate_report = run_deterministic_gate(
                out_mei,
                schematron_cache_dir=out_dir / ".schematron_cache",
                page_mode=True,
                allow_placeholders=True,
                expected_pages=1 if info["facs_systems_aligned"] else None,
                expected_systems=info["zone_system_count"] if info["facs_systems_aligned"] else None,
                render_dir=None,  # Already rendered stage0_crops above.
            )
            gate_path = out_dir / "gates" / f"{stem}_stage0_gate.json"
            gate_path.parent.mkdir(parents=True, exist_ok=True)
            gate_path.write_text(json.dumps(gate_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        bundles = build_page_system_bundles(
            out_mei,
            printed_page=info["printed_page"],
            bsb_stem=stem,
            zone_systems=info["zone_systems"],
            facs_crops=facs_crops,
            verovio_crops=stage0_crops,
            gate_report=gate_report,
            kb_entries=kb_entries,
        )
        bundle_path = out_dir / "bundles" / f"{stem}_bundles.json"
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text(json.dumps(bundles, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        info["facs_crops"] = facs_crops
        info["raw_crops"] = raw_crops
        info["stage0_crops"] = stage0_crops
        info["bundles_json"] = str(bundle_path)
        info["gate_summary"] = {
            "passed": gate_report["passed"],
            "blocking_error_count": gate_report["blocking_error_count"],
            "warning_count": gate_report["warning_count"],
            "stages": gate_report["stages"],
        } if gate_report else None
        page_results.append(info)
        artifacts = {"input": raw_mei, "annotations": ann_path, "output": out_mei, "bundles": bundle_path}
        if gate_report is not None:
            artifacts["gate"] = gate_path
        if info.get("alignment_review_json"):
            artifacts["alignment_review"] = Path(info["alignment_review_json"])
        receipt_artifacts.append((info, artifacts))

    manifest = {
        "format_version": 1,
        "corpus_dir": str(corpus_dir),
        "out_dir": str(out_dir),
        "page_count": len(page_results),
        "total_measures": sum(p["measure_count"] for p in page_results),
        "total_zone_systems": sum(p["zone_system_count"] for p in page_results),
        "mismatch_pages": [p["bsb_stem"] for p in page_results if p["zone_mismatch"]],
        "pages": page_results,
    }
    manifest_path = out_dir / "stage0_manifest.json"
    atomic_write_json(manifest_path, manifest)
    for info, artifacts in receipt_artifacts:
        artifacts["manifest"] = manifest_path
        stem = info.get("unit_id") or info["bsb_stem"]
        gate = info["gate_summary"]
        if gate is not None and not gate["passed"]:
            status = "failed"
        elif not info["stage2_ready"] or gate is None:
            status = "completed_with_review"
        else:
            status = "verified"
        receipt = build_stage0_receipt(unit_id=stem, artifacts=artifacts, root=root, status=status)
        write_receipt(out_dir / "receipts" / f"{stem}_stage0_receipt.json", receipt)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pages", required=True, help="BSB image numbers/ranges, e.g. '25-30' or '25'")
    parser.add_argument("--corpus-dir", type=Path)
    parser.add_argument("--edition-config", type=Path)
    parser.add_argument("--staff-ruler", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--initial-meter", default=None, help="Optional initial meter override, e.g. '4/2:cut'")
    parser.add_argument("--key-sig", default=None, help="Optional opening key signature override for all pages, e.g. '1f'")
    parser.add_argument(
        "--meter-override",
        action="append",
        default=[],
        help="Repeatable mid-page/page meter override: PAGE:MEASURE=COUNT/UNIT[:SYM], e.g. '36:22=4/2:cut'",
    )
    parser.add_argument("--skip-renders", action="store_true", help="Skip BSB/Verovio PNG cropping")
    parser.add_argument("--skip-gate", action="store_true", help="Skip Stage 0 deterministic gate baseline")
    parser.add_argument("--alignment-override", type=Path, help="JSON with explicit page alignments keyed by BSB stem")
    parser.add_argument("--no-default-alignment-overrides", action="store_true")
    parser.add_argument("--zone-overrides", type=Path, default=None, help="Optional JSON with manual zone bounding-box overrides")
    args = parser.parse_args(argv)

    root = args.edition_config.absolute().parent if args.edition_config else edition_root_for(args.corpus_dir or Path.cwd())
    cfg = load_edition_config(root, args.edition_config)
    overrides = {} if args.no_default_alignment_overrides else load_alignment_overrides(root=root, edition_config=cfg)
    if args.alignment_override is not None:
        overrides.update(load_alignment_overrides(args.alignment_override, root=root, edition_config=cfg))
    zone_ov = load_zone_overrides(args.zone_overrides, root=root, edition_config=cfg) if args.zone_overrides else None
    out_dir = args.out or root / "validation/runs/pilot_a/stage0"

    pages = parse_page_spec(args.pages)
    manifest = run_stage0_on_pages(
        pages,
        corpus_dir=args.corpus_dir,
        out_dir=out_dir,
        root=root,
        edition_config=cfg,
        staff_ruler=args.staff_ruler,
        initial_meter=parse_meter_spec(args.initial_meter),
        meter_overrides=parse_meter_overrides(args.meter_override),
        key_sig=args.key_sig,
        render_crops=not args.skip_renders,
        run_gate=not args.skip_gate,
        alignment_overrides=overrides,
        zone_overrides=zone_ov,
    )
    print(
        f"Stage 0 complete: {manifest['page_count']} pages, "
        f"{manifest['total_measures']} measures, "
        f"{manifest['total_zone_systems']} zone-systems, "
        f"{len(manifest['mismatch_pages'])} mismatches -> {out_dir / 'stage0_manifest.json'}"
    )
    for p in manifest["pages"]:
        v_info = p["stage0_crops"]
        v_str = f"verovio={v_info['page_count']}p/{v_info['system_count']}sys" if v_info else "no-render"
        g = p["gate_summary"]
        g_str = f"gate={'PASS' if g['passed'] else 'FAIL'}({g['blocking_error_count']}E/{g['warning_count']}W)" if g else "no-gate"
        print(
            f"  {p['bsb_stem']} (p.{p['printed_page']}): {p['measure_count']}m / "
            f"{p['zone_system_count']}sys (raw_sb={p['raw_sb_count']}->{p['rebuilt_sb_count']}) "
            f"meter={p['opening_meter']['count']}/{p['opening_meter']['unit']}:{p['opening_meter'].get('sym')} "
            f"norm_layers={p['normalized_layers']} {p['alignment_status']} {v_str} {g_str}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
