"""Align OMR measures to the printed measure zones of one page."""
from __future__ import annotations

import math
import mimetypes
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from statistics import median
from typing import Any

from edition_pipeline.edition_config import EditionConfig, load_edition_config

from .context_bundle import _element_dur_quarters
from .dsl import MEI, XML_ID

DEFAULT_MARGIN_THRESHOLD = 2.0
MERGED_DURATION_RATIO = 1.65
CLOSING_BARLINES = ("dbl", "end")


@dataclass(frozen=True)
class Step:
    op: str
    raw_index: int
    zone_index: int


@dataclass(frozen=True)
class Candidate:
    score: float
    steps: tuple[Step, ...]


@dataclass(frozen=True)
class Alignment:
    status: str
    candidates: tuple[Candidate, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def score_margin(self) -> float | None:
        if len(self.candidates) == 2:
            return self.candidates[0].score - self.candidates[1].score
        return None


@dataclass(frozen=True)
class _Bar:
    notes: int
    empty: bool
    duration: float
    baseline: float
    note_baseline: float
    score_start: bool
    raw_start: bool
    closing: bool
    raw_system_start: bool = False


@dataclass(frozen=True)
class _Zone:
    system: int
    first: bool
    last: bool
    width: int
    median_width: float

    @property
    def narrow_ending(self) -> bool:
        return self.last and self.width < min(360, 0.65 * self.median_width)

    @property
    def relative_width(self) -> float:
        width = self.width / max(1, self.median_width)
        return max(0.1, width - (0.18 if self.first else 0))


def iter_metered_measures(root: ET.Element, section: ET.Element, *, normalize_cut_time: bool = True) -> Iterator[tuple[ET.Element, Fraction]]:
    """Yield measures and active meter in quarter notes, including raw cut-time notation."""
    meter = Fraction(4)
    opening = root.find(f".//{MEI}score/{MEI}scoreDef")
    for child in ([opening] if opening is not None else []) + list(section):
        if child.tag == f"{MEI}scoreDef":
            sig = child.find(f".//{MEI}meterSig")
            attrs = sig.attrib if sig is not None else {
                "count": child.get("meter.count"),
                "unit": child.get("meter.unit"),
                "sym": child.get("meter.sym"),
            }
            if attrs.get("count") and attrs.get("unit"):
                try:
                    count = sum(int(part) for part in attrs["count"].split("+"))
                    unit = int(attrs["unit"])
                except ValueError:
                    continue
                if normalize_cut_time and attrs.get("sym") == "cut" and (count, unit) == (2, 2):
                    count = 4
                if count > 0 and unit > 0:
                    meter = Fraction(4 * count, unit)
        elif child.tag == f"{MEI}measure":
            yield child, meter


def measure_duration(measure: ET.Element, meter: Fraction) -> float:
    return float(max(
        (sum(_element_dur_quarters(event, meter) for event in layer)
         for layer in measure.iter(f"{MEI}layer")),
        default=0,
    ))


def _bar_features(root: ET.Element, section: ET.Element, *, normalize_cut_time: bool = True) -> list[_Bar]:
    starts: list[tuple[int, bool, bool, bool]] = []
    region = 0
    score_start = raw_start = raw_system_start = False
    for child in section:
        if child.tag == f"{MEI}scoreDef":
            region += 1
            score_start = True
        elif child.tag in (f"{MEI}sb", f"{MEI}pb"):
            raw_start = True
            raw_system_start |= child.tag == f"{MEI}sb"
        elif child.tag == f"{MEI}measure":
            starts.append((region, score_start, raw_start, raw_system_start))
            score_start = raw_start = raw_system_start = False

    metered = list(iter_metered_measures(root, section, normalize_cut_time=normalize_cut_time))
    durations = [measure_duration(m, meter) for m, meter in metered]
    notes = [sum(1 for _ in m.iter(f"{MEI}note")) for m, _ in metered]
    bars = []
    for i, ((m, meter), (region, score_start, raw_start, raw_system_start)) in enumerate(zip(metered, starts)):
        neighbors = [
            j for j in range(max(0, i - 4), min(len(metered), i + 5))
            if j != i and starts[j][0] == region
        ]
        local_durs = [durations[j] for j in neighbors if durations[j] > 0]
        local_notes = [notes[j] for j in neighbors if notes[j] > 0]
        bars.append(_Bar(
            notes[i],
            not notes[i] and not any(
                next(m.iter(f"{MEI}{tag}"), None) is not None for tag in ("rest", "mRest")
            ),
            durations[i],
            max(float(meter), median(local_durs) if local_durs else 0),
            median(local_notes) if local_notes else max(1, notes[i]),
            score_start,
            raw_start,
            m.get("right") in CLOSING_BARLINES,
            raw_system_start,
        ))
    return bars


def _match_score(bar: _Bar, first: _Zone, last: _Zone, following_score_def: bool) -> float:
    score = 0.0
    if bar.score_start:
        score += 5.0 if first.first else -9.0
    if bar.closing:
        score += 4.0 if last.last else (-1.0 if following_score_def else -7.0)
    if bar.raw_start:
        score += 1.0 if first.first else -0.4

    relative_notes = bar.notes / bar.note_baseline
    width = first.relative_width
    if first is not last:
        width += last.relative_width
    expected_width = (0.59 if first is last else 0.83) + 0.41 * math.sqrt(relative_notes)
    score -= 2.0 * abs(math.log(width / expected_width))
    return score


def _top_candidates(bars: list[_Bar], zones: list[_Zone]) -> tuple[Candidate, ...]:
    # The future score depends only on the two consumed counts. Each distinct
    # sequence of non-match steps determines exactly one full monotone path.
    # Canonicalize runs of omissions by consuming phantoms before dropped zones.
    # Swapping these two steps can otherwise count the same printed mapping twice.
    paths = {(0, 0, False): [Candidate(0.0, ())]}
    for i in range(len(bars) + 1):
        for j in range(len(zones) + 1):
            ordinary = paths.get((i, j, False), ())
            after_drop = paths.get((i, j, True), ())
            if not ordinary and not after_drop:
                continue
            bar = bars[i] if i < len(bars) else None
            zone = zones[j] if j < len(zones) else None
            next_zone = zones[j + 1] if j + 1 < len(zones) else None
            next_score_def = i + 1 < len(bars) and bars[i + 1].score_start
            transitions = []
            if bar is not None and zone is not None:
                duration_ratio = bar.duration / bar.baseline
                transitions.append((
                    "match", 1, 1, _match_score(bar, zone, zone, next_score_def)
                    - 1.6 * max(0, min(2.5, duration_ratio) - 1.4),
                ))
                if next_zone is not None and zone.system == next_zone.system:
                    duration_evidence = 5.5 * max(0, min(2.25, duration_ratio) - 1.25)
                    density_evidence = 3.2 * max(0, min(2.4, bar.notes / bar.note_baseline) - 1.25)
                    transitions.append((
                        "merged", 1, 2, _match_score(bar, zone, next_zone, next_score_def)
                        - 9.0 + duration_evidence + density_evidence,
                    ))
            if zone is not None:
                dropped_score = -12.0
                if zone.narrow_ending:
                    dropped_score = -7.8
                    if bar is not None and bar.score_start:
                        dropped_score += 4.5
                transitions.append(("dropped", 0, 1, dropped_score))
            if bar is not None and not bar.closing:
                # Retain low-scoring alternatives for diagnostics on split-staff
                # pages. The confidence gate independently bars removal of music.
                safe_phantom = bar.empty and i < len(bars) - 1 and not bar.score_start
                transitions.append(("phantom", 1, 0, -2.0 if safe_phantom else -24.0))

            for op, di, dj, score in transitions:
                step = Step(op, i, j)
                target = paths.setdefault((i + di, j + dj, op == "dropped"), [])
                prefixes = ordinary if op == "phantom" else (*ordinary, *after_drop)
                target.extend(Candidate(p.score + score, (*p.steps, step)) for p in prefixes)
                target.sort(key=lambda c: -c.score)
                del target[2:]
    completed = [
        c for after_drop in (False, True) for c in paths.get((len(bars), len(zones), after_drop), ())
    ]
    return tuple(sorted(completed, key=lambda c: -c.score)[:2])


def _check_exact_content_sanity(
    bars: list[_Bar], zones: list[_Zone], candidates: tuple[Candidate, ...] | None = None,
) -> list[str]:
    if not bars or len(bars) != len(zones):
        return []
    reasons = []
    if any(
        bar.closing and not zone.last and not (i + 1 < len(bars) and bars[i + 1].score_start)
        for i, (bar, zone) in enumerate(zip(bars, zones))
    ):
        reasons.append("exact_closing_barline_misaligned")
    if sum(bar.empty and not bar.closing for bar in bars) / len(bars) >= 0.30:
        reasons.append("exact_high_empty_measure_fraction")
    expected_widths = [0.59 + 0.41 * math.sqrt(bar.notes / bar.note_baseline) for bar in bars]
    relative_widths = [zone.relative_width for zone in zones]
    residuals = [abs(math.log(actual / expected)) for actual, expected in zip(relative_widths, expected_widths)]
    if sum(residuals) / len(bars) > 0.28:
        reasons.append("exact_width_density_mismatch")
    elif len(bars) >= 8:
        # A repaired @facs list can hide a one-bar shift even when the average
        # residual is modest. Compare both neighbors over the same interior
        # bars, leaving the unpaired endpoint out of each comparison.
        def density_loss(residual: float) -> float:
            return residual + 2 * residual ** 2

        for offset in (-1, 1):
            pairs = range(max(0, -offset), min(len(bars), len(bars) - offset))
            improvement = sum(
                density_loss(residuals[i]) - density_loss(
                    abs(math.log(relative_widths[i] / expected_widths[i + offset]))
                )
                for i in pairs
            ) / len(pairs)
            if improvement > 0.012:
                reasons.append("exact_width_density_offset")
                break
        else:
            rev_improvement = sum(
                density_loss(residuals[i]) - density_loss(
                    abs(math.log(relative_widths[i] / expected_widths[-1 - i]))
                )
                for i in range(len(bars))
            ) / len(bars)
            if rev_improvement > 0.012:
                reasons.append("exact_width_density_reversed")
    sys_starts = [i for i, zone in enumerate(zones) if i > 0 and zone.first]
    raw_breaks = sum(bar.raw_system_start for bar in bars[1:])
    if len(sys_starts) >= 3 and raw_breaks >= len(sys_starts) // 2:
        overlap = sum(bars[i].raw_start for i in sys_starts)
        if overlap / len(sys_starts) < 0.34:
            reasons.append("exact_system_break_mismatch")
    if candidates is None:
        candidates = _top_candidates(bars, zones)
    if candidates and any(step.op != "match" for step in candidates[0].steps):
        reasons.append("exact_beaten_by_dp")
    return reasons


def align_page(
    root: ET.Element,
    section: ET.Element,
    zone_systems: list[list[dict[str, Any]]],
    *,
    margin_threshold: float = DEFAULT_MARGIN_THRESHOLD,
    override: dict[str, Any] | None = None,
    normalize_cut_time: bool = True,
) -> Alignment:
    """Choose an exact, reviewed, or confidence-gated alignment for this page."""
    measures = section.findall(f"{MEI}measure")
    kept = [z for system in zone_systems for z in system]
    if override is not None:
        steps = validate_override(override, measures, zone_systems)
        return Alignment("aligned_override", (Candidate(0, steps),))

    zone_ids = [z["zone_id"] for z in kept]
    surface = root.find(f"{MEI}music/{MEI}facsimile/{MEI}surface")
    surface_zone_ids = {z.get(XML_ID) for z in surface.iter(f"{MEI}zone")} if surface is not None else set()
    exact_links = (surface is not None and surface.find(f"{MEI}graphic") is not None
            and zone_ids and len(zone_ids) == len(set(zone_ids)) and set(zone_ids) <= surface_zone_ids
            and [m.get("facs") for m in measures] == [f"#{zid}" for zid in zone_ids])

    bars = _bar_features(root, section, normalize_cut_time=normalize_cut_time)
    zones = []
    for s, system in enumerate(zone_systems):
        if not system:
            continue
        median_width = median(z["width"] for z in system)
        zones.extend(
            _Zone(s, j == 0, j == len(system) - 1, z["width"], median_width)
            for j, z in enumerate(system)
        )
    candidates = _top_candidates(bars, zones)
    sanity_reasons = _check_exact_content_sanity(bars, zones, candidates) if exact_links else []
    if exact_links and not sanity_reasons:
        steps = tuple(Step("match", i, i) for i in range(len(measures)))
        return Alignment("aligned_exact", (Candidate(0, steps),))

    reasons = []
    if sanity_reasons and candidates and all(step.op == "match" for step in candidates[0].steps):
        reasons.extend(sanity_reasons)
    delta = len(bars) - len(zones)
    if abs(delta) >= 3:
        reasons.append("absolute_measure_zone_delta_at_least_3")
    if not zones or len(zone_systems) <= 1:
        reasons.append("degenerate_zone_systems")
    if bars and sum(bar.empty and not bar.closing for bar in bars) / len(bars) >= 0.30:
        reasons.append("high_empty_measure_fraction")
    if not candidates:
        reasons.append("no_valid_alignment")
    else:
        if len(candidates) == 2 and candidates[0].score - candidates[1].score < margin_threshold:
            reasons.append("score_margin_below_threshold")
        if any(
            step.op == "phantom" and (
                not bars[step.raw_index].empty or step.raw_index == len(bars) - 1
                or bars[step.raw_index].score_start
            )
            for step in candidates[0].steps
        ):
            reasons.append("phantom_requires_manual_review")
    return Alignment(
        "needs_review" if reasons else "aligned_dp", candidates, tuple(dict.fromkeys([*sanity_reasons, *reasons])),
    )


def validate_override(
    override: dict[str, Any],
    measures: list[ET.Element],
    zone_systems: list[list[dict[str, Any]]],
) -> tuple[Step, ...]:
    """Validate a complete monotonic alignment, ignoring any untrusted OMR @facs."""
    if not isinstance(override, dict):
        raise ValueError("Alignment override must be an object")
    rows = override.get("zone_alignments")
    drops = override.get("drop_raw_measures")
    if not isinstance(rows, list) or not isinstance(drops, list):
        raise ValueError("Alignment override needs zone_alignments and drop_raw_measures lists")
    zones = [(z["zone_id"], s) for s, system in enumerate(zone_systems) for z in system]
    if (any(not isinstance(row, dict) for row in rows)
            or [row.get("zone_id") for row in rows] != [zid for zid, _ in zones]
            or len({zid for zid, _ in zones}) != len(zones)):
        raise ValueError("Alignment override must list every kept zone exactly once in printed order")

    numbers = [m.get("n") for m in measures]
    if None in numbers or len(set(numbers)) != len(numbers):
        raise ValueError("Alignment override requires unique raw measure numbers")

    def index(number: Any) -> int:
        if not isinstance(number, (str, int)) or isinstance(number, bool) or str(number) not in numbers:
            raise ValueError(f"Unknown raw_measure_n in alignment override: {number!r}")
        return numbers.index(str(number))

    dropped = [index(n) for n in drops]
    if len(set(dropped)) != len(dropped):
        raise ValueError("Alignment override repeats a drop_raw_measures entry")
    if not override.get("allow_drop_closing_barlines") and any(
        measures[i].get("right") in CLOSING_BARLINES for i in dropped
    ):
        raise ValueError("Alignment override cannot drop a measure with an end or double barline")
    dropped_set = set(dropped)
    steps = []
    i = j = 0
    while j < len(rows):
        row = rows[j]
        op = row.get("op")
        raw_n = row.get("raw_measure_n")
        if op == "dropped":
            if "raw_measure_n" not in row or raw_n is not None:
                raise ValueError("A dropped zone must have raw_measure_n: null")
            steps.append(Step(op, i, j))
            j += 1
            continue
        if op not in ("match", "merged_source"):
            raise ValueError(f"Unexpected alignment override operation: {op!r}")
        raw_index = index(raw_n)
        while i in dropped_set:
            steps.append(Step("phantom", i, j))
            i += 1
        if i != raw_index:
            raise ValueError("Alignment override must consume each raw measure once and in order")
        if op == "merged_source":
            if (j + 1 == len(rows) or zones[j][1] != zones[j + 1][1]
                    or rows[j + 1].get("op") != "merged_continuation"
                    or index(rows[j + 1].get("raw_measure_n")) != raw_index):
                raise ValueError("merged_source must be followed by its merged_continuation in the same system")
            steps.append(Step("merged", i, j))
            j += 2
        else:
            steps.append(Step(op, i, j))
            j += 1
        i += 1
    while i in dropped_set:
        steps.append(Step("phantom", i, j))
        i += 1
    if i != len(measures):
        raise ValueError("Alignment override leaves raw measures unaccounted for")
    return tuple(steps)


def normalize_facsimile(
    root: ET.Element,
    annotation_root: ET.Element,
    zone_systems: list[list[dict[str, Any]]],
    bsb_stem: str,
    page_num: int,
    *,
    edition_config: EditionConfig | None = None,
) -> str:
    """Use the annotation image and kept printed zones for the page's primary surface."""
    cfg = edition_config or load_edition_config()
    music = root.find(f"{MEI}music")
    facsimile = music.find(f"{MEI}facsimile")
    if facsimile is None:
        facsimile = ET.Element(f"{MEI}facsimile")
        music.insert(list(music).index(music.find(f"{MEI}body")), facsimile)
    surface = facsimile.find(f"{MEI}surface")
    if surface is None:
        surface = ET.SubElement(facsimile, f"{MEI}surface")
    graphic = surface.find(f"{MEI}graphic")
    if graphic is None:
        graphic = ET.Element(f"{MEI}graphic")
        surface.insert(0, graphic)
    annotation_graphic = annotation_root.find(f".//{MEI}graphic")
    if annotation_graphic is None or not all(annotation_graphic.get(k) for k in ("width", "height")):
        raise ValueError(f"{bsb_stem}: measure annotations must specify graphic width and height")
    zones = [z for system in zone_systems for z in system]
    width = int(annotation_graphic.get("width"))
    height = int(annotation_graphic.get("height"))
    surface_id = surface.get(XML_ID, f"surface_{bsb_stem}")
    surface.attrib.update({
        XML_ID: surface_id,
        "n": "1",
        "corresp": cfg.iiif_canvas_uri(page_num),
        "ulx": "0", "uly": "0",
        "lrx": str(max([width, *(z["lrx"] for z in zones)])),
        "lry": str(max([height, *(z["lry"] for z in zones)])),
    })
    graphic.attrib.update({
        "target": cfg.iiif_image_uri(bsb_stem, width),
        "mimetype": mimetypes.guess_type(f"scan{cfg.source.image_ext}")[0] or "application/octet-stream", "width": str(width), "height": str(height),
    })
    kept_ids = {z["zone_id"] for z in zones}
    for parent in list(surface.iter()):
        for z in list(parent.findall(f"{MEI}zone")):
            if z.get("type") in (None, "measure") or z.get(XML_ID) in kept_ids:
                parent.remove(z)
    for z in zones:
        ET.SubElement(surface, f"{MEI}zone", {
            XML_ID: z["zone_id"], "type": "measure",
            **{axis: str(z[axis]) for axis in ("ulx", "uly", "lrx", "lry")},
        })
    return surface_id


def _staff_numbers(score_def: ET.Element | None) -> tuple[str, ...]:
    if score_def is None:
        return ()
    return tuple(dict.fromkeys(
        s.get("n") for s in score_def.iter(f"{MEI}staffDef") if s.get("n")
    ))


def _placeholder(
    stem: str, zone_id: str, staff_numbers: tuple[str, ...],
) -> ET.Element:
    suffix = f"{stem}_{zone_id}"
    measure = ET.Element(f"{MEI}measure", {XML_ID: f"m_placeholder_{suffix}", "type": "omr-placeholder"})
    for n in staff_numbers:
        staff = ET.SubElement(measure, f"{MEI}staff", {"n": n})
        layer = ET.SubElement(staff, f"{MEI}layer", {"n": "1"})
        ET.SubElement(layer, f"{MEI}mRest", {XML_ID: f"mrest_ph_{suffix}_s{n}"})
    return measure


def apply_alignment(
    root: ET.Element,
    section: ET.Element,
    zone_systems: list[list[dict[str, Any]]],
    candidate: Candidate,
    bsb_stem: str,
) -> int:
    """Apply a complete alignment while retaining the identities of surviving raw bars."""
    raw_measures = section.findall(f"{MEI}measure")
    raw_numbers = [m.get("n", "") for m in raw_measures]
    zones = [(z, s) for s, system in enumerate(zone_systems) for z in system]
    placeholders = 0
    removed_ids: set[str] = set()
    kept = [step for step in candidate.steps if step.op in ("match", "merged")]
    next_kept = iter(kept)
    following = next(next_kept, None)
    previous: ET.Element | None = None

    def annotate(j: int, m: ET.Element, raw_index: int | None, op: str, pair: str | None = None):
        z, _ = zones[j]
        m.set("facs", f"#{z['zone_id']}")
        m.set("n", str(j + 1))
        z.update({
            "measure_id": m.get(XML_ID, ""),
            "measure_n": m.get("n"),
            "raw_measure_id": raw_measures[raw_index].get(XML_ID) if raw_index is not None else None,
            "raw_measure_n": raw_numbers[raw_index] if raw_index is not None else None,
            "alignment_op": op,
            "omr_dropped": op == "dropped",
            "omr_merged_source": op == "merged_source",
            "omr_merged_continuation": op == "merged_continuation",
            "paired_measure_id": pair,
        })

    def placeholder_at(j: int, position: int) -> ET.Element:
        nonlocal placeholders
        staff_numbers = _staff_numbers(root.find(f".//{MEI}score/{MEI}scoreDef")) or ("1", "2")
        for child in list(section)[:position]:
            if child.tag == f"{MEI}scoreDef":
                staff_numbers = _staff_numbers(child) or staff_numbers
        measure = _placeholder(bsb_stem, zones[j][0]["zone_id"], staff_numbers)
        section.insert(position, measure)
        placeholders += 1
        return measure

    for step in candidate.steps:
        i, j = step.raw_index, step.zone_index
        if step.op == "dropped":
            children = list(section)
            end = children.index(raw_measures[following.raw_index]) if following else len(children)
            begin = children.index(previous) + 1 if previous is not None else 0
            # A missing closing bar precedes the next system's scoreDef.
            same_system = following is not None and zones[j][1] == zones[following.zone_index][1]
            position = end if same_system else next(
                (k for k in range(begin, end) if children[k].tag == f"{MEI}scoreDef"), end,
            )
            previous = placeholder_at(j, position)
            annotate(j, previous, None, "dropped")
            continue

        measure = raw_measures[i]
        if step.op == "phantom":
            removed_ids.update(el.get(XML_ID) for el in measure.iter() if el.get(XML_ID))
            section.remove(measure)
            continue

        previous = measure
        following = next(next_kept, None)
        if step.op == "merged":
            continuation = placeholder_at(j + 1, list(section).index(measure) + 1)
            if measure.get("right") in CLOSING_BARLINES:
                continuation.set("right", measure.attrib.pop("right"))
            annotate(j, measure, i, "merged_source", continuation.get(XML_ID))
            annotate(j + 1, continuation, i, "merged_continuation", measure.get(XML_ID))
            previous = continuation
        else:
            annotate(j, measure, i, "match")

    if removed_ids:
        for parent in root.iter():
            for child in list(parent):
                if any(child.get(attr, "").removeprefix("#") in removed_ids for attr in ("startid", "endid")):
                    parent.remove(child)
                elif child.get("plist"):
                    links = child.get("plist").split()
                    retained = [link for link in links if link.removeprefix("#") not in removed_ids]
                    if retained != links:
                        if retained:
                            child.set("plist", " ".join(retained))
                        else:
                            child.attrib.pop("plist")
    return placeholders
