#!/usr/bin/env python3
"""Optimize vertical (@loc) and horizontal (@ho) rest placements in Scheidt MEI files.

Two-pass Verovio 6.4.1 SVG geometry optimizer:
  1. Horizontal centering (@ho) of 4/2 half-bar rests when another voice moves
     inside that half-bar (matching Breitkopf & Härtel's DdT 1892 engraving):
       - <rest dur="1"/> at onset 0 or 4 in 4/2 (cut time), bounded on Half 2
         by the last actual event so long final notes do not pull rests rightward.
       - In 4/4 (common time), half rests stay at their rhythmic beat onset (any
         legacy @ho on 4/4 <rest dur="2"/> is cleared idempotently).
  2. Vertical placement (@loc, clef-independent) of stacked <mRest/> and
     polyphonic <mRest/> / <rest> elements so rests stay cleanly near their own
     voice's melodic register (tracking same-layer neighboring notes and
     consecutive rests), respect cross-staff voices invading a staff, and avoid
     colliding with opposing-layer or cross-staff ink (noteheads, stems, beams,
     accidentals, ledger lines, dots, clefs, or simultaneous rests).

Rests that already carry explicit @ploc/@oloc keep their hand-authored vertical
placement untouched. Unlocked cross-staff rests (@staff set, no @ploc/@oloc) are
left in place when they are already collision-free, and otherwise optimized
against all measure ink on the target staff.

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
_PROLOG_ITEM_RE = re.compile(
    r"""\s*(<\?.*?\?>|<!--.*?-->|<!DOCTYPE(?:[^"'\[>]|"[^"]*"|'[^']*')*(?:\[.*?\]\s*)?>)""",
    re.S,
)
_XML_MODEL_PIS = (
    '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" '
    'type="application/xml" schematypens="http://relaxng.org/ns/structure/1.0"?>',
    '<?xml-model href="https://music-encoding.org/schema/5.1/mei-CMN.rng" '
    'type="application/xml" schematypens="http://purl.oclc.org/dsdl/schematron"?>',
)

BBox = tuple[float, float, float, float]  # (xmin, ymin, xmax, ymax)


def _local(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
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
    is_mrest: bool = False
    layer_n: str | None = None
    target_staff_n: str | None = None


@dataclass
class MeasureRenderInfo:
    measure_id: str
    staves: dict[str, StaffGeom]
    rests: dict[str, RestRenderInfo]
    event_xs: dict[str, tuple[float, float]]  # elem_id -> (xmin, xmax) of notehead/chord/rest
    ink: list[InkItem]


def _build_mei_staff_layer_maps(
    mei_bytes: bytes,
) -> tuple[dict[str, str], dict[str, str], dict[tuple[str, int], str], dict[tuple[str, int, int], str]]:
    """Map MEI staff/layer xml:ids and positional indices to true MEI @n values."""
    staff_n_by_id: dict[str, str] = {}
    layer_n_by_id: dict[str, str] = {}
    staff_n_by_pos: dict[tuple[str, int], str] = {}
    layer_n_by_pos: dict[tuple[str, int, int], str] = {}
    mei_root = etree.fromstring(mei_bytes)
    for m_el in mei_root.findall(".//m:measure", NS_M):
        mid = m_el.get(XML_ID) or ""
        for s_idx, st in enumerate(m_el.findall("m:staff", NS_M), 1):
            sn = st.get("n") or str(s_idx)
            sid = st.get(XML_ID)
            if sid:
                staff_n_by_id[sid] = sn
            if mid:
                staff_n_by_pos[(mid, s_idx)] = sn
            for l_idx, lyr in enumerate(st.findall("m:layer", NS_M), 1):
                ln = lyr.get("n") or str(l_idx)
                lid = lyr.get(XML_ID)
                if lid:
                    layer_n_by_id[lid] = ln
                if mid:
                    layer_n_by_pos[(mid, s_idx, l_idx)] = ln
    return staff_n_by_id, layer_n_by_id, staff_n_by_pos, layer_n_by_pos


def _mei_rest_targets(mei_bytes: bytes) -> dict[str, dict[str, str | None]]:
    """Map rest xml:id values to host staff, layer, and optional cross-staff @staff."""
    out: dict[str, dict[str, str | None]] = {}
    mei_root = etree.fromstring(mei_bytes)
    for m_el in mei_root.findall(".//m:measure", NS_M):
        for st in m_el.findall("m:staff", NS_M):
            sn = st.get("n") or ""
            for lyr in st.findall("m:layer", NS_M):
                ln = lyr.get("n") or ""
                for tag in ("rest", "mRest"):
                    for cel in lyr.findall(f".//m:{tag}", NS_M):
                        rid = cel.get(XML_ID)
                        if not rid:
                            continue
                        out[rid] = {
                            "host_staff": sn,
                            "layer_n": ln,
                            "target_staff": cel.get("staff") or sn,
                            "visible": cel.get("visible"),
                        }
    return out


def _render_and_extract(mei_bytes: bytes, *, verovio_options: dict | None = None) -> dict[str, MeasureRenderInfo]:
    """Render MEI with Verovio 6.4.1 and extract per-measure geometry."""
    ensure_c_locale()
    staff_n_by_id, layer_n_by_id, staff_n_by_pos, layer_n_by_pos = _build_mei_staff_layer_maps(mei_bytes)
    rest_meta = _mei_rest_targets(mei_bytes)
    verovio.enableLog(verovio.LOG_OFF)
    tk = verovio.toolkit()
    tk.setOptions(verovio_options or VIEWER_VEROVIO_OPTIONS)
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
            staff_pos_by_el: dict[etree._Element, int] = {}
            staff_n_by_el: dict[etree._Element, str] = {}
            for s_idx, st_g in enumerate(staff_gs, 1):
                st_id = st_g.get("id") or ""
                sn = staff_n_by_id.get(st_id) or staff_n_by_pos.get((mid, s_idx), str(s_idx))
                staff_pos_by_el[st_g] = s_idx
                staff_n_by_el[st_g] = sn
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
                cur_staff_idx: int | None,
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
                    if "staff" in cls and node in staff_n_by_el:
                        cur_staff = staff_n_by_el[node]
                        cur_staff_idx = staff_pos_by_el[node]
                    if "layer" in cls and cur_staff is not None:
                        if nid and nid in layer_n_by_id:
                            cur_layer = layer_n_by_id[nid]
                        else:
                            parent = node.getparent()
                            if parent is not None:
                                lyrs = [c for c in parent if _local(c.tag) == "g" and "layer" in (c.get("class") or "").split()]
                                if node in lyrs:
                                    l_idx = lyrs.index(node) + 1
                                    cur_layer = (
                                        layer_n_by_pos.get((mid, cur_staff_idx, l_idx), str(l_idx))
                                        if cur_staff_idx is not None
                                        else str(l_idx)
                                    )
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
                                meta = rest_meta.get(nid) or {}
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
                                    is_mrest="mRest" in cls,
                                    layer_n=meta.get("layer_n") or cur_layer,
                                    target_staff_n=meta.get("target_staff") or cur_staff,
                                )
                                event_xs[nid] = (bbox[0], bbox[2])

                    for ch in node:
                        walk(ch, cur_staff, cur_staff_idx, cur_layer, cur_owner, cur_kind)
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

            walk(m_g, None, None, None, None, "other")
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


def _rest_anchor_y(rinfo: RestRenderInfo, geom: StaffGeom, loc: int) -> float:
    """Return the exact Verovio 6.4.1 SVG anchor y coordinate for a rest/mRest at @loc.

    Empirically verified on Verovio 6.4.1:
    - For <mRest> rendered with #E4E2 (breve mRest in 4/2, 6/1, 2/1),
      anchor y = mid_y + (6 - loc) * 0.5 * sp (bar spans [loc-2, loc], so loc=8 -> space 4,
      loc=2 -> space 1).
    - For <rest dur="breve"/> (also glyph #E4E2) and all other rests (#E4E3 whole, #E4E4 half,
      #E4E5 quarter, #E4E6 eighth, #E4E7 sixteenth, #E4E8 32nd),
      anchor y = y_for_loc(loc) = mid_y + (4 - loc) * 0.5 * sp (for dur="breve", bar spans [loc, loc+2],
      so loc=6 -> space 4, loc=0 -> space 1).
    """
    if rinfo.is_mrest and rinfo.glyph_code == "E4E2":
        return geom.mid_y + (6.0 - loc) * 0.5 * geom.sp
    return geom.y_for_loc(float(loc))


def _rest_bbox_at_loc(rinfo: RestRenderInfo, geom: StaffGeom, loc: int) -> BBox:
    """Predict the exact Verovio SVG bounding box of a rest/mRest if given @loc."""
    ty = _rest_anchor_y(rinfo, geom, loc)
    x0 = rinfo.tx + rinfo.raw_sym_box[0] * rinfo.sx
    x1 = rinfo.tx + rinfo.raw_sym_box[2] * rinfo.sx
    y0 = ty + rinfo.raw_sym_box[1] * rinfo.sy
    y1 = ty + rinfo.raw_sym_box[3] * rinfo.sy
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _dedupe_ints(vals: Iterable[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for v in vals:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _default_loc_candidates(
    tag: str,
    dur: str | None,
    glyph_code: str,
    layer_n: str,
    *,
    anchor_loc: float | None = None,
    xstaff_from_above: bool = False,
    xstaff_from_below: bool = False,
    prev_rest_loc: int | None = None,
) -> list[int]:
    """Return preferred @loc candidates (voice-aware, in-staff first, stepping gently outward)."""
    is_upper = layer_n == "1"
    even_only = tag == "mRest" or dur in ("breve", "1", "2")

    if tag == "mRest":
        if glyph_code == "E4E2":  # 4/2 or 6/1 breve mRest filling [loc-2, loc]
            if is_upper:
                base = [4, 2, 6, 0, -2, 8, 10, 12, 14] if xstaff_from_above else [8, 6, 4, 10, 12, 14, 2, 0]
            else:
                base = [6, 8, 4, 10, 12, 2, 0, -2] if xstaff_from_below else [2, 4, 6, 0, -2, -4, -6]
        else:  # 4/4 whole mRest hanging below line loc
            if is_upper:
                base = [4, 2, 6, 0, -2, 8, 10, 12, 14] if xstaff_from_above else [6, 8, 4, 10, 12, 14, 2, 0]
            else:
                base = [6, 8, 4, 10, 2, 0, -2, -4] if xstaff_from_below else [2, 4, 6, 0, -2, -4, -6]
    elif dur == "breve":  # <rest dur="breve"/> fills [loc, loc+2] (in-staff even locs 0..6)
        if is_upper:
            if xstaff_from_above:
                base = [2, 0, 4, -2, -4, -6, 6, 8, 10, 12]
            else:
                base = [6, 4, 2, 8, 10, 12, 0, -2]
        else:
            if xstaff_from_below:
                base = [4, 6, 2, 8, 10, 12, 0, -2, -4]
            else:
                base = [0, 2, 4, -2, -4, -6, 6]
    elif dur == "1":  # whole rest, even loc (hangs from staff line loc)
        if is_upper:
            if xstaff_from_above:
                base = [4, 2, 0, -2, 6, 8, -4, 10, 12, 14]
            elif anchor_loc is not None and anchor_loc >= 8.0:
                base = [8, 6, 10, 4, 12, 14, 2, 0]
            else:
                base = [6, 8, 4, 10, 12, 14, 2, 0]
        else:
            if xstaff_from_below:
                base = [4, 6, 8, 2, 0, -2, -4, 10]
            elif anchor_loc is not None and anchor_loc <= 0.0:
                base = [2, 0, -2, 4, -4, -6, 6]
            else:
                base = [2, 4, 0, -2, -4, -6, 6]
    elif dur == "2":  # half rest, sits ON line loc, even loc
        if is_upper:
            if xstaff_from_above:
                base = [4, 2, 0, -2, 6, 8, -4, 10, 12, 14]
            elif anchor_loc is not None and anchor_loc >= 9.5:
                base = [8, 10, 6, 4, 12, 14, 2, 0]
            elif anchor_loc is not None and anchor_loc >= 7.5:
                base = [8, 6, 10, 4, 12, 14, 2, 0]
            else:
                base = [6, 8, 4, 10, 12, 14, 2, 0]
        else:
            if xstaff_from_below:
                base = [4, 6, 8, 2, 0, -2, -4, 10]
            elif anchor_loc is not None and anchor_loc <= -1.0:
                base = [0, -2, 2, 4, -4, -6, 6]
            elif anchor_loc is not None and anchor_loc <= 0.5:
                base = [0, 2, -2, 4, -4, -6, 6]
            else:
                base = [2, 0, 4, -2, -4, -6, 6]
    else:
        # Quarter / eighth / 16th / 32nd rests (centered on loc):
        # Track the voice's melodic register when high (e.g. Tenor above bass staff)
        # or low (e.g. Alto on C4-D4), and keep polyphonic Layer 1 vs Layer 2 visually distinct.
        if is_upper:
            if xstaff_from_above:
                base = [4, 3, 2, 1, 0, -1, -2, -3, -4, -5, -6, -7, -8, -9, -10, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]
            elif anchor_loc is not None and anchor_loc >= 9.5:
                base = [9, 10, 8, 7, 6, 11, 12, 5, 13, 14, 4, 3, 2]
            elif anchor_loc is not None and anchor_loc >= 8.0:
                base = [8, 7, 9, 6, 10, 5, 11, 12, 13, 14, 4, 3, 2]
            else:
                base = [6, 7, 8, 5, 9, 10, 11, 12, 13, 14, 4, 3, 2, 1, 0]
        else:
            if xstaff_from_below:
                base = [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 3, 2, 1, 0, -1, -2, -3, -4]
            elif anchor_loc is not None and anchor_loc <= -1.5:
                base = [0, -1, 1, -2, 2, 3, -3, -4, -5, -6, -7, -8, -9, -10, 4, 5, 6]
            elif anchor_loc is not None and anchor_loc <= 0.5:
                base = [1, 0, 2, -1, 3, -2, -3, -4, -5, -6, -7, -8, -9, -10, 4, 5, 6]
            else:
                base = [2, 1, 0, 3, -1, -2, -3, -4, -5, -6, -7, -8, -9, -10, 4, 5, 6]

    if prev_rest_loc is not None and -2 <= prev_rest_loc <= 10:
        if (not even_only) or (prev_rest_loc % 2 == 0):
            base = [prev_rest_loc] + base

    return _dedupe_ints(base)


def _excursion_outside_staff(loc: int) -> int:
    """Return distance outside the 5-line staff [0..8] in @loc steps."""
    if loc < 0:
        return -loc
    if loc > 8:
        return loc - 8
    return 0


def _note_ids_for_event(el: etree._Element) -> list[str]:
    """Return XML IDs of a note/chord/rest, expanding <chord> to its member <note> IDs."""
    ids: list[str] = []
    eid = el.get(XML_ID)
    if eid:
        ids.append(eid)
    if _local(el.tag) == "chord":
        for ch in el.findall("m:note", NS_M):
            nid = ch.get(XML_ID)
            if nid:
                ids.append(nid)
    return ids


def _rest_shape_class(tag: str, dur: str | None) -> str:
    """Group rests with matching vertical anchor semantics for consecutive-rest alignment."""
    if tag == "mRest":
        return "mRest"
    if dur in ("breve", "1", "2"):
        return dur
    return "short"


def _event_ids_by_staff(el: etree._Element, default_staff: str) -> dict[str, list[str]]:
    """Map each target staff number to the XML IDs of notes/rests engraved on that staff."""
    tag = _local(el.tag)
    if tag == "chord":
        by_st: dict[str, list[str]] = {}
        c_st = el.get("staff")
        cid = el.get(XML_ID)
        children = el.findall("m:note", NS_M)
        for ch in children:
            tsn = ch.get("staff") or c_st or default_staff
            nid = ch.get(XML_ID)
            if nid:
                by_st.setdefault(tsn, []).append(nid)
        if not by_st:
            tsn = c_st or default_staff
            by_st[tsn] = [cid] if cid else []
        elif cid and len(by_st) == 1:
            only_sn = next(iter(by_st))
            by_st[only_sn].append(cid)
        return by_st
    tsn = el.get("staff") or default_staff
    eid = el.get(XML_ID)
    return {tsn: [eid] if eid else []}


def _serialize_mei(tree: etree._ElementTree, original_text: str) -> bytes:
    """Keep the original prolog markup and place each schema PI on a separate line."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    start = int(original_text.startswith("\ufeff"))
    has_model = False
    while match := _PROLOG_ITEM_RE.match(original_text, start):
        item = match[1]
        if not re.match(r"<\?xml\s", item):
            lines.append(item)
            has_model |= bool(re.match(r"<\?xml-model(?:\s|\?>)", item))
        start = match.end()
    if not has_model:
        lines[1:1] = _XML_MODEL_PIS
    root = tree.getroot()
    body = etree.tostring(root, encoding="utf-8")
    epilog = b"".join(etree.tostring(node, encoding="utf-8") for node in root.itersiblings())
    return ("\n".join(lines) + "\n").encode("utf-8") + body + epilog + b"\n"


def _expected_visible_rest_ids(mei_bytes: bytes, allowed_missing_ids: set[str] | None = None) -> list[str]:
    allowed = allowed_missing_ids or set()
    ids: list[str] = []
    root = etree.fromstring(mei_bytes)
    for tag in ("rest", "mRest"):
        for cel in root.findall(f".//m:{tag}", NS_M):
            if (cel.get("visible") or "").lower() == "false":
                continue
            rid = cel.get(XML_ID)
            if rid and rid not in allowed:
                ids.append(rid)
    return ids


def verify_rest_extraction_coverage(
    mei_bytes: bytes,
    rendered: dict[str, MeasureRenderInfo],
    *,
    allowed_missing_ids: set[str] | None = None,
    strict: bool = False,
) -> dict:
    expected_ids = _expected_visible_rest_ids(mei_bytes, allowed_missing_ids)
    extracted_ids = {rid for mr in rendered.values() for rid in mr.rests}
    missing = [rid for rid in expected_ids if rid not in extracted_ids]
    report = {
        "expected": len(expected_ids),
        "extracted": sum(1 for rid in expected_ids if rid in extracted_ids),
        "missing_ids": missing,
        "passed": len(missing) == 0,
    }
    if strict and missing:
        raise RuntimeError(f"Rest extraction coverage failed; missing {missing}")
    return report


def _rest_exact_colliders(rinfo: RestRenderInfo, mrender: MeasureRenderInfo) -> list[InkItem]:
    hits: list[InkItem] = []
    for item in mrender.ink:
        if item.owner_id == rinfo.elem_id or item.kind == "curve":
            continue
        if _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0):
            hits.append(item)
    return hits


def collisions_from_render(
    mei_bytes: bytes,
    rendered: dict[str, MeasureRenderInfo],
) -> list[dict]:
    collisions: list[dict] = []
    measure_n_by_id: dict[str, str] = {}
    try:
        root = etree.fromstring(mei_bytes)
        for m_el in root.findall(".//m:measure", NS_M):
            mid = m_el.get(XML_ID)
            if mid:
                measure_n_by_id[mid] = m_el.get("n") or ""
    except etree.XMLSyntaxError:
        pass
    for mid, mr in rendered.items():
        for rid, rinfo in mr.rests.items():
            for item in _rest_exact_colliders(rinfo, mr):
                collisions.append({
                    "measure_id": mid,
                    "measure_n": measure_n_by_id.get(mid, ""),
                    "rest_id": rid,
                    "staff_n": rinfo.staff_n,
                    "target_staff_n": getattr(rinfo, "target_staff_n", None) or rinfo.staff_n,
                    "layer_n": getattr(rinfo, "layer_n", None),
                    "collider_kind": item.kind,
                    "collider_owner": item.owner_id,
                })
    return collisions


def find_exact_svg_rest_collisions(
    mei_bytes: bytes,
    *,
    verovio_options: dict | None = None,
    check_coverage: bool = False,
) -> list[dict]:
    rendered = _render_and_extract(mei_bytes, verovio_options=verovio_options)
    if check_coverage:
        verify_rest_extraction_coverage(mei_bytes, rendered, strict=True)
    return collisions_from_render(mei_bytes, rendered)


def check_workbench_layout_collisions(mei_bytes: bytes) -> dict:
    from scripts.ai_editorial_loop.render import VEROVIO_PAGE_OPTIONS

    viewer_rendered = _render_and_extract(mei_bytes, verovio_options=VIEWER_VEROVIO_OPTIONS)
    page_rendered = _render_and_extract(mei_bytes, verovio_options=VEROVIO_PAGE_OPTIONS)
    viewer = find_exact_svg_rest_collisions(mei_bytes, verovio_options=VIEWER_VEROVIO_OPTIONS, check_coverage=False)
    page = find_exact_svg_rest_collisions(mei_bytes, verovio_options=VEROVIO_PAGE_OPTIONS, check_coverage=False)
    coverage = verify_rest_extraction_coverage(mei_bytes, viewer_rendered, strict=False)
    page_coverage = verify_rest_extraction_coverage(mei_bytes, page_rendered, strict=False)
    return {
        "viewer": viewer,
        "page": page,
        "viewer_collisions": viewer,
        "page_collisions": page,
        "viewer_count": len(viewer),
        "page_count": len(page),
        "coverage": coverage,
        "page_coverage": page_coverage,
        "passed": not viewer and not page and coverage.get("passed") and page_coverage.get("passed"),
    }


def _rest_is_locked(cel: etree._Element) -> bool:
    return bool(cel.get("ploc") or cel.get("oloc"))


def _allowed_locked_ho_ids(root: etree._Element, *, horizontal: bool) -> set[str]:
    """Locked 4/2 half-bar rests that Pass 1 may still horizontally center."""
    if not horizontal:
        return set()
    allowed: set[str] = set()
    cur_meter = ("4", "2")
    for el in root.iter():
        tag = _local(el.tag)
        if tag == "meterSig":
            count, unit = el.get("count"), el.get("unit")
            if count and unit:
                cur_meter = (count, unit)
            continue
        if tag in ("scoreDef", "staffDef"):
            count, unit = el.get("meter.count"), el.get("meter.unit")
            if count and unit:
                cur_meter = (count, unit)
            continue
        if tag != "measure":
            continue
        meter = cur_meter
        if meter != ("4", "2"):
            continue
        for st in el.findall("m:staff", NS_M):
            for lyr in st.findall("m:layer", NS_M):
                for on, dur, tag, cel in _layer_events(lyr):
                    if (
                        tag == "rest"
                        and cel.get("dur") == "1"
                        and dur == Fraction(4)
                        and not cel.get("dots")
                        and cel.get("staff") is None
                        and on in (Fraction(0), Fraction(4))
                        and _rest_is_locked(cel)
                    ):
                        rid = cel.get(XML_ID)
                        if rid:
                            allowed.add(rid)
    return allowed


def _snapshot_mei_structure(root: etree._Element, *, allowed_locked_ho_ids: set[str] | None = None) -> list[tuple]:
    allowed = allowed_locked_ho_ids or set()
    rows = []
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        tag = _local(el.tag)
        attrib = dict(el.attrib)
        if tag in {"rest", "mRest"}:
            locked = _rest_is_locked(el)
            rid = el.get(XML_ID)
            if locked:
                if rid in allowed:
                    attrib.pop("ho", None)
            else:
                attrib.pop("ho", None)
                attrib.pop("loc", None)
        rows.append((tag, el.get(XML_ID), tuple(sorted(attrib.items())), (el.text or ""), tuple(_local(c.tag) if isinstance(c.tag, str) else "" for c in el)))
    return rows


def _assert_structural_integrity(
    before_root: etree._Element,
    after_root: etree._Element,
    *,
    allowed_locked_ho_ids: set[str] | None = None,
) -> None:
    before = _snapshot_mei_structure(before_root, allowed_locked_ho_ids=allowed_locked_ho_ids)
    after = _snapshot_mei_structure(after_root, allowed_locked_ho_ids=allowed_locked_ho_ids)
    if before != after:
        raise RuntimeError("Rest placement changed unauthorized MEI structure or locked attributes")


def optimize_rest_placements(
    mei_path: Path,
    *,
    horizontal: bool = True,
    vertical: bool = True,
    strict_coverage: bool = True,
) -> tuple[bytes, dict]:
    """Run two-pass horizontal + vertical rest placement optimization on an MEI file."""
    parser = etree.XMLParser(remove_blank_text=False)
    original_bytes = Path(mei_path).read_bytes()
    tree = etree.parse(str(mei_path), parser)
    root = tree.getroot()
    original_root = etree.fromstring(original_bytes)
    original_rest_attrs: dict[str, dict[str, str | None]] = {}
    original_anon_attrs: dict[tuple, dict[str, str | None]] = {}
    for m_idx, m_el in enumerate(original_root.findall(".//m:measure", NS_M)):
        for st in m_el.findall("m:staff", NS_M):
            for lyr in st.findall("m:layer", NS_M):
                ordinal = 0
                for tag in ("rest", "mRest"):
                    for cel in lyr.findall(f".//m:{tag}", NS_M):
                        rec = {
                            "loc": cel.get("loc"),
                            "ho": cel.get("ho"),
                            "staff": cel.get("staff"),
                            "ploc": cel.get("ploc"),
                            "oloc": cel.get("oloc"),
                            "host_staff": st.get("n"),
                            "layer": lyr.get("n"),
                            "tag": tag,
                            "dur": cel.get("dur"),
                            "measure_id": m_el.get(XML_ID),
                            "measure_n": m_el.get("n"),
                            "structural_key": (m_idx, st.get("n") or "", lyr.get("n") or "", ordinal),
                        }
                        rid = cel.get(XML_ID)
                        if rid:
                            original_rest_attrs[rid] = rec
                        else:
                            original_anon_attrs[rec["structural_key"]] = rec
                        ordinal += 1
    original_render = _render_and_extract(original_bytes)
    original_collision_free: set[str] = set()
    for mr in original_render.values():
        for rid, rinfo in mr.rests.items():
            if not _rest_exact_colliders(rinfo, mr):
                original_collision_free.add(rid)

    # Track active meter per measure (from <meterSig>, <scoreDef>, or <staffDef>)
    meter_by_measure: dict[str, tuple[str, str]] = {}
    cur_meter = ("4", "2")
    for el in root.iter():
        t = _local(el.tag)
        if t == "meterSig":
            c, u = el.get("count"), el.get("unit")
            if c and u:
                cur_meter = (c, u)
        elif t in ("scoreDef", "staffDef"):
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

    # Build per-measure temporal event intervals (mapping <chord> member note IDs per target staff)
    # and incoming cross-staff note/rest intervals per target staff.
    # Each layer interval: (onset, end, tag, primary_id, ids_by_staff)
    measure_layer_intervals: dict[
        str,
        dict[tuple[str, str], list[tuple[Fraction, Fraction, str, str, dict[str, list[str]]]]],
    ] = {}
    # measure_id -> target_staff_n -> [(onset, end, direction, kind, ids_on_target)]
    # direction is "from_above" when src_staff < target_staff, else "from_below"; kind is "note" or "rest"
    measure_xstaff_incoming: dict[str, dict[str, list[tuple[Fraction, Fraction, str, str, list[str]]]]] = {}
    # measure_id -> src_staff_n -> set of note/rest IDs leaving src_staff onto another staff
    measure_xstaff_away: dict[str, dict[str, set[str]]] = {}

    for mid, m_el in measure_els.items():
        by_sl: dict[tuple[str, str], list[tuple[Fraction, Fraction, str, str, dict[str, list[str]]]]] = {}
        x_in: dict[str, list[tuple[Fraction, Fraction, str, str, list[str]]]] = {}
        x_away: dict[str, set[str]] = {}
        meter = meter_by_measure.get(mid, ("4", "2"))
        bar_q = Fraction(int(meter[0]) * 4, int(meter[1]))
        for st in m_el.findall("m:staff", NS_M):
            sn = st.get("n") or ""
            sn_i = int(sn) if sn.isdigit() else 0
            for lyr in st.findall("m:layer", NS_M):
                ln = lyr.get("n") or ""
                evs: list[tuple[Fraction, Fraction, str, str, dict[str, list[str]]]] = []
                for on, dur, tag, cel in _layer_events(lyr):
                    cid = cel.get(XML_ID) or ""
                    ids_by_st = _event_ids_by_staff(cel, sn)
                    evs.append((on, on + dur, tag, cid, ids_by_st))
                    if tag in ("note", "chord", "rest"):
                        x_kind = "note" if tag in ("note", "chord") else "rest"
                        for tsn, t_ids in ids_by_st.items():
                            if tsn != sn:
                                tsn_i = int(tsn) if tsn.isdigit() else 0
                                direction = "from_above" if sn_i < tsn_i else "from_below"
                                x_in.setdefault(tsn, []).append((on, on + dur, direction, x_kind, t_ids))
                                x_away.setdefault(sn, set()).update(t_ids)
                # Also record cross-staff <mRest staff="..."/>
                for mr in lyr.findall(".//m:mRest", NS_M):
                    tsn = mr.get("staff")
                    if tsn and tsn != sn:
                        tsn_i = int(tsn) if tsn.isdigit() else 0
                        direction = "from_above" if sn_i < tsn_i else "from_below"
                        mrid = mr.get(XML_ID)
                        t_ids = [mrid] if mrid else []
                        x_in.setdefault(tsn, []).append((Fraction(0), bar_q, direction, "rest", t_ids))
                        x_away.setdefault(sn, set()).update(t_ids)
                by_sl[(sn, ln)] = evs
        measure_layer_intervals[mid] = by_sl
        measure_xstaff_incoming[mid] = x_in
        measure_xstaff_away[mid] = x_away

    # Structural idempotency: clear previously computed @loc on managed rests before Pass 1
    # whenever vertical=True so Pass 1 baseline rendering never depends on prior @loc values.
    if vertical:
        for mid, m_el in measure_els.items():
            x_in_map = measure_xstaff_incoming.get(mid, {})
            for st in m_el.findall("m:staff", NS_M):
                sn = st.get("n") or ""
                layers = st.findall("m:layer", NS_M)
                # Keep previously computed @loc on single-layer staves with no incoming
                # cross-staff events until Pass 2 proves a physical collision.
                if len(layers) <= 1 and not x_in_map.get(sn):
                    continue
                for lyr in layers:
                    for tag in ("mRest", "rest"):
                        for cel in lyr.findall(f".//m:{tag}", NS_M):
                            if cel.get("ploc") or cel.get("oloc") or cel.get("staff"):
                                continue
                            rid = cel.get(XML_ID)
                            # Keep an already collision-free authored/optimized @loc so a
                            # second run does not depend on Pass 2 rediscovering a bounded-@ho placement.
                            if rid and rid in original_collision_free and cel.get("loc") is not None:
                                continue
                            if "loc" in cel.attrib:
                                del cel.attrib["loc"]

    ho_edits: list[dict] = []
    loc_edits: list[dict] = []

    # ------------------------------------------------------------------
    # Pass 1: Horizontal centering (@ho) on 4/2 half-bar rests
    # ------------------------------------------------------------------
    if horizontal:
        # Remove any prior @ho on eligible 4/2 half-bar rests AND any legacy @ho
        # on 4/4 half-bar rests (Breitkopf & Härtel keeps 4/4 half rests beat-aligned)
        # so re-running the script is strictly idempotent.
        eligible_rests: list[tuple[str, str, str, Fraction, Fraction, etree._Element]] = []
        measure_all_onsets: dict[str, list[tuple[Fraction, list[str]]]] = {}

        for mid, m_el in measure_els.items():
            meter = meter_by_measure.get(mid, ("4", "2"))
            if meter == ("4", "4"):
                # Clean up legacy @ho on 4/4 half-bar <rest dur="2"/> without re-adding,
                # preserving hand-authored @ploc/@oloc, cross-staff @staff, and tuplet-scaled rests.
                for st in m_el.findall("m:staff", NS_M):
                    for lyr in st.findall("m:layer", NS_M):
                        for on, dur, tag, cel in _layer_events(lyr):
                            if (
                                tag == "rest"
                                and cel.get("dur") == "2"
                                and dur == Fraction(2)
                                and not cel.get("dots")
                                and cel.get("staff") is None
                                and not cel.get("ploc")
                                and not cel.get("oloc")
                                and on in (Fraction(0), Fraction(2))
                                and "ho" in cel.attrib
                            ):
                                del cel.attrib["ho"]
                continue
            if meter != ("4", "2"):
                continue

            half_q = Fraction(4)
            target_dur = "1"
            onsets_with_ids: list[tuple[Fraction, list[str]]] = []
            candidates_here: list[tuple[str, str, Fraction, Fraction, etree._Element]] = []
            for st in m_el.findall("m:staff", NS_M):
                sn = st.get("n") or ""
                for lyr in st.findall("m:layer", NS_M):
                    ln = lyr.get("n") or ""
                    for on, dur, tag, cel in _layer_events(lyr):
                        all_ids = _note_ids_for_event(cel)
                        if all_ids and tag in ("note", "chord", "rest"):
                            onsets_with_ids.append((on, all_ids))
                        if (
                            tag == "rest"
                            and cel.get("dur") == target_dur
                            and dur == half_q
                            and not cel.get("dots")
                            and cel.get("staff") is None
                            and on in (Fraction(0), half_q)
                        ):
                            candidates_here.append((sn, ln, on, dur, cel))
            measure_all_onsets[mid] = onsets_with_ids
            onset_set = {o for o, _ in onsets_with_ids}
            for sn, ln, on, dur, cel in candidates_here:
                if "ho" in cel.attrib:
                    del cel.attrib["ho"]
                if any(on < o < on + dur for o in onset_set):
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
                for o, cids in onsets
                if o == on
                for cid in cids
                if cid in mrender.event_xs
            ]
            span_left = min(at_start) if at_start else rinfo.bbox[0]

            if on == 0:
                # Half 1: ends at leftmost event with onset >= half_end (beat 3)
                at_next = [
                    mrender.event_xs[cid][0]
                    for o, cids in onsets
                    if o >= half_end
                    for cid in cids
                    if cid in mrender.event_xs
                ]
                span_right = min(at_next) if at_next else geom.x1
                # Leave natural breathing room before beat 3's column
                visual_right = span_right - 0.5 * sp
                max_x = span_right - rest_w - 0.6 * sp
            else:
                # Half 2: bound by actual last event in Half 2 so a trailing long note
                # does not pull the whole rest excessively rightward toward the barline.
                in_half_x1 = [
                    mrender.event_xs[cid][1]
                    for o, cids in onsets
                    if on <= o < half_end
                    for cid in cids
                    if cid in mrender.event_xs
                ]
                if in_half_x1:
                    last_x1 = max(in_half_x1)
                    visual_right = min(geom.x1 - 0.4 * sp, last_x1 + 2.0 * sp)
                else:
                    visual_right = geom.x1 - 0.4 * sp
                max_x = geom.x1 - rest_w - 0.8 * sp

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
        pass2_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
        pass2_render = _render_and_extract(pass2_bytes)

        for mid, m_el in measure_els.items():
            mrender = pass2_render.get(mid)
            if mrender is None:
                continue
            mn = m_el.get("n")
            x_in_map = measure_xstaff_incoming.get(mid, {})
            x_away_map = measure_xstaff_away.get(mid, {})

            # Index SVG notehead vertical centers by owner_id for same-layer anchor lookups.
            notehead_y_by_id: dict[str, list[float]] = {}
            for item in mrender.ink:
                if item.kind == "notehead" and item.owner_id:
                    notehead_y_by_id.setdefault(item.owner_id, []).append(0.5 * (item.bbox[1] + item.bbox[3]))

            for st in m_el.findall("m:staff", NS_M):
                sn = st.get("n") or ""
                geom = mrender.staves.get(sn)
                if geom is None:
                    continue
                layers = st.findall("m:layer", NS_M)
                incoming_xstaff = x_in_map.get(sn, [])
                away_ids = x_away_map.get(sn, set())
                staff_has_physical_collision = False
                if len(layers) <= 1 and not incoming_xstaff:
                    for lyr in layers:
                        for tag in ("mRest", "rest"):
                            for cel in lyr.findall(f".//m:{tag}", NS_M):
                                rid = cel.get(XML_ID)
                                rinfo = mrender.rests.get(rid) if rid else None
                                if rinfo is not None and _rest_exact_colliders(rinfo, mrender):
                                    staff_has_physical_collision = True
                                    break
                            if staff_has_physical_collision:
                                break
                        if staff_has_physical_collision:
                            break
                    if not staff_has_physical_collision:
                        continue
                sp = geom.sp
                # Tighter pad_x (0.08 sp vs 0.30 sp) avoids false collisions against
                # horizontally separate accidentals (typically 0.15-0.25 sp to the left).
                pad_x = 0.08 * sp
                pad_y = 0.08 * sp
                y_band_top = geom.line_ys[0] - 6.0 * sp
                y_band_bot = geom.line_ys[4] + 6.0 * sp

                # Check for stacked 2-voice <mRest/> (both layers contain <mRest/> engraved on sn)
                mrest_by_layer: dict[str, etree._Element] = {}
                for lyr in layers:
                    mr = lyr.find("m:mRest", NS_M)
                    if mr is not None and mr.get("staff") in (None, sn):
                        mrest_by_layer[lyr.get("n") or ""] = mr

                if len(layers) == 2 and len(mrest_by_layer) == 2:
                    sorted_lns = sorted(mrest_by_layer.keys(), key=lambda x: int(x) if x.isdigit() else 99)
                    l1_n, l2_n = sorted_lns[0], sorted_lns[1]
                    c1 = mrest_by_layer[l1_n]
                    c2 = mrest_by_layer[l2_n]
                    c1_locked = bool(c1.get("ploc") or c1.get("oloc") or c1.get("staff"))
                    c2_locked = bool(c2.get("ploc") or c2.get("oloc") or c2.get("staff"))
                    r1_id = c1.get(XML_ID)
                    r2_id = c2.get(XML_ID)
                    ri1 = mrender.rests.get(r1_id) if r1_id else None
                    ri2 = mrender.rests.get(r2_id) if r2_id else None

                    # Default canonical stacked positions: (8, 2) inside staff.
                    chosen_pair = (8, 2)
                    if ri1 is not None and ri2 is not None and (incoming_xstaff or c1_locked or c2_locked):
                        has_above = any(d == "from_above" for _, _, d, _, _ in incoming_xstaff)
                        has_below = any(d == "from_below" for _, _, d, _, _ in incoming_xstaff)
                        rx0 = min(ri1.bbox[0], ri2.bbox[0])
                        rx1 = max(ri1.bbox[2], ri2.bbox[2])
                        stack_ink = [
                            item.bbox
                            for item in mrender.ink
                            if item.owner_id not in (r1_id, r2_id)
                            and item.kind != "curve"
                            and not (item.bbox[3] < y_band_top or item.bbox[1] > y_band_bot)
                            and not (item.bbox[2] + pad_x <= rx0 or item.bbox[0] - pad_x >= rx1)
                        ]

                        def pair_fits(l1_loc: int, l2_loc: int) -> bool:
                            b1 = ri1.bbox if c1_locked else _rest_bbox_at_loc(ri1, geom, l1_loc)
                            b2 = ri2.bbox if c2_locked else _rest_bbox_at_loc(ri2, geom, l2_loc)
                            if _boxes_overlap(b1, b2, pad_x=0.0, pad_y=pad_y):
                                return False
                            for ob in stack_ink:
                                if not c1_locked and _boxes_overlap(b1, ob, pad_x=pad_x, pad_y=pad_y):
                                    return False
                                if not c2_locked and _boxes_overlap(b2, ob, pad_x=pad_x, pad_y=pad_y):
                                    return False
                            return True

                        if not pair_fits(8, 2):
                            if has_above and has_below:
                                pair_candidates = [
                                    (6, 4), (6, 2), (8, 4), (4, 2), (8, 6), (4, 0),
                                    (10, 6), (2, -2), (10, 2), (8, 0), (12, 2), (0, -4),
                                ]
                            elif has_above:
                                pair_candidates = [
                                    (6, 2), (4, 2), (4, 0), (2, 0), (2, -2),
                                    (0, -2), (0, -4), (6, 0), (8, 0), (8, 2), (10, 2), (12, 2),
                                ]
                            elif has_below:
                                pair_candidates = [
                                    (8, 4), (8, 6), (10, 6), (10, 8), (12, 8),
                                    (12, 10), (8, 2), (10, 4),
                                ]
                            else:
                                pair_candidates = [
                                    (8, 2), (8, 0), (6, 2), (10, 2), (8, 4), (4, 0), (10, 0),
                                ]
                            for p1, p2 in pair_candidates:
                                if pair_fits(p1, p2):
                                    chosen_pair = (p1, p2)
                                    break

                    for ln, target_loc in ((l1_n, chosen_pair[0]), (l2_n, chosen_pair[1])):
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

                # Single-layer staff with incoming cross-staff notes/rests: only touch a rest
                # if its default Verovio placement actually collides with cross-staff ink.
                is_single_layer = len(layers) <= 1

                # Track placed rests in this staff so simultaneous L1 & L2 rests avoid each other
                placed_rest_boxes: list[tuple[str, str, BBox]] = []  # (rest_id, layer_n, bbox)

                # Process layers in order (Layer 1 before Layer 2)
                for lyr in sorted(layers, key=lambda el: int(el.get("n") or "1") if (el.get("n") or "").isdigit() else 99):
                    ln = lyr.get("n") or "1"
                    evs_this_layer = measure_layer_intervals.get(mid, {}).get((sn, ln), [])
                    ev_index_by_id = {ev[3]: idx for idx, ev in enumerate(evs_this_layer) if ev[3]}
                    prev_placed_by_idx: dict[int, tuple[str, int]] = {}

                    # Precompute same-layer notehead median loc per event index (notes engraved on sn only)
                    ev_note_loc: dict[int, float] = {}
                    for idx, (_on, _end, ev_tag, _cid, ids_by_st) in enumerate(evs_this_layer):
                        if ev_tag not in ("note", "chord"):
                            continue
                        on_sn_ids = ids_by_st.get(sn, ())
                        if not on_sn_ids:
                            continue
                        ys: list[float] = []
                        for nid in on_sn_ids:
                            ys.extend(notehead_y_by_id.get(nid, ()))
                        if ys:
                            ev_note_loc[idx] = geom.loc_for_y(sum(ys) / len(ys))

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
                        shape_cls = _rest_shape_class(tag, dur)
                        is_short = shape_cls == "short"

                        # Build opposing ink list near this rest horizontally
                        rx0, rx1 = rinfo.bbox[0], rinfo.bbox[2]

                        # Find temporal span and layer event index of this rest
                        rest_span: tuple[Fraction, Fraction] | None = None
                        ev_idx = ev_index_by_id.get(rid)
                        if tag == "mRest":
                            meter = meter_by_measure.get(mid, ("4", "2"))
                            bar_q = Fraction(int(meter[0]) * 4, int(meter[1]))
                            rest_span = (Fraction(0), bar_q)
                        elif ev_idx is not None:
                            rest_span = (evs_this_layer[ev_idx][0], evs_this_layer[ev_idx][1])

                        if cel.get("loc") is not None and not _rest_exact_colliders(rinfo, mrender):
                            try:
                                kept_loc = int(cel.get("loc"))
                            except ValueError:
                                kept_loc = round(geom.loc_for_y(rinfo.ty))
                            if ev_idx is not None:
                                prev_placed_by_idx[ev_idx] = (shape_cls, kept_loc)
                            placed_rest_boxes.append((rid, ln, rinfo.bbox))
                            continue

                        # Compute same-layer neighboring note vertical anchor and consecutive rest loc
                        anchor_loc: float | None = None
                        prev_rest_loc: int | None = None
                        if ev_idx is not None:
                            nbr_locs: list[float] = []
                            for j in range(ev_idx - 1, -1, -1):
                                if j in ev_note_loc:
                                    nbr_locs.append(ev_note_loc[j])
                                    break
                            for j in range(ev_idx + 1, len(evs_this_layer)):
                                if j in ev_note_loc:
                                    nbr_locs.append(ev_note_loc[j])
                                    break
                            if nbr_locs:
                                anchor_loc = sum(nbr_locs) / len(nbr_locs)
                            if ev_idx > 0 and (ev_idx - 1) in prev_placed_by_idx:
                                prev_shape, prev_loc = prev_placed_by_idx[ev_idx - 1]
                                if prev_shape == shape_cls:
                                    prev_rest_loc = prev_loc

                        # Detect incoming cross-staff voices active during this rest's span (notes only for bounds)
                        xstaff_above_ids: set[str] = set()
                        xstaff_below_ids: set[str] = set()
                        if rest_span is not None and incoming_xstaff:
                            r_on, r_end = rest_span
                            for x_on, x_end, x_dir, x_kind, x_ids in incoming_xstaff:
                                if x_kind == "note" and x_on < r_end and x_end > r_on:
                                    if x_dir == "from_above":
                                        xstaff_above_ids.update(x_ids)
                                    else:
                                        xstaff_below_ids.update(x_ids)

                        # Collect IDs of opposing-layer notes/chords engraved on sn:
                        # - For short rests: notes ALREADY HELD at rest onset (ev_on <= r_on < ev_end),
                        #   not fast passing notes starting later in the beat.
                        # - For long rests: notes overlapping rest_span (filtered horizontally below).
                        held_opp_ids: set[str] = set()
                        span_opp_ids: set[str] = set()
                        if rest_span is not None:
                            r_on, r_end = rest_span
                            for (osn, oln), oevs in measure_layer_intervals.get(mid, {}).items():
                                if osn != sn or oln == ln:
                                    continue
                                for ev_on, ev_end, ev_tag, _ev_id, ids_by_st in oevs:
                                    if ev_tag not in ("note", "chord"):
                                        continue
                                    on_sn_ids = ids_by_st.get(sn, ())
                                    if not on_sn_ids:
                                        continue
                                    if ev_on <= r_on < ev_end:
                                        held_opp_ids.update(on_sn_ids)
                                    elif not is_short and ev_on < r_end and ev_end > r_on:
                                        span_opp_ids.update(on_sn_ids)

                        opp_ink: list[BBox] = []
                        opp_note_locs: list[float] = []
                        xstaff_above_locs: list[float] = []
                        xstaff_below_locs: list[float] = []
                        sim_other_rest = False
                        default_collides = False

                        for item in mrender.ink:
                            if item.owner_id == rid:
                                continue
                            bx0, by0, bx1, by1 = item.bbox
                            if by1 < y_band_top or by0 > y_band_bot:
                                continue
                            # Track incoming cross-staff noteheads physically on this staff
                            if item.kind == "notehead" and item.owner_id:
                                cy = 0.5 * (by0 + by1)
                                in_v_range = geom.line_ys[0] - 3.0 * sp <= cy <= geom.line_ys[4] + 3.0 * sp
                                if in_v_range and item.owner_id in xstaff_above_ids:
                                    if not (bx1 + 2.0 * sp < rx0 or bx0 - 2.0 * sp > rx1):
                                        xstaff_above_locs.append(geom.loc_for_y(cy))
                                elif in_v_range and item.owner_id in xstaff_below_ids:
                                    if not (bx1 + 2.0 * sp < rx0 or bx0 - 2.0 * sp > rx1):
                                        xstaff_below_locs.append(geom.loc_for_y(cy))
                                elif in_v_range and item.staff_n == sn and item.owner_id not in away_ids:
                                    if item.owner_id in held_opp_ids:
                                        opp_note_locs.append(geom.loc_for_y(cy))
                                    elif item.owner_id in span_opp_ids and not (
                                        bx1 + 2.0 * sp < rx0 or bx0 - 2.0 * sp > rx1
                                    ):
                                        opp_note_locs.append(geom.loc_for_y(cy))

                            # Check if this item overlaps our horizontal window for direct ink collision
                            if bx1 + pad_x <= rx0 or bx0 - pad_x >= rx1:
                                continue
                            if item.kind == "curve":
                                continue
                            # If it's a rest in another layer engraved on this staff that hasn't been placed yet,
                            # don't treat its old Verovio position as a wall—handle via sim_other_rest.
                            if (
                                item.kind == "rest"
                                and item.staff_n == sn
                                and item.layer_n != ln
                                and item.owner_id not in away_ids
                            ):
                                sim_other_rest = True
                                continue
                            opp_ink.append(item.bbox)
                            if _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0):
                                default_collides = True

                        # Exact physical overlap against any non-curve ink in the measure,
                        # including adjacent-staff stems/beams that were outside the y-band.
                        if not default_collides:
                            for item in mrender.ink:
                                if item.owner_id == rid or item.kind == "curve":
                                    continue
                                if (
                                    item.kind == "rest"
                                    and item.staff_n == sn
                                    and item.layer_n != ln
                                    and item.owner_id not in away_ids
                                ):
                                    continue
                                if _boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0):
                                    default_collides = True
                                    if item.bbox not in opp_ink:
                                        opp_ink.append(item.bbox)
                                    break

                        if is_single_layer and not default_collides:
                            placed_rest_boxes.append((rid, ln, rinfo.bbox))
                            continue

                        # Add already-placed rests from earlier layers on this staff
                        for prid, pln, pbox in placed_rest_boxes:
                            if prid != rid and pln != ln:
                                if not (pbox[2] + pad_x <= rx0 or pbox[0] - pad_x >= rx1):
                                    opp_ink.append(pbox)
                                    sim_other_rest = True

                        # Cross-staff voice-order guards:
                        # - If Staff 1 Alto crosses onto Staff 2 at/above staff center (loc >= 3),
                        #   Staff 2 voices are musically BELOW Alto.
                        # - If Staff 2 Tenor crosses onto Staff 1 at/below staff center (loc <= 5),
                        #   Staff 1 voices are musically ABOVE Tenor.
                        xstaff_ceiling = bool(xstaff_above_locs) and max(xstaff_above_locs) >= 3.0
                        xstaff_floor = bool(xstaff_below_locs) and min(xstaff_below_locs) <= 5.0

                        candidates = _default_loc_candidates(
                            tag,
                            dur,
                            rinfo.glyph_code,
                            ln,
                            anchor_loc=anchor_loc,
                            xstaff_from_above=(ln == "1" and xstaff_ceiling),
                            xstaff_from_below=(ln != "1" and xstaff_floor),
                            prev_rest_loc=prev_rest_loc,
                        )
                        if sim_other_rest:
                            if ln == "1" and xstaff_ceiling:
                                # Both Staff 2 voices rest below incoming cross-staff Alto:
                                # keep Layer 1 at or below cross-staff ceiling so Layer 2 sits below it.
                                low_c = [c for c in candidates if c <= 4]
                                candidates = low_c + [c for c in candidates if c > 4]
                            elif ln != "1" and xstaff_floor:
                                high_c = [c for c in candidates if c >= 4]
                                candidates = high_c + [c for c in candidates if c < 4]
                            elif ln == "1":
                                min_l1 = 4 if dur == "breve" else 6
                                candidates = [c for c in candidates if c >= min_l1] or candidates
                            else:
                                candidates = [c for c in candidates if c <= 2] or candidates

                        # Voice-order bounds
                        is_upper = ln == "1"
                        max_opp = max(opp_note_locs) if opp_note_locs else None
                        min_opp = min(opp_note_locs) if opp_note_locs else None
                        min_xabove = min(xstaff_above_locs) if xstaff_ceiling else None
                        max_xbelow = max(xstaff_below_locs) if xstaff_floor else None

                        def fits(cand_loc: int, voice_mode: str) -> bool:
                            """voice_mode: 'strict' (full glyph extent), 'center' (rest center), or 'none'."""
                            cbox = _rest_bbox_at_loc(rinfo, geom, cand_loc)
                            if voice_mode != "none":
                                rest_bot_loc = geom.loc_for_y(cbox[3])
                                rest_top_loc = geom.loc_for_y(cbox[1])
                                rest_mid_loc = 0.5 * (rest_bot_loc + rest_top_loc)
                                if min_xabove is not None:
                                    # Stay BELOW the incoming cross-staff upper voice
                                    if voice_mode == "strict" and rest_top_loc > min_xabove - 0.5:
                                        return False
                                    if voice_mode == "center" and rest_mid_loc > min_xabove - 0.5:
                                        return False
                                if max_xbelow is not None and (not is_upper or is_single_layer):
                                    # Stay ABOVE the incoming cross-staff lower voice
                                    if voice_mode == "strict" and rest_bot_loc < max_xbelow + 0.5:
                                        return False
                                    if voice_mode == "center" and rest_mid_loc < max_xbelow + 0.5:
                                        return False
                                if is_upper and max_opp is not None and not xstaff_ceiling:
                                    if voice_mode == "strict" and rest_bot_loc < max_opp + 0.5:
                                        return False
                                    if voice_mode == "center" and rest_mid_loc < max_opp + 0.5:
                                        return False
                                elif not is_upper and min_opp is not None and not xstaff_floor:
                                    if voice_mode == "strict" and rest_top_loc > min_opp - 0.5:
                                        return False
                                    if voice_mode == "center" and rest_mid_loc > min_opp - 0.5:
                                        return False
                            for ob in opp_ink:
                                if _boxes_overlap(cbox, ob, pad_x=pad_x, pad_y=pad_y):
                                    return False
                            return True

                        # Comfortable near-staff window (widened by 1 step when voice register is far out)
                        hi_bound = 11 if (anchor_loc is not None and anchor_loc >= 9.5) else 10
                        lo_bound = -3 if (anchor_loc is not None and anchor_loc <= -1.5) else -2

                        # Detect true voice crossing (own voice notes sit on the opposite side
                        # of the opposing layer's notes) so we never invert normal voice order.
                        is_voice_crossed = (
                            (is_upper and anchor_loc is not None and max_opp is not None and anchor_loc < max_opp)
                            or (not is_upper and anchor_loc is not None and min_opp is not None and anchor_loc > min_opp)
                        )

                        # Candidate cascade:
                        #   Tier 1: strict full-extent voice order within comfortable bounds [lo_bound..hi_bound]
                        #   Tier 2: center-based voice order within comfortable bounds [lo_bound..hi_bound]
                        #   Tier 3 (only if voice-crossed or cross-staff): collision-free in [0..8] then [lo..hi]
                        #   Tier 4: center-based voice order across all candidates (minimal excursion)
                        #   Tier 5: last-resort collision-free anywhere in candidates (minimal excursion)
                        chosen: int | None = None
                        for c in candidates:
                            if lo_bound <= c <= hi_bound and fits(c, "strict"):
                                chosen = c
                                break
                        if chosen is None:
                            for c in candidates:
                                if lo_bound <= c <= hi_bound and fits(c, "center"):
                                    chosen = c
                                    break
                        if chosen is None and (is_voice_crossed or xstaff_ceiling or xstaff_floor):
                            for c in candidates:
                                if 0 <= c <= 8 and fits(c, "none"):
                                    chosen = c
                                    break
                            if chosen is None:
                                for c in candidates:
                                    if lo_bound <= c <= hi_bound and fits(c, "none"):
                                        chosen = c
                                        break
                        if chosen is None:
                            ordered = sorted(
                                enumerate(candidates),
                                key=lambda pair: (_excursion_outside_staff(pair[1]), pair[0]),
                            )
                            for _idx, c in ordered:
                                if fits(c, "center"):
                                    chosen = c
                                    break
                        if chosen is None:
                            ordered = sorted(
                                enumerate(candidates),
                                key=lambda pair: (_excursion_outside_staff(pair[1]), pair[0]),
                            )
                            for _idx, c in ordered:
                                if fits(c, "none"):
                                    chosen = c
                                    break

                        if chosen is None:
                            placed_rest_boxes.append((rid, ln, rinfo.bbox))
                            continue

                        if ev_idx is not None:
                            prev_placed_by_idx[ev_idx] = (shape_cls, chosen)

                        # Compare against Verovio's current default y
                        cbox = _rest_bbox_at_loc(rinfo, geom, chosen)
                        cur_y = rinfo.ty
                        new_y = _rest_anchor_y(rinfo, geom, chosen)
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

        # Unlocked cross-staff rests: leave collision-free placements untouched;
        # otherwise optimize @loc on the target staff against all measure ink.
        xstaff_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
        xstaff_render = _render_and_extract(xstaff_bytes)
        for mid, m_el in measure_els.items():
            mrender = xstaff_render.get(mid)
            if mrender is None:
                continue
            for st in m_el.findall("m:staff", NS_M):
                host_sn = st.get("n") or ""
                host_i = int(host_sn) if host_sn.isdigit() else 0
                for lyr in st.findall("m:layer", NS_M):
                    ln = lyr.get("n") or "1"
                    for tag in ("mRest", "rest"):
                        for cel in lyr.findall(f".//m:{tag}", NS_M):
                            if _rest_is_locked(cel) or not cel.get("staff"):
                                continue
                            rid = cel.get(XML_ID)
                            rinfo = mrender.rests.get(rid) if rid else None
                            if rinfo is None or not _rest_exact_colliders(rinfo, mrender):
                                continue
                            target_sn = cel.get("staff") or host_sn
                            geom = mrender.staves.get(target_sn)
                            if geom is None:
                                continue
                            target_i = int(target_sn) if str(target_sn).isdigit() else 0
                            from_above = host_i < target_i
                            from_below = host_i > target_i
                            candidates = _default_loc_candidates(
                                tag,
                                cel.get("dur"),
                                rinfo.glyph_code,
                                ln,
                                xstaff_from_above=from_above,
                                xstaff_from_below=from_below,
                            )
                            extra = list(range(-10, 17, 2) if (tag == "mRest" or cel.get("dur") in ("breve", "1", "2")) else range(-10, 17))
                            # from_above (host < target) is the upper voice: prefer the upper side.
                            # from_below (host > target) prefers the lower side.
                            side_pref = [8, 9, 10, 6, 7, 11, 12, 5, 4, 3, 2, 1, 0] if from_above else [2, 1, 0, 4, 3, 5, -1, -2, 6, 7, 8]
                            pool = _dedupe_ints([*side_pref, *candidates, *extra])
                            ink = [
                                item.bbox
                                for item in mrender.ink
                                if item.owner_id != rid and item.kind != "curve"
                            ]
                            chosen = None
                            prefer_loc = 8 if from_above else 2
                            ordered = sorted(pool, key=lambda c: (_excursion_outside_staff(c), abs(c - prefer_loc), pool.index(c)))
                            for cand in ordered:
                                cbox = _rest_bbox_at_loc(rinfo, geom, cand)
                                if not any(_boxes_overlap(cbox, ob, pad_x=0.0, pad_y=0.0) for ob in ink):
                                    chosen = cand
                                    break
                            if chosen is None:
                                continue
                            if _excursion_outside_staff(chosen) >= 5:
                                # Prefer a near-staff loc plus bounded @ho rather than extreme excursion.
                                sp = geom.sp
                                applied = False
                                near = [c for c in pool if 0 <= c <= 8]
                                cur_ho = float(cel.get("ho") or 0.0)
                                for delta in (0.5, -0.5, 1.0, -1.0, 1.5, -1.5, 2.0, -2.0, 2.5, -2.5, 3.0, -3.0):
                                    dx = delta * 0.5 * sp
                                    for cand in near:
                                        cbox = _rest_bbox_at_loc(rinfo, geom, cand)
                                        shifted = (cbox[0] + dx, cbox[1], cbox[2] + dx, cbox[3])
                                        if cbox[0] + dx < geom.x0 + 0.15 * sp or cbox[2] + dx > geom.x1 - 0.15 * sp:
                                            continue
                                        if not any(_boxes_overlap(shifted, ob, pad_x=0.0, pad_y=0.0) for ob in ink):
                                            cel.set("loc", str(cand))
                                            new_ho = cur_ho + delta
                                            cel.set("ho", f"{new_ho:.1f}".rstrip("0").rstrip("."))
                                            loc_edits.append({
                                                "measure_id": mid,
                                                "measure_n": m_el.get("n"),
                                                "staff": host_sn,
                                                "layer": ln,
                                                "rest_id": rid,
                                                "tag": tag,
                                                "dur": cel.get("dur"),
                                                "reason": "cross_staff_ho",
                                                "loc": cand,
                                            })
                                            applied = True
                                            break
                                    if applied:
                                        break
                                if applied:
                                    continue
                            cel.set("loc", str(chosen))
                            loc_edits.append({
                                "measure_id": mid,
                                "measure_n": m_el.get("n"),
                                "staff": host_sn,
                                "layer": ln,
                                "rest_id": rid,
                                "tag": tag,
                                "dur": cel.get("dur"),
                                "reason": "cross_staff",
                                "loc": chosen,
                            })

        # Connected-component joint optimization for horizontally interacting managed rests.
        joint_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
        joint_render = _render_and_extract(joint_bytes)
        for mid, m_el in measure_els.items():
            mrender = joint_render.get(mid)
            if mrender is None:
                continue
            managed: list[tuple[str, etree._Element, RestRenderInfo, str]] = []
            el_map: dict[str, etree._Element] = {}
            for st in m_el.findall("m:staff", NS_M):
                for lyr in st.findall("m:layer", NS_M):
                    for tag in ("mRest", "rest"):
                        for cel in lyr.findall(f".//m:{tag}", NS_M):
                            if _rest_is_locked(cel):
                                continue
                            rid = cel.get(XML_ID)
                            rinfo = mrender.rests.get(rid) if rid else None
                            if rid and rinfo is not None:
                                managed.append((rid, cel, rinfo, lyr.get("n") or "1"))
                                el_map[rid] = cel
            if len(managed) < 2:
                continue
            parent = {rid: rid for rid, *_ in managed}

            def find(x: str) -> str:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            def union(a: str, b: str) -> None:
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[rb] = ra

            pad_x = 0.08 * next(iter(mrender.staves.values())).sp if mrender.staves else 2.0
            for i, (rid_a, _ca, ra, _la) in enumerate(managed):
                for rid_b, _cb, rb, _lb in managed[i + 1:]:
                    if _boxes_overlap(ra.bbox, rb.bbox, pad_x=pad_x, pad_y=1e9):
                        union(rid_a, rid_b)
            groups: dict[str, list[tuple[str, etree._Element, RestRenderInfo, str]]] = {}
            for item in managed:
                groups.setdefault(find(item[0]), []).append(item)
            for members in groups.values():
                if len(members) < 2:
                    continue
                needs = False
                for rid, cel, rinfo, _ln in members:
                    if _rest_exact_colliders(rinfo, mrender):
                        needs = True
                        break
                if not needs:
                    for i, (_a, _ca, ra, _la) in enumerate(members):
                        for _b, _cb, rb, _lb in members[i + 1:]:
                            if _boxes_overlap(ra.bbox, rb.bbox, pad_x=0.0, pad_y=0.0):
                                needs = True
                                break
                        if needs:
                            break
                if not needs:
                    continue

                member_ids = {m[0] for m in members}
                clean_initial_locs: dict[str, int] = {}
                for rid, cel, rinfo, _ln in members:
                    if not _rest_exact_colliders(rinfo, mrender) and cel.get("loc") is not None:
                        try:
                            clean_initial_locs[rid] = int(cel.get("loc"))
                        except ValueError:
                            pass
                fixed_ink = [
                    item.bbox
                    for item in mrender.ink
                    if item.owner_id not in member_ids and item.kind != "curve"
                ]

                def loc_choices(cel: etree._Element, rinfo: RestRenderInfo, ln: str) -> list[int]:
                    preferred = _default_loc_candidates(_local(cel.tag), cel.get("dur"), rinfo.glyph_code, ln)
                    even_only = _local(cel.tag) == "mRest" or cel.get("dur") in ("breve", "1", "2")
                    pool = list(preferred)
                    pool.extend(range(-10, 17, 2) if even_only else range(-10, 17))
                    if cel.get("loc") is not None:
                        try:
                            pool = [int(cel.get("loc"))] + pool
                        except ValueError:
                            pass
                    return _dedupe_ints(pool)

                def geom_for(cel: etree._Element, rinfo: RestRenderInfo):
                    target_sn = cel.get("staff") or getattr(rinfo, "target_staff_n", None) or rinfo.staff_n
                    return mrender.staves.get(target_sn) or mrender.staves.get(rinfo.staff_n)

                def voice_order_violations(assign: dict[str, int]) -> int:
                    violations = 0
                    by_staff: dict[str, list[tuple[str, int, int]]] = {}
                    for rid, cel, rinfo, ln in members:
                        staff_key = cel.get("staff") or rinfo.staff_n
                        layer_i = int(ln) if str(ln).isdigit() else 1
                        by_staff.setdefault(str(staff_key), []).append((rid, layer_i, assign[rid]))
                    for rows in by_staff.values():
                        for i, (_a, la, loc_a) in enumerate(rows):
                            for _b, lb, loc_b in rows[i + 1:]:
                                if la < lb and loc_a <= loc_b:
                                    violations += 1
                                elif lb < la and loc_b <= loc_a:
                                    violations += 1
                    return violations

                def assignment_score(assign: dict[str, int], ranks: dict[str, int]) -> tuple[int, int, int, int]:
                    moved_clean = sum(
                        1 for rid, orig_loc in clean_initial_locs.items()
                        if assign.get(rid) != orig_loc
                    )
                    return (
                        voice_order_violations(assign),
                        moved_clean,
                        sum(_excursion_outside_staff(loc) for loc in assign.values()),
                        sum(ranks.get(rid, 0) for rid in assign),
                    )

                assignment: dict[str, int] = {}
                ranks: dict[str, int] = {}
                placed_boxes: dict[str, BBox] = {}
                best: dict[str, int] | None = None
                best_score: tuple[int, int, int, int] | None = None

                def candidate_ok(rid: str, cel: etree._Element, rinfo: RestRenderInfo, cand: int) -> BBox | None:
                    geom = geom_for(cel, rinfo)
                    if geom is None:
                        return None
                    box = _rest_bbox_at_loc(rinfo, geom, cand)
                    if any(_boxes_overlap(box, ob, pad_x=0.0, pad_y=0.0) for ob in fixed_ink):
                        return None
                    if any(_boxes_overlap(box, other, pad_x=0.0, pad_y=0.0) for other in placed_boxes.values()):
                        return None
                    return box

                def boxes_ok(assign: dict[str, int]) -> bool:
                    predicted: dict[str, BBox] = {}
                    for rid, cel, rinfo, _ln in members:
                        geom = geom_for(cel, rinfo)
                        if geom is None or rid not in assign:
                            return False
                        predicted[rid] = _rest_bbox_at_loc(rinfo, geom, assign[rid])
                        if any(_boxes_overlap(predicted[rid], ob, pad_x=0.0, pad_y=0.0) for ob in fixed_ink):
                            return False
                    ids = list(predicted)
                    for i, a in enumerate(ids):
                        for b in ids[i + 1:]:
                            if _boxes_overlap(predicted[a], predicted[b], pad_x=0.0, pad_y=0.0):
                                return False
                    return True

                if len(members) <= 4:
                    order = sorted(members, key=lambda item: item[0])

                    def search(idx: int) -> None:
                        nonlocal best, best_score
                        if idx == len(order):
                            score = assignment_score(assignment, ranks)
                            if best_score is None or score < best_score:
                                best_score = score
                                best = dict(assignment)
                            return
                        rid, cel, rinfo, ln = order[idx]
                        for rank, cand in enumerate(loc_choices(cel, rinfo, ln)):
                            box = candidate_ok(rid, cel, rinfo, cand)
                            if box is None:
                                continue
                            assignment[rid] = cand
                            ranks[rid] = rank
                            placed_boxes[rid] = box
                            search(idx + 1)
                            assignment.pop(rid, None)
                            ranks.pop(rid, None)
                            placed_boxes.pop(rid, None)

                    search(0)
                else:
                    # Deterministic prioritized coordinate descent for large components.
                    for rid, cel, rinfo, _ln in sorted(members, key=lambda item: item[0]):
                        current = int(cel.get("loc")) if cel.get("loc") and str(cel.get("loc")).lstrip("-").isdigit() else 4
                        assignment[rid] = current
                        ranks[rid] = 0
                    improved = True
                    rounds = 0
                    while improved and rounds < 8:
                        improved = False
                        rounds += 1
                        for rid, cel, rinfo, ln in sorted(members, key=lambda item: item[0]):
                            local_best = assignment[rid]
                            local_rank = ranks.get(rid, 0)
                            local_score = assignment_score(assignment, ranks)
                            for rank, cand in enumerate(loc_choices(cel, rinfo, ln)):
                                trial = dict(assignment)
                                trial_ranks = dict(ranks)
                                trial[rid] = cand
                                trial_ranks[rid] = rank
                                if boxes_ok(trial):
                                    score = assignment_score(trial, trial_ranks)
                                    if score < local_score:
                                        local_best = cand
                                        local_rank = rank
                                        local_score = score
                            if local_best != assignment[rid]:
                                assignment[rid] = local_best
                                ranks[rid] = local_rank
                                improved = True
                    if boxes_ok(assignment):
                        best = dict(assignment)

                if not best:
                    continue
                ln_by_id = {rid: ln for rid, _cel, _rinfo, ln in members}
                for rid, loc in best.items():
                    cel = el_map[rid]
                    if str(cel.get("loc") or "") != str(loc):
                        cel.set("loc", str(loc))
                        loc_edits.append({
                            "measure_id": mid,
                            "measure_n": m_el.get("n"),
                            "staff": getattr(mrender.rests[rid], "staff_n", None),
                            "layer": ln_by_id.get(rid),
                            "rest_id": rid,
                            "tag": _local(cel.tag),
                            "dur": cel.get("dur"),
                            "reason": "joint_component",
                            "loc": loc,
                        })

        # Re-render after joint/cross-staff edits so the post-pass sees actual geometry.
        # Post-pass collision guard: if Verovio's layout shift introduced any exact
        # rest-vs-ink collision (e.g., against an adjacent accidental), search the
        # closest collision-free @loc first (minimizing excursion outside [0..8])
        # before ever stepping outward.
        el_by_id: dict[str, tuple[etree._Element, str, tuple[Fraction, Fraction] | None]] = {}
        for mid, m_el in measure_els.items():
            x_in_map = measure_xstaff_incoming.get(mid, {})
            meter = meter_by_measure.get(mid, ("4", "2"))
            bar_q = Fraction(int(meter[0]) * 4, int(meter[1]))
            for st in m_el.findall("m:staff", NS_M):
                sn = st.get("n") or ""
                layers = st.findall("m:layer", NS_M)
                for lyr in layers:
                    ln = lyr.get("n") or "1"
                    span_by_id = {
                        ev[3]: (ev[0], ev[1])
                        for ev in measure_layer_intervals.get(mid, {}).get((sn, ln), [])
                        if ev[3]
                    }
                    for tag in ("mRest", "rest"):
                        for cel in lyr.findall(f".//m:{tag}", NS_M):
                            if cel.get("ploc") or cel.get("oloc"):
                                continue
                            rid = cel.get(XML_ID)
                            if rid:
                                rspan = (Fraction(0), bar_q) if tag == "mRest" else span_by_id.get(rid)
                                el_by_id[rid] = (cel, ln, rspan)

        tried_locs: dict[str, set[int]] = {}
        base_ho_by_id = {
            rid: float(cel.get("ho") or 0.0)
            for rid, (cel, _ln, _rspan) in el_by_id.items()
        }
        for _attempt in range(12):
            cur_bytes = etree.tostring(tree, encoding="utf-8", xml_declaration=True)
            check_render = _render_and_extract(cur_bytes)
            nudged = False
            for mid, mr in check_render.items():
                x_in_map = measure_xstaff_incoming.get(mid, {})
                for rid, rinfo in mr.rests.items():
                    if rid not in el_by_id:
                        continue
                    cel, ln, rspan = el_by_id[rid]
                    # Non-colliding unlocked cross-staff rests stay untouched.
                    if cel.get("staff") and not _rest_exact_colliders(rinfo, mr):
                        continue
                    target_sn = cel.get("staff") or getattr(rinfo, "target_staff_n", None) or rinfo.staff_n
                    geom = mr.staves.get(target_sn) or mr.staves.get(rinfo.staff_n)
                    if geom is None:
                        continue
                    all_ink = [
                        item.bbox
                        for item in mr.ink
                        if item.owner_id != rid and item.kind != "curve"
                    ]
                    exact_ink = [
                        item.bbox
                        for item in mr.ink
                        if item.owner_id != rid
                        and item.kind != "curve"
                        and not (item.bbox[2] <= rinfo.bbox[0] or item.bbox[0] >= rinfo.bbox[2])
                    ]
                    colliding = any(
                        _boxes_overlap(rinfo.bbox, ob, pad_x=0.0, pad_y=0.0)
                        for ob in exact_ink
                    )
                    if not colliding:
                        continue
                    even_only = _local(cel.tag) == "mRest" or cel.get("dur") in ("breve", "1", "2")
                    step = 2 if even_only else 1
                    if cel.get("loc") is not None:
                        cur_loc = int(cel.get("loc"))
                    else:
                        cur_loc = round(geom.loc_for_y(rinfo.ty)) + (
                            2 if (rinfo.is_mrest and rinfo.glyph_code == "E4E2") else 0
                        )
                    seen_here = tried_locs.setdefault(rid, set())
                    seen_here.add(cur_loc)

                    # Respect voice side and temporally overlapping cross-staff voices during nudge search
                    has_xabove = False
                    has_xbelow = False
                    for x_on, x_end, x_dir, x_kind, _x_ids in x_in_map.get(target_sn, ()):
                        if x_kind != "note":
                            continue
                        if rspan is None or (x_on < rspan[1] and x_end > rspan[0]):
                            if x_dir == "from_above":
                                has_xabove = True
                            else:
                                has_xbelow = True
                    host_i = int(rinfo.staff_n) if str(rinfo.staff_n).isdigit() else 0
                    target_i = int(target_sn) if str(target_sn).isdigit() else 0
                    if cel.get("staff") and host_i < target_i:
                        prefer_down = False
                    elif cel.get("staff") and host_i > target_i:
                        prefer_down = True
                    else:
                        prefer_down = (ln != "1" and not has_xbelow) or (ln == "1" and has_xabove)
                    search_pool = list(range(-10, 17, 2)) if even_only else list(range(-10, 17))
                    pref_loc = 2 if prefer_down else 8

                    def nudge_key(c: int) -> tuple[int, int, int, int]:
                        wrong_side = 1 if ((prefer_down and c > 8) or (not prefer_down and c < 0)) else 0
                        return (wrong_side, _excursion_outside_staff(c), abs(c - pref_loc), abs(c - cur_loc))

                    search_pool.sort(key=nudge_key)
                    new_loc: int | None = None
                    for cand in search_pool:
                        if cand in seen_here:
                            continue
                        cbox = _rest_bbox_at_loc(rinfo, geom, cand)
                        if not any(_boxes_overlap(cbox, ob, pad_x=0.0, pad_y=0.0) for ob in exact_ink):
                            new_loc = cand
                            break
                    if new_loc is None:
                        # Bounded @ho micro-offset fallback when no @loc in [-10..16] clears collisions
                        # or a colliding cross-staff rest would need extreme excursion.
                        cur_ho = float(cel.get("ho") or 0.0)
                        ho_applied = False
                        extreme = False
                        loc_only_choices = []
                        for cand in search_pool:
                            cbox = _rest_bbox_at_loc(rinfo, geom, cand)
                            if not any(_boxes_overlap(cbox, ob, pad_x=0.0, pad_y=0.0) for ob in all_ink):
                                loc_only_choices.append(cand)
                        if loc_only_choices:
                            best = min(loc_only_choices, key=lambda c: (_excursion_outside_staff(c), abs(c - cur_loc)))
                            extreme = _excursion_outside_staff(best) >= 5
                        if (not loc_only_choices) or (cel.get("staff") and extreme):
                            sp = geom.sp
                            near_locs = [c for c in ([cur_loc] + list(range(0, 9))) if (not even_only or c % 2 == 0)]
                            base_ho = base_ho_by_id.get(rid, cur_ho)
                            for delta in (0.5, -0.5, 1.0, -1.0, 1.5, -1.5, 2.0, -2.0, 2.5, -2.5, 3.0, -3.0):
                                dx = delta * 0.5 * sp
                                new_x0 = rinfo.bbox[0] + dx
                                new_x1 = rinfo.bbox[2] + dx
                                if new_x0 < geom.x0 + 0.15 * sp or new_x1 > geom.x1 - 0.15 * sp:
                                    continue
                                for cand in near_locs:
                                    cbox = _rest_bbox_at_loc(rinfo, geom, cand)
                                    shifted = (cbox[0] + dx, cbox[1], cbox[2] + dx, cbox[3])
                                    if not any(_boxes_overlap(shifted, ob, pad_x=0.0, pad_y=0.0) for ob in all_ink):
                                        new_ho = cur_ho + delta
                                        if abs(new_ho - base_ho) > 3.0:
                                            continue
                                        cel.set("ho", f"{new_ho:.1f}".rstrip("0").rstrip("."))
                                        if cand != cur_loc or cel.get("loc") is None:
                                            cel.set("loc", str(cand))
                                        ho_applied = True
                                        new_loc = cand
                                        break
                                if ho_applied:
                                    break
                        if not ho_applied:
                            if loc_only_choices:
                                new_loc = min(loc_only_choices, key=lambda c: (_excursion_outside_staff(c), abs(c - cur_loc)))
                            else:
                                new_loc = cur_loc - step if prefer_down else cur_loc + step
                    seen_here.add(new_loc)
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

    # Preserve rest attribute order from the input so Pass 1's clear-and-rewrite of @ho
    # cannot swap @ho/@loc on a second run when the computed values are unchanged.
    original_rest_orders: dict[str, list[str]] = {}
    original_anon_orders: dict[tuple, list[str]] = {}
    for m_idx, m_el in enumerate(original_root.findall(".//m:measure", NS_M)):
        for st in m_el.findall("m:staff", NS_M):
            for lyr in st.findall("m:layer", NS_M):
                ordinal = 0
                for tag in ("rest", "mRest"):
                    for cel in lyr.findall(f".//m:{tag}", NS_M):
                        keys = list(cel.attrib)
                        rid = cel.get(XML_ID)
                        if rid:
                            original_rest_orders[rid] = keys
                        else:
                            original_anon_orders[(m_idx, st.get("n") or "", lyr.get("n") or "", ordinal)] = keys
                        ordinal += 1
    for m_idx, m_el in enumerate(root.findall(".//m:measure", NS_M)):
        for st in m_el.findall("m:staff", NS_M):
            for lyr in st.findall("m:layer", NS_M):
                ordinal = 0
                for tag in ("rest", "mRest"):
                    for cel in lyr.findall(f".//m:{tag}", NS_M):
                        rid = cel.get(XML_ID)
                        order = original_rest_orders.get(rid) if rid else original_anon_orders.get(
                            (m_idx, st.get("n") or "", lyr.get("n") or "", ordinal)
                        )
                        if order:
                            current = dict(cel.attrib)
                            for key in list(cel.attrib):
                                del cel.attrib[key]
                            for key in order:
                                if key in current:
                                    cel.set(key, current.pop(key))
                            for key, value in current.items():
                                cel.set(key, value)
                        ordinal += 1

    original_text = original_bytes.decode(tree.docinfo.encoding or "utf-8")
    out_bytes = _serialize_mei(tree, original_text)
    _assert_structural_integrity(
        original_root,
        etree.fromstring(out_bytes),
        allowed_locked_ho_ids=_allowed_locked_ho_ids(original_root, horizontal=horizontal),
    )
    # Measure final out-of-staff count for reporting (using target @staff for cross-staff rests
    # and glyph vertical center for bar-shaped rests so edge-anchored rests outside the staff count).
    xstaff_target_by_id: dict[str, str] = {}
    for cel in root.findall(".//m:rest[@staff]", NS_M) + root.findall(".//m:mRest[@staff]", NS_M):
        rid = cel.get(XML_ID)
        if rid and cel.get("staff"):
            xstaff_target_by_id[rid] = cel.get("staff") or ""

    final_render = _render_and_extract(out_bytes)
    outside_after = 0
    total_rests = 0
    for mr in final_render.values():
        for rid, rinfo in mr.rests.items():
            eff_sn = xstaff_target_by_id.get(rid, rinfo.staff_n)
            geom = mr.staves.get(eff_sn) or mr.staves.get(rinfo.staff_n)
            if geom is None:
                continue
            total_rests += 1
            ref_y = (
                0.5 * (rinfo.bbox[1] + rinfo.bbox[3])
                if rinfo.glyph_code in ("E4E2", "E4E3", "E4E4")
                else rinfo.ty
            )
            delta = (ref_y - geom.mid_y) / geom.sp
            if delta < -2.01 or delta > 2.01:
                outside_after += 1

    coverage = verify_rest_extraction_coverage(out_bytes, final_render, strict=strict_coverage)
    residual = collisions_from_render(out_bytes, final_render)
    collisions_before_all = collisions_from_render(original_bytes, original_render)
    placement_ledger = []
    after_root = etree.fromstring(out_bytes)
    after_attrs: dict[str, dict[str, str | None]] = {}
    after_anon_attrs: dict[tuple, dict[str, str | None]] = {}
    for m_idx, m_el in enumerate(after_root.findall(".//m:measure", NS_M)):
        for st in m_el.findall("m:staff", NS_M):
            for lyr in st.findall("m:layer", NS_M):
                ordinal = 0
                for tag in ("rest", "mRest"):
                    for cel in lyr.findall(f".//m:{tag}", NS_M):
                        rec = {"loc": cel.get("loc"), "ho": cel.get("ho")}
                        rid = cel.get(XML_ID)
                        if rid:
                            after_attrs[rid] = rec
                        else:
                            after_anon_attrs[(m_idx, st.get("n") or "", lyr.get("n") or "", ordinal)] = rec
                        ordinal += 1

    def _ledger_row(before: dict, after: dict, *, rest_id: str | None, structural_key) -> dict:
        collisions_before = [c for c in collisions_before_all if rest_id and c["rest_id"] == rest_id]
        collisions_after = [c for c in residual if rest_id and c["rest_id"] == rest_id]
        reason = "placement"
        source = "optimize_rest_placements"
        for edit in loc_edits:
            if rest_id and edit.get("rest_id") == rest_id:
                reason = str(edit.get("reason") or "loc")
                source = "vertical"
        for edit in ho_edits:
            if rest_id and edit.get("rest_id") == rest_id and before.get("ho") != after.get("ho"):
                reason = "horizontal_centering" if reason == "placement" else reason
                source = "horizontal" if source == "optimize_rest_placements" else source
        row = {
            "measure_id": before.get("measure_id"),
            "measure_n": before.get("measure_n"),
            "rest_id": rest_id,
            "host_staff": before.get("host_staff"),
            "target_staff": before.get("staff") or before.get("host_staff"),
            "layer": before.get("layer"),
            "tag": before.get("tag"),
            "dur": before.get("dur"),
            "before": {"loc": before.get("loc"), "ho": before.get("ho")},
            "after": {"loc": after.get("loc"), "ho": after.get("ho")},
            "reason": reason,
            "source": source,
            "collisions_before": collisions_before,
            "collisions_after": collisions_after,
        }
        if structural_key is not None:
            row["structural_key"] = list(structural_key) if not isinstance(structural_key, list) else structural_key
        return row

    for rid, before in original_rest_attrs.items():
        after = after_attrs.get(rid) or {}
        if before.get("loc") == after.get("loc") and before.get("ho") == after.get("ho"):
            continue
        placement_ledger.append(_ledger_row(before, after, rest_id=rid, structural_key=before.get("structural_key")))
    for key, before in original_anon_attrs.items():
        after = after_anon_attrs.get(key) or {}
        if before.get("loc") == after.get("loc") and before.get("ho") == after.get("ho"):
            continue
        placement_ledger.append(_ledger_row(before, after, rest_id=None, structural_key=key))

    report = {
        "file": str(mei_path),
        "total_rendered_rests": total_rests,
        "ho_edits": len(ho_edits),
        "loc_edits": len(loc_edits),
        "outside_staff_after": outside_after,
        "ho_details": ho_edits,
        "loc_details": loc_edits,
        "extraction_coverage": coverage,
        "placement_ledger": placement_ledger,
        "residual_collisions": residual,
        "residual_collision_count": len(residual),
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
    ap.add_argument("--strict", action="store_true", help="Exit non-zero if residual collisions or extraction gaps remain")
    ap.add_argument("--check-workbench-layout", action="store_true", help="Also check viewer and page Verovio layout collisions")
    args = ap.parse_args(argv)

    if args.out and len(args.files) != 1:
        ap.error("--out can only be used with a single input file")

    reports = []
    strict_failed = False
    for path in args.files:
        out_bytes, rep = optimize_rest_placements(
            path,
            horizontal=not args.no_horizontal,
            vertical=not args.no_vertical,
            strict_coverage=False,
        )
        reports.append(rep)
        print(
            f"{path.name}: rests={rep['total_rendered_rests']} "
            f"ho_edits={rep['ho_edits']} loc_edits={rep['loc_edits']} "
            f"outside_staff_after={rep['outside_staff_after']} "
            f"residual_collisions={rep.get('residual_collision_count', 0)}"
        )
        file_failed = False
        if args.check_workbench_layout:
            layout = check_workbench_layout_collisions(out_bytes)
            print(
                f"  workbench layout: viewer={layout['viewer_count']} page={layout['page_count']} "
                f"passed={layout['passed']}"
            )
            if not layout["passed"]:
                for item in [*layout["viewer"], *layout["page"]]:
                    print(f"  collision: {item}")
                if args.strict:
                    file_failed = True
        if args.strict and (rep.get("residual_collision_count") or not (rep.get("extraction_coverage") or {}).get("passed", True)):
            for item in rep.get("residual_collisions") or []:
                print(f"  collision: {item}")
            missing = (rep.get("extraction_coverage") or {}).get("missing_ids") or []
            if missing:
                print(f"  missing extraction ids: {missing}")
            file_failed = True
        if file_failed:
            strict_failed = True
            continue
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
    return 1 if strict_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
