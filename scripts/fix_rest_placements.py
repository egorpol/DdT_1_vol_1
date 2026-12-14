#!/usr/bin/env python3
"""Optimize vertical (@loc) and horizontal (@ho) rest placements in Scheidt MEI files.

Two-pass Verovio 6.4.1 SVG geometry optimizer:
  1. Horizontal centering (@ho) of half-bar rests when another voice moves inside
     that half-bar (matching Breitkopf & Härtel's DdT 1892 engraving):
       - <rest dur="1"/> at onset 0 or 4 in 4/2 (cut time)
       - <rest dur="2"/> at onset 0 or 2 in 4/4 (common time)
  2. Vertical placement (@loc, clef-independent) of stacked <mRest/> and
     polyphonic <mRest/> / <rest> elements so rests stay cleanly inside the
     5-line staff near the musical center without colliding with opposing-layer
     or cross-staff ink (noteheads, stems, beams, accidentals, ledger lines,
     dots, slurs, clefs, or simultaneous rests).

Rests that already carry explicit @ploc/@oloc or cross-staff @staff attributes
keep their hand-authored vertical placement untouched.

Usage:
    LC_NUMERIC=C .venv/bin/python scripts/fix_rest_placements.py FILE.mei [--in-place] [--out OUT.mei] [--json-out REPORT.json]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Iterable

from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ai_editorial_loop.locale_guard import ensure_c_locale

ensure_c_locale()
import verovio  # noqa: E402

MEI_NS = "http://www.music-encoding.org/ns/mei"
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
NS_M = {"m": MEI_NS}

# Match site/viewer.js VEROVIO_OPTIONS so horizontal centering aligns to the viewer.
VIEWER_VEROVIO_OPTIONS = {
    "breaks": "encoded",
    "adjustPageHeight": True,
    "footer": "none",
    "svgViewBox": True,
    "condense": "none",
    "scale": 35,
    "pageWidth": 2800,
    "pageMarginLeft": 120,
    "pageMarginRight": 70,
    "spacingLinear": 0.28,
    "spacingNonLinear": 0.6,
    "spacingStaff": 14,
    "spacingBraceGroup": 16,
    "dynamDist": 1.5,
    "minLastJustification": 0,
}

DUR_Q = {
    "long": Fraction(16),
    "breve": Fraction(8),
    "1": Fraction(4),
    "2": Fraction(2),
    "4": Fraction(1),
    "8": Fraction(1, 2),
    "16": Fraction(1, 4),
    "32": Fraction(1, 8),
    "64": Fraction(1, 16),
}

_TR_SCALE_RE = re.compile(
    r"translate\(\s*([-0-9.eE+]+)\s*,\s*([-0-9.eE+]+)\s*\)"
    r"(?:\s*scale\(\s*([-0-9.eE+]+)\s*,\s*([-0-9.eE+]+)\s*\))?"
)
_PATH_TOKEN_RE = re.compile(r"[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")

BBox = tuple[float, float, float, float]  # (xmin, ymin, xmax, ymax)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_svg_path_bbox(d: str, flip_y: bool = False) -> BBox | None:
    """Compute a tight point-hull bounding box for an SVG path d-string."""
    tokens = _PATH_TOKEN_RE.findall(d)
    if not tokens:
        return None
    xs: list[float] = []
    ys: list[float] = []
    cx = cy = 0.0
    sx = sy = 0.0
    i = 0
    cmd = ""

    def record(x: float, y: float) -> None:
        xs.append(x)
        ys.append(-y if flip_y else y)

    def read_num() -> float:
        nonlocal i
        v = float(tokens[i])
        i += 1
        return v

    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
            if cmd in ("Z", "z"):
                cx, cy = sx, sy
                continue
        if not cmd:
            break
        if cmd == "M":
            cx, cy = read_num(), read_num()
            sx, sy = cx, cy
            record(cx, cy)
            cmd = "L"
        elif cmd == "m":
            cx += read_num()
            cy += read_num()
            sx, sy = cx, cy
            record(cx, cy)
            cmd = "l"
        elif cmd == "L":
            cx, cy = read_num(), read_num()
            record(cx, cy)
        elif cmd == "l":
            cx += read_num()
            cy += read_num()
            record(cx, cy)
        elif cmd == "H":
            cx = read_num()
            record(cx, cy)
        elif cmd == "h":
            cx += read_num()
            record(cx, cy)
        elif cmd == "V":
            cy = read_num()
            record(cx, cy)
        elif cmd == "v":
            cy += read_num()
            record(cx, cy)
        elif cmd == "C":
            x1, y1 = read_num(), read_num()
            x2, y2 = read_num(), read_num()
            x3, y3 = read_num(), read_num()
            record(x1, y1)
            record(x2, y2)
            record(x3, y3)
            cx, cy = x3, y3
        elif cmd == "c":
            dx1, dy1 = read_num(), read_num()
            dx2, dy2 = read_num(), read_num()
            dx3, dy3 = read_num(), read_num()
            record(cx + dx1, cy + dy1)
            record(cx + dx2, cy + dy2)
            cx += dx3
            cy += dy3
            record(cx, cy)
        elif cmd == "S":
            x2, y2 = read_num(), read_num()
            x3, y3 = read_num(), read_num()
            record(x2, y2)
            record(x3, y3)
            cx, cy = x3, y3
        elif cmd == "s":
            dx2, dy2 = read_num(), read_num()
            dx3, dy3 = read_num(), read_num()
            record(cx + dx2, cy + dy2)
            cx += dx3
            cy += dy3
            record(cx, cy)
        elif cmd == "Q":
            x1, y1 = read_num(), read_num()
            x2, y2 = read_num(), read_num()
            record(x1, y1)
            record(x2, y2)
            cx, cy = x2, y2
        elif cmd == "q":
            dx1, dy1 = read_num(), read_num()
            dx2, dy2 = read_num(), read_num()
            record(cx + dx1, cy + dy1)
            cx += dx2
            cy += dy2
            record(cx, cy)
        elif cmd == "T":
            cx, cy = read_num(), read_num()
            record(cx, cy)
        elif cmd == "t":
            cx += read_num()
            cy += read_num()
            record(cx, cy)
        elif cmd in ("A", "a"):
            _rx, _ry, _rot, _la, _sw = read_num(), read_num(), read_num(), read_num(), read_num()
            if cmd == "A":
                cx, cy = read_num(), read_num()
            else:
                cx += read_num()
                cy += read_num()
            record(cx, cy)
        else:
            break
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _parse_defs_bboxes(svg_root: etree._Element) -> dict[str, BBox]:
    """Return {symbol_id: (xmin, ymin, xmax, ymax)} in unscaled symbol units (y downward)."""
    bboxes: dict[str, BBox] = {}
    defs = svg_root.find(f".//{{{SVG_NS}}}defs")
    if defs is None:
        return bboxes
    for sym in defs:
        sid = sym.get("id")
        if not sid:
            continue
        boxes: list[BBox] = []
        for path in sym.iter(f"{{{SVG_NS}}}path"):
            d = path.get("d")
            if not d:
                continue
            tr = path.get("transform", "")
            flip_y = "scale(1,-1)" in tr.replace(" ", "")
            bb = _parse_svg_path_bbox(d, flip_y=flip_y)
            if bb is not None:
                boxes.append(bb)
        if boxes:
            bboxes[sid] = (
                min(b[0] for b in boxes),
                min(b[1] for b in boxes),
                max(b[2] for b in boxes),
                max(b[3] for b in boxes),
            )
    return bboxes


def _use_bbox(use_el: etree._Element, defs_boxes: dict[str, BBox]) -> tuple[BBox, float, float, str] | None:
    """Return ((xmin, ymin, xmax, ymax), tx, ty, glyph_code) for a <use> element."""
    href = use_el.get(f"{{{XLINK_NS}}}href") or use_el.get("href") or ""
    sid = href.lstrip("#")
    tr = use_el.get("transform", "")
    m = _TR_SCALE_RE.search(tr)
    if not m:
        return None
    tx, ty = float(m.group(1)), float(m.group(2))
    sx = float(m.group(3)) if m.group(3) is not None else 1.0
    sy = float(m.group(4)) if m.group(4) is not None else 1.0
    base = defs_boxes.get(sid)
    glyph_code = sid.split("-", 1)[0]
    if base is None:
        return ((tx, ty, tx, ty), tx, ty, glyph_code)
    x0, x1 = tx + base[0] * sx, tx + base[2] * sx
    y0, y1 = ty + base[1] * sy, ty + base[3] * sy
    return ((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)), tx, ty, glyph_code)


def _polygon_bbox(poly_el: etree._Element) -> BBox | None:
    pts = poly_el.get("points", "").replace(",", " ").split()
    if len(pts) < 4:
        return None
    vals = [float(v) for v in pts]
    xs = vals[0::2]
    ys = vals[1::2]
    return (min(xs), min(ys), max(xs), max(ys))


@dataclass
class InkItem:
    bbox: BBox
    owner_id: str | None
    kind: str  # "notehead", "stem", "beam", "accid", "rest", "other"
    staff_n: str | None
    layer_n: str | None


@dataclass
class StaffGeom:
    staff_n: str
    line_ys: list[float]  # 5 lines sorted top (line 5) to bottom (line 1)
    x0: float
    x1: float

    @property
    def sp(self) -> float:
        return (self.line_ys[4] - self.line_ys[0]) / 4.0

    @property
    def mid_y(self) -> float:
        return self.line_ys[2]

    def y_for_loc(self, loc: float) -> float:
        """Convert MEI @loc (0=line1..4=line3..8=line5) to SVG y coordinate."""
        return self.mid_y + (4.0 - loc) * 0.5 * self.sp

    def loc_for_y(self, y: float) -> float:
        return 4.0 - (y - self.mid_y) / (0.5 * self.sp)


@dataclass
class RestRenderInfo:
    elem_id: str
    measure_id: str
    staff_n: str
    bbox: BBox
    tx: float
    ty: float
    glyph_code: str
    raw_sym_box: BBox
    sx: float
    sy: float


@dataclass
class MeasureRenderInfo:
    measure_id: str
    staves: dict[str, StaffGeom]
    rests: dict[str, RestRenderInfo]
    event_xs: dict[str, tuple[float, float]]  # elem_id -> (xmin, xmax) of notehead/chord/rest
    ink: list[InkItem]


def _render_and_extract(mei_bytes: bytes) -> dict[str, MeasureRenderInfo]:
    """Render MEI with Verovio 6.4.1 and extract per-measure geometry."""
    ensure_c_locale()
    verovio.enableLog(verovio.LOG_OFF)
    tk = verovio.toolkit()
    tk.setOptions(VIEWER_VEROVIO_OPTIONS)
    tk.loadData(mei_bytes.decode("utf-8"))
    n_pages = tk.getPageCount()
    measures: dict[str, MeasureRenderInfo] = {}

    for page in range(1, n_pages + 1):
        svg_root = etree.fromstring(tk.renderToSVG(page).encode("utf-8"))
        defs_boxes = _parse_defs_bboxes(svg_root)

        for m_g in svg_root.findall(f".//{{{SVG_NS}}}g[@class='measure']"):
            mid = m_g.get("id")
            if not mid:
                continue
            staves: dict[str, StaffGeom] = {}
            rests: dict[str, RestRenderInfo] = {}
            event_xs: dict[str, tuple[float, float]] = {}
            ink: list[InkItem] = []

            staff_gs = m_g.findall(f"{{{SVG_NS}}}g[@class='staff']")
            for s_idx, st_g in enumerate(staff_gs, 1):
                sn = str(s_idx)
                ys: list[float] = []
                xs: list[float] = []
                for p_el in st_g.findall(f"{{{SVG_NS}}}path"):
                    d = p_el.get("d", "")
                    parts = d.replace("M", "").replace("L", " ").split()
                    if len(parts) >= 4:
                        try:
                            x1, y1, x2, y2 = float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3])
                            if abs(y1 - y2) < 1.0:
                                ys.append(y1)
                                xs.extend([x1, x2])
                        except ValueError:
                            pass
                if len(ys) >= 5:
                    staves[sn] = StaffGeom(
                        staff_n=sn,
                        line_ys=sorted(ys)[:5],
                        x0=min(xs),
                        x1=max(xs),
                    )

            # Walk all graphic children inside measure (excluding staff lines and barlines)
            def walk(
                node: etree._Element,
                cur_staff: str | None,
                cur_layer: str | None,
                cur_owner: str | None,
                cur_kind: str,
            ) -> None:
                cls = (node.get("class") or "").split()
                tag = _local(node.tag)
                nid = node.get("id")

                if tag == "g":
                    if "barLine" in cls or "mNum" in cls:
                        return
                    if "staff" in cls:
                        # determine staff index among direct staff children of measure
                        if node in staff_gs:
                            cur_staff = str(staff_gs.index(node) + 1)
                    if "layer" in cls and cur_staff is not None:
                        # determine layer index within parent staff
                        parent = node.getparent()
                        if parent is not None:
                            lyrs = [c for c in parent if _local(c.tag) == "g" and "layer" in (c.get("class") or "").split()]
                            if node in lyrs:
                                cur_layer = str(lyrs.index(node) + 1)
                    if "note" in cls or "chord" in cls or "rest" in cls or "mRest" in cls:
                        if nid:
                            cur_owner = nid
                    if "notehead" in cls:
                        cur_kind = "notehead"
                    elif "stem" in cls:
                        cur_kind = "stem"
                    elif "beam" in cls:
                        cur_kind = "beam"
                    elif "accid" in cls:
                        cur_kind = "accid"
                    elif "rest" in cls or "mRest" in cls:
                        cur_kind = "rest"
                    elif "ledgerLines" in cls:
                        cur_kind = "ledger"
                    elif "slur" in cls or "tie" in cls:
                        cur_kind = "curve"
                    elif "dots" in cls:
                        cur_kind = "dots"
                    elif "clef" in cls or "keySig" in cls or "meterSig" in cls:
                        cur_kind = "clef"

                    if ("rest" in cls or "mRest" in cls) and nid and cur_staff is not None:
                        use = node.find(f".//{{{SVG_NS}}}use")
                        if use is not None:
                            ub = _use_bbox(use, defs_boxes)
                            if ub is not None:
                                bbox, tx, ty, glyph_code = ub
                                href = (use.get(f"{{{XLINK_NS}}}href") or use.get("href") or "").lstrip("#")
                                raw_box = defs_boxes.get(href, (0.0, 0.0, 0.0, 0.0))
                                m = _TR_SCALE_RE.search(use.get("transform", ""))
                                sx = float(m.group(3)) if (m and m.group(3) is not None) else 1.0
                                sy = float(m.group(4)) if (m and m.group(4) is not None) else 1.0
                                rests[nid] = RestRenderInfo(
                                    elem_id=nid,
                                    measure_id=mid,
                                    staff_n=cur_staff,
                                    bbox=bbox,
                                    tx=tx,
                                    ty=ty,
                                    glyph_code=glyph_code,
                                    raw_sym_box=raw_box,
                                    sx=sx,
                                    sy=sy,
                                )
                                event_xs[nid] = (bbox[0], bbox[2])

                    for ch in node:
                        walk(ch, cur_staff, cur_layer, cur_owner, cur_kind)
                    return

                # Skip direct staff line paths under <g class="staff">
                if tag == "path":
                    parent = node.getparent()
                    if parent is not None and "staff" in (parent.get("class") or "").split():
                        return
                    d = node.get("d")
                    if d:
                        bb = _parse_svg_path_bbox(d, flip_y=False)
                        if bb is not None:
                            sw = float(node.get("stroke-width") or "0") * 0.5
                            bb = (bb[0] - sw, bb[1] - sw, bb[2] + sw, bb[3] + sw)
                            ink.append(InkItem(bb, cur_owner, cur_kind, cur_staff, cur_layer))
                elif tag == "polygon":
                    bb = _polygon_bbox(node)
                    if bb is not None:
                        ink.append(InkItem(bb, cur_owner, cur_kind, cur_staff, cur_layer))
                elif tag == "rect":
                    try:
                        x = float(node.get("x", "0"))
                        y = float(node.get("y", "0"))
                        w = float(node.get("width", "0"))
                        h = float(node.get("height", "0"))
                        ink.append(InkItem((x, y, x + w, y + h), cur_owner, cur_kind, cur_staff, cur_layer))
                    except ValueError:
                        pass
                elif tag == "use":
                    ub = _use_bbox(node, defs_boxes)
                    if ub is not None:
                        bb = ub[0]
                        ink.append(InkItem(bb, cur_owner, cur_kind, cur_staff, cur_layer))
                        if cur_kind == "notehead" and cur_owner:
                            if cur_owner in event_xs:
                                ex0, ex1 = event_xs[cur_owner]
                                event_xs[cur_owner] = (min(ex0, bb[0]), max(ex1, bb[2]))
                            else:
                                event_xs[cur_owner] = (bb[0], bb[2])

            walk(m_g, None, None, None, "other")
            measures[mid] = MeasureRenderInfo(
                measure_id=mid,
                staves=staves,
                rests=rests,
                event_xs=event_xs,
                ink=ink,
            )

    return measures


def _elem_dur_q(el: etree._Element) -> Fraction:
    tag = _local(el.tag)
    if tag in ("note", "rest", "space", "chord"):
        d = DUR_Q.get(el.get("dur") or "", Fraction(0))
        dots = int(el.get("dots") or "0")
        if dots == 1:
            d = d * Fraction(3, 2)
        elif dots == 2:
            d = d * Fraction(7, 4)
        return d
    if tag == "beam":
        return sum((_elem_dur_q(c) for c in el), Fraction(0))
    if tag == "tuplet":
        num = int(el.get("num") or "3")
        nb = int(el.get("numbase") or "2")
        return sum((_elem_dur_q(c) for c in el), Fraction(0)) * Fraction(nb, num)
    return Fraction(0)


def _layer_events(layer: etree._Element) -> list[tuple[Fraction, Fraction, str, etree._Element]]:
    """Return [(onset_q, dur_q, tag, element), ...] for rhythmic items in a layer."""
    out: list[tuple[Fraction, Fraction, str, etree._Element]] = []
    t = Fraction(0)

    def walk(container: etree._Element, scale: Fraction = Fraction(1)) -> None:
        nonlocal t
        for c in container:
            tag = _local(c.tag)
            if tag in ("note", "rest", "space", "chord"):
                d = _elem_dur_q(c) * scale
                out.append((t, d, tag, c))
                t += d
            elif tag == "beam":
                walk(c, scale)
            elif tag == "tuplet":
                num = int(c.get("num") or "3")
                nb = int(c.get("numbase") or "2")
                walk(c, scale * Fraction(nb, num))

    walk(layer)
    return out


def _boxes_overlap(a: BBox, b: BBox, pad_x: float = 0.0, pad_y: float = 0.0) -> bool:
    return not (
        a[2] + pad_x <= b[0]
        or b[2] + pad_x <= a[0]
        or a[3] + pad_y <= b[1]
        or b[3] + pad_y <= a[1]
    )


def _rest_bbox_at_loc(rinfo: RestRenderInfo, geom: StaffGeom, loc: int) -> BBox:
    """Predict the exact Verovio SVG bounding box of a rest/mRest if given @loc."""
    # Empirically verified on Verovio 6.4.1:
    # - For #E4E2 (breve mRest in 4/2), anchor y = mid_y + (6 - loc) * 0.5 * sp
    #   (so loc=8 -> anchor on line 4 [delta=-1.0], bar spans line 4..5 [space 4];
    #       loc=2 -> anchor on line 1 [delta=+2.0], bar spans line 1..2 [space 1]).
    # - For all other rests (#E4E3 whole, #E4E4 half, #E4E5 quarter, #E4E6 eighth,
    #   #E4E7 sixteenth, #E4E8 32nd), anchor y = mid_y + (4 - loc) * 0.5 * sp.
    if rinfo.glyph_code == "E4E2":
        ty = geom.mid_y + (6.0 - loc) * 0.5 * geom.sp
    else:
        ty = geom.y_for_loc(float(loc))
    x0 = rinfo.tx + rinfo.raw_sym_box[0] * rinfo.sx
    x1 = rinfo.tx + rinfo.raw_sym_box[2] * rinfo.sx
    y0 = ty + rinfo.raw_sym_box[1] * rinfo.sy
    y1 = ty + rinfo.raw_sym_box[3] * rinfo.sy
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _default_loc_candidates(tag: str, dur: str | None, glyph_code: str, layer_n: str) -> list[int]:
    """Return preferred @loc candidates (in-staff first, stepping gently outward)."""
    is_upper = layer_n == "1"
    if tag == "mRest":
        if glyph_code == "E4E2":  # 4/2 breve rest filling [loc-2, loc]
            if is_upper:
                return [8, 6, 4, 10, 12, 14, 16]
            return [2, 4, 6, 0, -2, -4, -6]
        # 4/4 whole rest hanging below line loc
        if is_upper:
            return [6, 8, 4, 10, 12, 14]
        return [2, 4, 6, 0, -2, -4, -6]
    if dur == "1":  # whole rest, even loc (sits on/hangs from staff lines)
        if is_upper:
            return [6, 8, 4, 10, 12, 14]
        return [2, 4, 0, -2, -4, -6]
    if dur == "2":  # half rest, sits ON line loc, even loc
        if is_upper:
            return [4, 6, 8, 10, 12, 14]
        return [2, 4, 0, -2, -4, -6]
    # Quarter / eighth / 16th / 32nd rests (centered on loc)
    if is_upper:
        return [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]
    return [4, 3, 2, 1, 0, -1, -2, -3, -4, -5, -6]


def optimize_rest_placements(
    mei_path: Path,
    *,
    horizontal: bool = True,
    vertical: bool = True,
) -> tuple[bytes, dict]:
    """Run two-pass horizontal + vertical rest placement optimization on an MEI file."""
    parser = etree.XMLParser(remove_blank_text=False)
    tree = etree.parse(str(mei_path), parser)
    root = tree.getroot()

    # Track active meter per measure
    meter_by_measure: dict[str, tuple[str, str]] = {}
    cur_meter = ("4", "2")
    for el in root.iter():
        t = _local(el.tag)
        if t == "meterSig":
            c, u = el.get("count"), el.get("unit")
            if c and u:
                cur_meter = (c, u)
        elif t == "scoreDef":
            c, u = el.get("meter.count"), el.get("meter.unit")
            if c and u:
                cur_meter = (c, u)
        elif t == "measure":
            mid = el.get(XML_ID)
            if mid:
                meter_by_measure[mid] = cur_meter

    # Measure-level metadata
    measure_els: dict[str, etree._Element] = {
        m.get(XML_ID): m for m in root.findall(".//m:measure", NS_M) if m.get(XML_ID)
    }

    # Build per-measure temporal event intervals for accurate voice-ordering on held notes
    measure_layer_intervals: dict[str, dict[tuple[str, str], list[tuple[Fraction, Fraction, str, str]]]] = {}
    for mid, m_el in measure_els.items():
        by_sl: dict[tuple[str, str], list[tuple[Fraction, Fraction, str, str]]] = {}
        for st in m_el.findall("m:staff", NS_M):
            sn = st.get("n") or ""
            for lyr in st.findall("m:layer", NS_M):
                ln = lyr.get("n") or ""
                evs = []
                for on, dur, tag, cel in _layer_events(lyr):
                    cid = cel.get(XML_ID) or ""
                    evs.append((on, on + dur, tag, cid))
                by_sl[(sn, ln)] = evs
        measure_layer_intervals[mid] = by_sl

    ho_edits: list[dict] = []
    loc_edits: list[dict] = []

    # ------------------------------------------------------------------
    # Pass 1: Horizontal centering (@ho) on half-bar rests
    # ------------------------------------------------------------------
    if horizontal:
        # Remove any prior @ho on eligible half-bar rests before baseline render
        # so re-running the script is strictly idempotent.
        eligible_rests: list[tuple[str, str, str, Fraction, Fraction, etree._Element]] = []
        measure_all_onsets: dict[str, list[tuple[Fraction, str]]] = {}

        for mid, m_el in measure_els.items():
            meter = meter_by_measure.get(mid, ("4", "2"))
            if meter == ("4", "2"):
                half_q = Fraction(4)
                target_dur = "1"
            elif meter == ("4", "4"):
                half_q = Fraction(2)
                target_dur = "2"
            else:
                continue

            onsets_with_ids: list[tuple[Fraction, str]] = []
            candidates_here: list[tuple[str, str, Fraction, Fraction, etree._Element]] = []
            for st in m_el.findall("m:staff", NS_M):
                sn = st.get("n") or ""
                for lyr in st.findall("m:layer", NS_M):
                    ln = lyr.get("n") or ""
                    for on, dur, tag, cel in _layer_events(lyr):
                        cid = cel.get(XML_ID)
                        if cid and tag in ("note", "chord", "rest"):
                            onsets_with_ids.append((on, cid))
                        if (
                            tag == "rest"
                            and cel.get("dur") == target_dur
                            and not cel.get("dots")
                            and cel.get("staff") is None
                            and on in (Fraction(0), half_q)
                        ):
                            candidates_here.append((sn, ln, on, dur, cel))
            measure_all_onsets[mid] = onsets_with_ids
            onset_set = {o for o, _ in onsets_with_ids}
            for sn, ln, on, dur, cel in candidates_here:
                if any(on < o < on + dur for o in onset_set):
                    if "ho" in cel.attrib:
                        del cel.attrib["ho"]
                    eligible_rests.append((mid, sn, ln, on, dur, cel))

        base_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
        base_render = _render_and_extract(base_bytes)

        for mid, sn, ln, on, dur, cel in eligible_rests:
            rid = cel.get(XML_ID)
            mrender = base_render.get(mid)
            if not rid or mrender is None:
                continue
            rinfo = mrender.rests.get(rid)
            geom = mrender.staves.get(sn)
            if rinfo is None or geom is None:
                continue

            sp = geom.sp
            rest_w = rinfo.bbox[2] - rinfo.bbox[0]
            half_end = on + dur

            onsets = measure_all_onsets.get(mid, [])
            # Start x of this half-bar = leftmost notehead/rest x at onset `on`
            at_start = [
                mrender.event_xs[cid][0]
                for o, cid in onsets
                if o == on and cid in mrender.event_xs
            ]
            span_left = min(at_start) if at_start else rinfo.bbox[0]

            if on == 0:
                # Half 1: ends at leftmost event with onset >= half_end (beat 3)
                at_next = [
                    mrender.event_xs[cid][0]
                    for o, cid in onsets
                    if o >= half_end and cid in mrender.event_xs
                ]
                span_right = min(at_next) if at_next else geom.x1
                # Leave natural breathing room before beat 3's column
                visual_right = span_right - 0.5 * sp
                max_x = span_right - rest_w - 0.6 * sp
            else:
                # Half 2: ends at right barline
                span_right = geom.x1
                visual_right = span_right
                max_x = span_right - rest_w - 0.8 * sp

            if visual_right <= span_left + rest_w:
                continue

            target_x = 0.5 * (span_left + visual_right) - 0.5 * rest_w
            target_x = min(target_x, max_x)
            dx_svg = target_x - rinfo.bbox[0]
            ho_vu = round(dx_svg / (0.5 * sp), 1)
            if ho_vu >= 0.8:
                cel.set("ho", f"{ho_vu:.1f}".rstrip("0").rstrip("."))
                ho_edits.append({
                    "measure_id": mid,
                    "measure_n": measure_els[mid].get("n"),
                    "staff": sn,
                    "layer": ln,
                    "rest_id": rid,
                    "dur": cel.get("dur"),
                    "onset_q": float(on),
                    "ho": cel.get("ho"),
                })

    # ------------------------------------------------------------------
    # Pass 2: Vertical placement (@loc) after @ho is applied
    # ------------------------------------------------------------------
    if vertical:
        # Clear any previously computed @loc on managed rests (preserving @ploc/@oloc and cross-staff)
        # so re-running is strictly idempotent.
        for m_el in measure_els.values():
            for st in m_el.findall("m:staff", NS_M):
                layers = st.findall("m:layer", NS_M)
                if len(layers) <= 1:
                    continue
                for lyr in layers:
                    for tag in ("mRest", "rest"):
                        for cel in lyr.findall(f".//m:{tag}", NS_M):
                            if cel.get("ploc") or cel.get("oloc") or cel.get("staff"):
                                continue
                            if "loc" in cel.attrib:
                                del cel.attrib["loc"]

        pass2_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
        pass2_render = _render_and_extract(pass2_bytes)

        for mid, m_el in measure_els.items():
            mrender = pass2_render.get(mid)
            if mrender is None:
                continue
            mn = m_el.get("n")
            for st in m_el.findall("m:staff", NS_M):
                sn = st.get("n") or ""
                geom = mrender.staves.get(sn)
                if geom is None:
                    continue
                layers = st.findall("m:layer", NS_M)
                if len(layers) <= 1:
                    continue
                sp = geom.sp

                # Check for stacked 2-voice <mRest/> (both layers contain <mRest/>)
                mrest_by_layer: dict[str, etree._Element] = {}
                for lyr in layers:
                    mr = lyr.find("m:mRest", NS_M)
                    if mr is not None:
                        mrest_by_layer[lyr.get("n") or ""] = mr

                if len(layers) == 2 and len(mrest_by_layer) == 2:
                    for ln, target_loc in (("1", 8), ("2", 2)):
                        cel = mrest_by_layer.get(ln)
                        if cel is None or cel.get("ploc") or cel.get("oloc") or cel.get("staff"):
                            continue
                        cel.set("loc", str(target_loc))
                        loc_edits.append({
                            "measure_id": mid,
                            "measure_n": mn,
                            "staff": sn,
                            "layer": ln,
                            "rest_id": cel.get(XML_ID),
                            "tag": "mRest",
                            "reason": "stacked_mRest",
                            "loc": target_loc,
                        })
                    continue

                # Track placed rests in this staff so simultaneous L1 & L2 rests avoid each other
                placed_rest_boxes: list[tuple[str, str, BBox]] = []  # (rest_id, layer_n, bbox)

                # Process layers in order (Layer 1 before Layer 2)
                for lyr in sorted(layers, key=lambda el: int(el.get("n") or "1")):
                    ln = lyr.get("n") or "1"
                    # Collect all <mRest> and <rest> in this layer
                    targets: list[tuple[str, etree._Element]] = []
                    for tag in ("mRest", "rest"):
                        for cel in lyr.findall(f".//m:{tag}", NS_M):
                            if cel.get("ploc") or cel.get("oloc") or cel.get("staff"):
                                continue
                            targets.append((tag, cel))

                    for tag, cel in targets:
                        rid = cel.get(XML_ID)
                        if not rid or rid not in mrender.rests:
                            continue
                        rinfo = mrender.rests[rid]
                        dur = cel.get("dur")

                        # Build opposing ink list near this rest horizontally
                        rx0, rx1 = rinfo.bbox[0], rinfo.bbox[2]
                        pad_x = 0.30 * sp
                        pad_y = 0.08 * sp
                        y_band_top = geom.line_ys[0] - 6.0 * sp
                        y_band_bot = geom.line_ys[4] + 6.0 * sp

                        opp_ink: list[BBox] = []
                        opp_note_locs: list[float] = []
                        sim_other_rest = False

                        # Find temporal span of this rest so held opposing notes are respected
                        rest_span: tuple[Fraction, Fraction] | None = None
                        if tag == "mRest":
                            meter = meter_by_measure.get(mid, ("4", "2"))
                            bar_q = Fraction(int(meter[0]) * 4, int(meter[1]))
                            rest_span = (Fraction(0), bar_q)
                        else:
                            for ev_on, ev_end, ev_tag, ev_id in measure_layer_intervals.get(mid, {}).get((sn, ln), []):
                                if ev_id == rid:
                                    rest_span = (ev_on, ev_end)
                                    break

                        # Collect IDs of opposing-layer notes/chords sounding during rest_span
                        sounding_opp_ids: set[str] = set()
                        if rest_span is not None:
                            r_on, r_end = rest_span
                            for (osn, oln), oevs in measure_layer_intervals.get(mid, {}).items():
                                if osn == sn and oln == ln:
                                    continue
                                for ev_on, ev_end, ev_tag, ev_id in oevs:
                                    if ev_tag in ("note", "chord") and ev_id and ev_on < r_end and ev_end > r_on:
                                        sounding_opp_ids.add(ev_id)

                        for item in mrender.ink:
                            if item.owner_id == rid:
                                continue
                            bx0, by0, bx1, by1 = item.bbox
                            if by1 < y_band_top or by0 > y_band_bot:
                                continue
                            # Record notehead vertical loc for temporally sounding opposing notes on this staff
                            if item.kind == "notehead" and item.owner_id in sounding_opp_ids:
                                cy = 0.5 * (by0 + by1)
                                if geom.line_ys[0] - 3.0 * sp <= cy <= geom.line_ys[4] + 3.0 * sp:
                                    if item.staff_n == sn or (geom.line_ys[0] - 2.0 * sp <= cy <= geom.line_ys[4] + 2.0 * sp):
                                        opp_note_locs.append(geom.loc_for_y(cy))
                            # Check if this item overlaps our horizontal window for direct ink collision
                            if bx1 + pad_x <= rx0 or bx0 - pad_x >= rx1:
                                continue
                            if item.kind == "curve":
                                continue
                            # If it's a rest in another layer that hasn't been placed yet,
                            # don't treat its old Verovio position as a wall—handle via sim_other_rest.
                            if item.kind == "rest" and item.staff_n == sn and item.layer_n != ln:
                                sim_other_rest = True
                                continue
                            opp_ink.append(item.bbox)
                            if item.kind == "notehead" and (item.layer_n != ln or item.staff_n != sn):
                                cy = 0.5 * (by0 + by1)
                                if geom.line_ys[0] - 3.0 * sp <= cy <= geom.line_ys[4] + 3.0 * sp:
                                    opp_note_locs.append(geom.loc_for_y(cy))

                        # Add already-placed rests from earlier layers on this staff
                        for prid, pln, pbox in placed_rest_boxes:
                            if prid != rid and pln != ln:
                                if not (pbox[2] + pad_x <= rx0 or pbox[0] - pad_x >= rx1):
                                    opp_ink.append(pbox)
                                    sim_other_rest = True

                        candidates = _default_loc_candidates(tag, dur, rinfo.glyph_code, ln)
                        if sim_other_rest:
                            # Keep simultaneous upper/lower rests cleanly separated inside staff
                            if ln == "1":
                                candidates = [c for c in candidates if c >= 6] or candidates
                            else:
                                candidates = [c for c in candidates if c <= 2] or candidates

                        # Check voice-order preference: Layer 1 stays >= opposing noteheads,
                        # Layer 2 stays <= opposing noteheads (unless that forces far out-of-staff).
                        is_upper = ln == "1"
                        max_opp = max(opp_note_locs) if opp_note_locs else None
                        min_opp = min(opp_note_locs) if opp_note_locs else None

                        def fits(cand_loc: int, enforce_voice_order: bool) -> bool:
                            if enforce_voice_order:
                                if is_upper and max_opp is not None:
                                    if rinfo.glyph_code == "E4E2":
                                        rest_ref = cand_loc - 1.0
                                    elif rinfo.glyph_code == "E4E3":
                                        rest_ref = cand_loc - 0.5
                                    elif rinfo.glyph_code == "E4E4":
                                        rest_ref = cand_loc + 0.5
                                    else:
                                        rest_ref = float(cand_loc)
                                    if rest_ref < max_opp + 0.5:
                                        return False
                                if not is_upper and min_opp is not None:
                                    if rinfo.glyph_code == "E4E2":
                                        rest_ref = cand_loc - 1.0
                                    elif rinfo.glyph_code == "E4E3":
                                        rest_ref = cand_loc - 0.5
                                    elif rinfo.glyph_code == "E4E4":
                                        rest_ref = cand_loc + 0.5
                                    else:
                                        rest_ref = float(cand_loc)
                                    if rest_ref > min_opp - 0.5:
                                        return False
                            cbox = _rest_bbox_at_loc(rinfo, geom, cand_loc)
                            for ob in opp_ink:
                                if _boxes_overlap(cbox, ob, pad_x=pad_x, pad_y=pad_y):
                                    return False
                            return True

                        chosen: int | None = None
                        for c in candidates:
                            if fits(c, enforce_voice_order=True):
                                chosen = c
                                break
                        # If voice-order pushed us far outside the staff (> 2 spaces beyond staff),
                        # check whether an in-staff collision-free spot exists (voice-crossing bars).
                        if chosen is None or (is_upper and chosen > 12) or (not is_upper and chosen < -4):
                            for c in candidates:
                                if 0 <= c <= 8 and fits(c, enforce_voice_order=False):
                                    chosen = c
                                    break
                        if chosen is None:
                            for c in candidates:
                                if fits(c, enforce_voice_order=False):
                                    chosen = c
                                    break

                        if chosen is None:
                            placed_rest_boxes.append((rid, ln, rinfo.bbox))
                            continue

                        # Compare against Verovio's current default y
                        cbox = _rest_bbox_at_loc(rinfo, geom, chosen)
                        cur_y = rinfo.ty
                        new_y = geom.mid_y + ((6.0 if rinfo.glyph_code == "E4E2" else 4.0) - chosen) * 0.5 * sp
                        placed_rest_boxes.append((rid, ln, cbox))

                        if abs(new_y - cur_y) >= 0.15 * sp:
                            cel.set("loc", str(chosen))
                            loc_edits.append({
                                "measure_id": mid,
                                "measure_n": mn,
                                "staff": sn,
                                "layer": ln,
                                "rest_id": rid,
                                "tag": tag,
                                "dur": dur,
                                "old_delta_sp": round((cur_y - geom.mid_y) / sp, 2),
                                "new_delta_sp": round((new_y - geom.mid_y) / sp, 2),
                                "loc": chosen,
                            })

        # Post-pass collision guard: if Verovio's layout shift introduced any exact
        # rest-vs-ink collision (e.g., against an adjacent accidental), nudge that rest
        # outward by the minimum step until clear.
        el_by_id: dict[str, tuple[etree._Element, str]] = {}
        for m_el in measure_els.values():
            for st in m_el.findall("m:staff", NS_M):
                layers = st.findall("m:layer", NS_M)
                if len(layers) <= 1:
                    continue
                for lyr in layers:
                    ln = lyr.get("n") or "1"
                    for tag in ("mRest", "rest"):
                        for cel in lyr.findall(f".//m:{tag}", NS_M):
                            if cel.get("ploc") or cel.get("oloc") or cel.get("staff"):
                                continue
                            rid = cel.get(XML_ID)
                            if rid:
                                el_by_id[rid] = (cel, ln)

        for _attempt in range(8):
            cur_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
            check_render = _render_and_extract(cur_bytes)
            nudged = False
            for mid, mr in check_render.items():
                for rid, rinfo in mr.rests.items():
                    if rid not in el_by_id:
                        continue
                    cel, ln = el_by_id[rid]
                    geom = mr.staves.get(rinfo.staff_n)
                    if geom is None:
                        continue
                    colliding = any(
                        item.owner_id != rid
                        and item.kind != "curve"
                        and _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0)
                        for item in mr.ink
                    )
                    if not colliding:
                        continue
                    step = 2 if (_local(cel.tag) == "mRest" or cel.get("dur") in ("1", "2")) else 1
                    cur_loc = int(cel.get("loc")) if cel.get("loc") is not None else round(geom.loc_for_y(rinfo.ty))
                    new_loc = cur_loc + step if ln == "1" else cur_loc - step
                    cel.set("loc", str(new_loc))
                    loc_edits.append({
                        "measure_id": mid,
                        "measure_n": measure_els[mid].get("n"),
                        "staff": rinfo.staff_n,
                        "layer": ln,
                        "rest_id": rid,
                        "tag": _local(cel.tag),
                        "dur": cel.get("dur"),
                        "reason": "collision_nudge",
                        "loc": new_loc,
                    })
                    nudged = True
            if not nudged:
                break

    out_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
    # Measure final out-of-staff count for reporting
    final_render = _render_and_extract(out_bytes)
    outside_after = 0
    total_rests = 0
    for mr in final_render.values():
        for rinfo in mr.rests.values():
            geom = mr.staves.get(rinfo.staff_n)
            if geom is None:
                continue
            total_rests += 1
            delta = (rinfo.ty - geom.mid_y) / geom.sp
            if delta < -2.01 or delta > 2.01:
                outside_after += 1

    report = {
        "file": str(mei_path),
        "total_rendered_rests": total_rests,
        "ho_edits": len(ho_edits),
        "loc_edits": len(loc_edits),
        "outside_staff_after": outside_after,
        "ho_details": ho_edits,
        "loc_details": loc_edits,
    }
    return out_bytes, report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("files", nargs="+", type=Path, help="MEI file(s) to process")
    ap.add_argument("--in-place", action="store_true", help="Write optimized MEI back in place")
    ap.add_argument("--out", type=Path, default=None, help="Output path (single file only)")
    ap.add_argument("--json-out", type=Path, default=None, help="Write JSON summary report")
    ap.add_argument("--no-horizontal", action="store_true", help="Skip @ho centering pass")
    ap.add_argument("--no-vertical", action="store_true", help="Skip @loc vertical pass")
    args = ap.parse_args(argv)

    if args.out and len(args.files) != 1:
        ap.error("--out can only be used with a single input file")

    reports = []
    for path in args.files:
        out_bytes, rep = optimize_rest_placements(
            path,
            horizontal=not args.no_horizontal,
            vertical=not args.no_vertical,
        )
        reports.append(rep)
        print(
            f"{path.name}: rests={rep['total_rendered_rests']} "
            f"ho_edits={rep['ho_edits']} loc_edits={rep['loc_edits']} "
            f"outside_staff_after={rep['outside_staff_after']}"
        )
        if args.in_place:
            path.write_bytes(out_bytes)
        elif args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_bytes(out_bytes)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(reports[0] if len(reports) == 1 else reports, indent=2) + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
