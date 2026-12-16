"""Verovio SVG/PNG rendering and BSB facsimile cropping helpers with strict LC_NUMERIC=C."""
from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from PIL import Image

from .locale_guard import c_locale_guard, ensure_c_locale, svg_has_locale_corruption

MEI_NS = "http://www.music-encoding.org/ns/mei"
MEI = f"{{{MEI_NS}}}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
SVG_NS = {"s": "http://www.w3.org/2000/svg"}

VEROVIO_PAGE_OPTIONS: dict[str, Any] = {
    "breaks": "encoded",
    "adjustPageHeight": True,
    "footer": "none",
    "header": "none",
    "svgViewBox": True,
    "condense": "none",
    "scale": 40,
    "pageWidth": 2800,
    "pageMarginLeft": 80,
    "pageMarginRight": 80,
    "pageMarginTop": 60,
    "pageMarginBottom": 60,
    "spacingLinear": 0.28,
    "spacingNonLinear": 0.6,
    "spacingStaff": 14,
    "spacingBraceGroup": 16,
    "minLastJustification": 0,
}

_TRANSLATE_RE = re.compile(r"translate\(\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)")
_PATH_LINE_RE = re.compile(r"M\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+L\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)")
_FONT_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)")


def render_mei_to_svg_pages(
    mei_source: Path | str,
    *,
    options: dict[str, Any] | None = None,
) -> tuple[list[str], list[str], str]:
    """Render an MEI file or XML string to SVG pages under LC_NUMERIC=C.

    Returns ``(svgs, warnings, verovio_version)``. Raises ``RuntimeError`` on
    load failure or SVG decimal-comma locale corruption.
    """
    ensure_c_locale()
    import verovio

    merged = dict(VEROVIO_PAGE_OPTIONS)
    if options:
        merged.update(options)

    with c_locale_guard():
        verovio.enableLog(verovio.LOG_WARNING)
        if hasattr(verovio, "enableLogToBuffer"):
            verovio.enableLogToBuffer(True)
        tk = verovio.toolkit()
        version = tk.getVersion()
        tk.setOptions(merged)
        if isinstance(mei_source, Path) or (
            isinstance(mei_source, str) and not mei_source.lstrip().startswith("<")
        ):
            loaded = tk.loadFile(str(mei_source))
        else:
            loaded = tk.loadData(mei_source)

        warnings: list[str] = []
        if hasattr(tk, "getLog"):
            log = tk.getLog().strip()
            if log:
                warnings.extend(line.strip() for line in log.splitlines() if line.strip())

        if not loaded:
            raise RuntimeError(f"Verovio failed to load MEI ({mei_source!s}): {'; '.join(warnings)}")

        page_count = tk.getPageCount()
        svgs: list[str] = []
        for page_no in range(1, page_count + 1):
            svg = tk.renderToSVG(page_no)
            if hasattr(tk, "getLog"):
                log = tk.getLog().strip()
                if log:
                    warnings.extend(line.strip() for line in log.splitlines() if line.strip())
            corrupt = svg_has_locale_corruption(svg)
            if corrupt:
                raise RuntimeError(
                    f"Verovio SVG locale corruption detected on page {page_no}: {corrupt[:3]}"
                )
            svgs.append(svg)

    return svgs, warnings, version


def svg_to_png(svg_text: str, out_png: Path, *, width: int = 2000) -> Path:
    """Rasterize an SVG string to a white-background PNG using rsvg-convert."""
    rsvg = shutil.which("rsvg-convert")
    if not rsvg:
        raise RuntimeError("rsvg-convert is required on PATH to rasterize Verovio SVGs to PNG.")
    out_png.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["LC_NUMERIC"] = "C"
    proc = subprocess.run(
        [rsvg, "-b", "white", "-w", str(width), "-o", str(out_png)],
        input=svg_text.encode("utf-8"),
        capture_output=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"rsvg-convert failed ({proc.returncode}): {proc.stderr.decode('utf-8', 'replace')}")
    return out_png


def _has_svg_class(el: ET.Element, cls_name: str) -> bool:
    return cls_name in (el.get("class") or "").split()


def extract_svg_layout_boxes(svg_text: str) -> dict[str, Any]:
    """Extract system and measure bounding boxes in definition-scale units from a Verovio SVG."""
    root = ET.fromstring(svg_text)
    def_svg = root.find(".//s:svg[@class='definition-scale']", SVG_NS)
    if def_svg is None or not def_svg.get("viewBox"):
        raise ValueError("SVG lacks definition-scale viewBox.")
    _, _, def_w, def_h = (float(v) for v in def_svg.get("viewBox").split())

    pm = def_svg.find(".//s:g[@class='page-margin']", SVG_NS)
    tx, ty = 0.0, 0.0
    if pm is not None and pm.get("transform"):
        m = _TRANSLATE_RE.search(pm.get("transform", ""))
        if m:
            tx, ty = float(m.group(1)), float(m.group(2))

    systems_out: list[dict[str, Any]] = []
    search_root = pm if pm is not None else def_svg
    sys_els = [el for el in search_root.findall(".//s:g", SVG_NS) if _has_svg_class(el, "system")]
    for sys_idx, sys_el in enumerate(sys_els, start=1):
        sys_xs: list[float] = []
        sys_ys: list[float] = []
        measures_out: list[dict[str, Any]] = []
        meas_els = [el for el in sys_el.findall(".//s:g", SVG_NS) if _has_svg_class(el, "measure")]
        for meas_el in meas_els:
            m_xs: list[float] = []
            m_ys: list[float] = []
            for staff_el in meas_el.findall("./s:g", SVG_NS):
                if not _has_svg_class(staff_el, "staff"):
                    continue
                for path in staff_el.findall("./s:path", SVG_NS):
                    d = path.get("d", "")
                    for x1, y1, x2, y2 in _PATH_LINE_RE.findall(d):
                        m_xs.extend((float(x1) + tx, float(x2) + tx))
                        m_ys.extend((float(y1) + ty, float(y2) + ty))
            if not m_xs or not m_ys:
                continue
            sys_xs.extend(m_xs)
            sys_ys.extend(m_ys)
            measures_out.append({
                "measure_id": meas_el.get("id", ""),
                "x1": min(m_xs),
                "y1": min(m_ys),
                "x2": max(m_xs),
                "y2": max(m_ys),
            })
        if not sys_xs or not sys_ys:
            continue
        content_ys: list[float] = [min(sys_ys), max(sys_ys)]
        for grp in sys_el.findall(".//s:g", SVG_NS):
            grp_classes = set((grp.get("class") or "").split())
            if not (grp_classes & {"dir", "tempo", "reh", "syl", "fing"}):
                continue
            for text_el in grp.findall(".//s:text", SVG_NS):
                y_attr = text_el.get("y")
                if y_attr is None:
                    continue
                try:
                    abs_y = float(y_attr) + ty
                except ValueError:
                    continue
                sizes: list[float] = []
                for node in (text_el, *text_el.findall(".//s:tspan", SVG_NS)):
                    fs = node.get("font-size")
                    if fs:
                        fm = _FONT_SIZE_RE.search(fs)
                        if fm:
                            val = float(fm.group(1))
                            if val > 0:
                                sizes.append(val)
                fsize = max(sizes) if sizes else 450.0
                content_ys.append(abs_y - fsize * 1.15 - 140.0)
                content_ys.append(abs_y + fsize * 0.35 + 140.0)
        systems_out.append({
            "system_index": sys_idx,
            "x1": min(sys_xs),
            "y1": min(sys_ys),
            "x2": max(sys_xs),
            "y2": max(sys_ys),
            "content_y1": min(content_ys),
            "content_y2": max(content_ys),
            "measures": measures_out,
        })

    return {
        "def_width": def_w,
        "def_height": def_h,
        "systems": systems_out,
    }


def _clamp_box(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    img_w: int,
    img_h: int,
) -> tuple[int, int, int, int]:
    ix1 = max(0, min(img_w - 1, int(round(x1))))
    iy1 = max(0, min(img_h - 1, int(round(y1))))
    ix2 = max(ix1 + 1, min(img_w, int(round(x2))))
    iy2 = max(iy1 + 1, min(img_h, int(round(y2))))
    return ix1, iy1, ix2, iy2


def render_mei_page_and_crops(
    mei_path: Path,
    out_dir: Path,
    *,
    prefix: str = "verovio",
    width: int = 2000,
    render_measures: bool = True,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Render an MEI page to SVG/PNG and crop each system and measure from the full-page render."""
    out_dir.mkdir(parents=True, exist_ok=True)
    svgs, warnings, version = render_mei_to_svg_pages(mei_path, options=options)

    page_pngs: list[str] = []
    page_svgs: list[str] = []
    system_pngs: list[dict[str, Any]] = []
    measure_pngs: dict[str, str] = {}
    measure_svg_viewboxes: dict[str, list[float]] = {}
    global_sys = 0
    global_meas = 0

    for page_idx, svg_text in enumerate(svgs, start=1):
        svg_path = out_dir / f"{prefix}_p{page_idx:02d}.svg"
        svg_path.write_text(svg_text, encoding="utf-8")
        page_svgs.append(str(svg_path))
        png_path = out_dir / f"{prefix}_p{page_idx:02d}.png"
        svg_to_png(svg_text, png_path, width=width)
        page_pngs.append(str(png_path))

        layout = extract_svg_layout_boxes(svg_text)
        def_w, def_h = layout["def_width"], layout["def_height"]
        systems = layout["systems"]

        with Image.open(png_path) as img:
            img_w, img_h = img.size
            sx = img_w / def_w
            sy = img_h / def_h

            for i, sys_box in enumerate(systems):
                global_sys += 1
                # Compute vertical bounds midway to neighbor systems, capped to generous padding,
                # and expand when <dir>/<tempo>/<reh> text extends beyond staff lines.
                pad_top = 850.0
                pad_bot = 850.0
                gap_above = sys_box["y1"] - systems[i - 1]["y2"] if i > 0 else None
                gap_below = systems[i + 1]["y1"] - sys_box["y2"] if i + 1 < len(systems) else None
                if gap_above is not None:
                    pad_top = min(pad_top, max(350.0, gap_above * 0.55))
                if gap_below is not None:
                    pad_bot = min(pad_bot, max(350.0, gap_below * 0.55))

                content_y1 = sys_box.get("content_y1", sys_box["y1"])
                content_y2 = sys_box.get("content_y2", sys_box["y2"])
                if content_y1 < sys_box["y1"] - pad_top:
                    needed_top = sys_box["y1"] - content_y1
                    pad_top = (
                        min(needed_top, max(pad_top, gap_above - 120.0))
                        if gap_above is not None
                        else needed_top
                    )
                if content_y2 > sys_box["y2"] + pad_bot:
                    needed_bot = content_y2 - sys_box["y2"]
                    pad_bot = (
                        min(needed_bot, max(pad_bot, gap_below - 120.0))
                        if gap_below is not None
                        else needed_bot
                    )

                # Include left brace/barline margin and right barline margin.
                sys_vx1 = max(0.0, sys_box["x1"] - 750.0)
                sys_vy1 = max(0.0, sys_box["y1"] - pad_top)
                sys_vx2 = min(def_w, sys_box["x2"] + 350.0)
                sys_vy2 = min(def_h, sys_box["y2"] + pad_bot)
                crop_box = _clamp_box(
                    sys_vx1 * sx,
                    sys_vy1 * sy,
                    sys_vx2 * sx,
                    sys_vy2 * sy,
                    img_w,
                    img_h,
                )
                sys_png = out_dir / f"{prefix}_sys{global_sys:02d}.png"
                img.crop(crop_box).save(sys_png)

                m_ids: list[str] = []
                for meas_box in sys_box["measures"]:
                    global_meas += 1
                    mid = meas_box["measure_id"]
                    m_ids.append(mid)
                    m_vx1 = max(0.0, meas_box["x1"] - 140.0)
                    m_vx2 = min(def_w, meas_box["x2"] + 140.0)
                    if mid:
                        measure_svg_viewboxes[mid] = [
                            round(m_vx1, 2),
                            round(sys_vy1, 2),
                            round(max(1.0, m_vx2 - m_vx1), 2),
                            round(max(1.0, sys_vy2 - sys_vy1), 2),
                        ]
                    if render_measures:
                        m_crop = _clamp_box(
                            m_vx1 * sx,
                            sys_vy1 * sy,
                            m_vx2 * sx,
                            sys_vy2 * sy,
                            img_w,
                            img_h,
                        )
                        m_png = out_dir / f"{prefix}_m{global_meas:03d}.png"
                        img.crop(m_crop).save(m_png)
                        if mid:
                            measure_pngs[mid] = str(m_png)

                system_pngs.append({
                    "system": global_sys,
                    "page": page_idx,
                    "page_system_index": i + 1,
                    "png": str(sys_png),
                    "svg": str(svg_path),
                    "svg_viewbox": [
                        round(sys_vx1, 2),
                        round(sys_vy1, 2),
                        round(max(1.0, sys_vx2 - sys_vx1), 2),
                        round(max(1.0, sys_vy2 - sys_vy1), 2),
                    ],
                    "measure_ids": m_ids,
                })

    return {
        "verovio_version": version,
        "page_count": len(svgs),
        "system_count": global_sys,
        "measure_count": global_meas,
        "warnings": warnings,
        "page_pngs": page_pngs,
        "page_svgs": page_svgs,
        "systems": system_pngs,
        "measure_pngs": measure_pngs,
        "measure_svg_viewboxes": measure_svg_viewboxes,
    }


def _collect_running_state_before_measures(
    root: ET.Element,
) -> tuple[ET.Element | None, dict[str, tuple[dict[str, tuple[str, str]], dict[str, Any]]]]:
    """Track active clefs and mid-section scoreDefs before each measure in a raw MEI."""
    top_sd = root.find(f".//{MEI}score/{MEI}scoreDef")
    clefs: dict[str, tuple[str, str]] = {}
    if top_sd is not None:
        for sdef in top_sd.findall(f".//{MEI}staffDef"):
            sn = sdef.get("n")
            cl = sdef.find(f"{MEI}clef")
            if sn and cl is not None and cl.get("shape") and cl.get("line"):
                clefs[sn] = (cl.get("shape", "G"), cl.get("line", "2"))
            elif sn and sdef.get("clef.shape") and sdef.get("clef.line"):
                clefs[sn] = (sdef.get("clef.shape", "G"), sdef.get("clef.line", "2"))

    active_meter: dict[str, str] | None = None
    if top_sd is not None:
        ms = top_sd.find(f".//{MEI}meterSig")
        if ms is not None:
            active_meter = {k: v for k, v in ms.attrib.items() if k != XML_ID}

    state_before: dict[str, tuple[dict[str, tuple[str, str]], dict[str, Any]]] = {}
    sec = root.find(f".//{MEI}section")
    if sec is None:
        return top_sd, state_before

    for child in sec:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "scoreDef":
            ms = child.find(f".//{MEI}meterSig")
            if ms is not None:
                active_meter = {k: v for k, v in ms.attrib.items() if k != XML_ID}
            for sdef in child.findall(f".//{MEI}staffDef"):
                sn = sdef.get("n")
                if not sn:
                    continue
                cl = sdef.find(f"{MEI}clef")
                if cl is not None and cl.get("shape") and cl.get("line"):
                    clefs[sn] = (cl.get("shape", "G"), cl.get("line", "2"))
                elif sdef.get("clef.shape") and sdef.get("clef.line"):
                    clefs[sn] = (sdef.get("clef.shape", "G"), sdef.get("clef.line", "2"))
        elif tag == "measure":
            mid = child.get(XML_ID, "")
            state_before[mid] = (dict(clefs), dict(active_meter) if active_meter else {})
            for st in child.findall(f"{MEI}staff"):
                sn = st.get("n")
                if not sn:
                    continue
                for cl in st.findall(f".//{MEI}clef"):
                    if cl.get("shape") and cl.get("line"):
                        clefs[sn] = (cl.get("shape", "G"), cl.get("line", "2"))
    return top_sd, state_before


def render_raw_omr_system_strips(
    raw_mei_path: Path,
    system_measure_ids: list[list[str]],
    out_dir: Path,
    *,
    prefix: str = "raw",
    width: int = 1800,
    render_measures: bool = True,
) -> dict[str, Any]:
    """Render each zone-system's raw OMR measures as a clean 1-system strip for 3-pane review.

    Leaves the raw OMR musical contents completely unmodified while bypassing broken raw
    ``<sb>`` / ``<pb>`` elements so system ``k`` aligns 1:1 with the facsimile and edited score.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    ET.register_namespace("", MEI_NS)
    raw_root = ET.parse(raw_mei_path).getroot()
    top_sd, state_before = _collect_running_state_before_measures(raw_root)
    sec = raw_root.find(f".//{MEI}section")
    if sec is None or top_sd is None:
        raise ValueError(f"Raw MEI missing <scoreDef> or <section>: {raw_mei_path}")

    measures_by_id = {
        m.get(XML_ID, ""): m for m in sec.findall(f"{MEI}measure") if m.get(XML_ID)
    }
    # Preserve any mid-section scoreDef immediately preceding a measure.
    preceding_sd: dict[str, ET.Element] = {}
    pending_sd: ET.Element | None = None
    for child in sec:
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "scoreDef":
            pending_sd = child
        elif tag == "measure":
            if pending_sd is not None:
                preceding_sd[child.get(XML_ID, "")] = pending_sd
                pending_sd = None

    systems_out: list[dict[str, Any]] = []
    measure_pngs: dict[str, str] = {}
    global_meas = 0

    for sys_idx, m_ids in enumerate(system_measure_ids, start=1):
        if not m_ids:
            continue
        snippet = ET.Element(f"{MEI}mei", {"meiversion": "5.1"})
        head = ET.SubElement(snippet, f"{MEI}meiHead")
        fdesc = ET.SubElement(head, f"{MEI}fileDesc")
        tstmt = ET.SubElement(fdesc, f"{MEI}titleStmt")
        ET.SubElement(tstmt, f"{MEI}title")
        ET.SubElement(fdesc, f"{MEI}pubStmt")
        music = ET.SubElement(snippet, f"{MEI}music")
        body = ET.SubElement(music, f"{MEI}body")
        mdiv = ET.SubElement(body, f"{MEI}mdiv")
        score = ET.SubElement(mdiv, f"{MEI}score")

        sd_copy = copy.deepcopy(top_sd)
        clefs, meter = state_before.get(m_ids[0], ({}, {}))
        for sdef in sd_copy.findall(f".//{MEI}staffDef"):
            sn = sdef.get("n")
            if sn in clefs:
                cl = sdef.find(f"{MEI}clef")
                if cl is not None:
                    cl.set("shape", clefs[sn][0])
                    cl.set("line", clefs[sn][1])
                else:
                    sdef.set("clef.shape", clefs[sn][0])
                    sdef.set("clef.line", clefs[sn][1])
            if meter:
                ms = sdef.find(f"{MEI}meterSig")
                if ms is not None:
                    for k in ("count", "unit", "sym", "form"):
                        ms.attrib.pop(k, None)
                    for k, v in meter.items():
                        ms.set(k, v)
        score.append(sd_copy)

        new_sec = ET.SubElement(score, f"{MEI}section")
        for idx, mid in enumerate(m_ids):
            if idx > 0 and mid in preceding_sd:
                new_sec.append(copy.deepcopy(preceding_sd[mid]))
            meas = measures_by_id.get(mid)
            if meas is not None:
                m_copy = copy.deepcopy(meas)
                m_copy.attrib.pop("facs", None)
                new_sec.append(m_copy)

        xml_str = ET.tostring(snippet, encoding="unicode")
        svgs, _, _ = render_mei_to_svg_pages(
            xml_str,
            options={
                "breaks": "none",
                "adjustPageHeight": True,
                "pageWidth": 2600,
                "scale": 40,
                "pageMarginLeft": 40,
                "pageMarginRight": 40,
                "pageMarginTop": 40,
                "pageMarginBottom": 40,
            },
        )
        sys_png = out_dir / f"{prefix}_sys{sys_idx:02d}.png"
        svg_to_png(svgs[0], sys_png, width=width)

        if render_measures:
            layout = extract_svg_layout_boxes(svgs[0])
            def_w, def_h = layout["def_width"], layout["def_height"]
            with Image.open(sys_png) as img:
                img_w, img_h = img.size
                sx = img_w / def_w
                sy = img_h / def_h
                for sys_box in layout["systems"]:
                    for meas_box in sys_box["measures"]:
                        global_meas += 1
                        mid = meas_box["measure_id"]
                        m_crop = _clamp_box(
                            (meas_box["x1"] - 140.0) * sx,
                            0,
                            (meas_box["x2"] + 140.0) * sx,
                            img_h,
                            img_w,
                            img_h,
                        )
                        m_png = out_dir / f"{prefix}_m{global_meas:03d}.png"
                        img.crop(m_crop).save(m_png)
                        if mid:
                            measure_pngs[mid] = str(m_png)

        systems_out.append({
            "system": sys_idx,
            "png": str(sys_png),
            "measure_ids": list(m_ids),
        })

    return {
        "systems": systems_out,
        "measure_pngs": measure_pngs,
    }


def crop_facsimile_systems_and_measures(
    img_path: Path,
    zone_systems: list[list[dict[str, Any]]],
    out_dir: Path,
    *,
    prefix: str = "facs",
    pad_x: int = 40,
    pad_y: int = 50,
    max_system_width: int = 2200,
) -> dict[str, Any]:
    """Crop BSB facsimile system strips and zoomed per-measure PNGs from a local scan."""
    out_dir.mkdir(parents=True, exist_ok=True)
    systems_out: list[dict[str, Any]] = []
    measure_pngs: dict[str, str] = {}
    global_meas = 0

    with Image.open(img_path) as img:
        img_w, img_h = img.size
        for sys_idx, zones in enumerate(zone_systems, start=1):
            if not zones:
                continue
            sx1 = min(z["ulx"] for z in zones) - pad_x
            sy1 = min(z["uly"] for z in zones) - pad_y
            sx2 = max(z["lrx"] for z in zones) + pad_x
            sy2 = max(z["lry"] for z in zones) + pad_y
            sys_crop_box = _clamp_box(sx1, sy1, sx2, sy2, img_w, img_h)
            sys_crop = img.crop(sys_crop_box)
            if sys_crop.width > max_system_width:
                ratio = max_system_width / sys_crop.width
                sys_crop = sys_crop.resize(
                    (max_system_width, max(1, int(round(sys_crop.height * ratio)))),
                    Image.Resampling.LANCZOS,
                )
            sys_png = out_dir / f"{prefix}_sys{sys_idx:02d}.png"
            sys_crop.save(sys_png)

            m_entries: list[dict[str, Any]] = []
            for z in zones:
                global_meas += 1
                mx1 = z["ulx"] - 25
                my1 = z["uly"] - 40
                mx2 = z["lrx"] + 25
                my2 = z["lry"] + 40
                m_crop_box = _clamp_box(mx1, my1, mx2, my2, img_w, img_h)
                m_png = out_dir / f"{prefix}_m{global_meas:03d}.png"
                img.crop(m_crop_box).save(m_png)
                mid = z.get("measure_id") or z.get("zone_id") or f"m{global_meas}"
                measure_pngs[mid] = str(m_png)
                m_entries.append({
                    "page_measure_index": global_meas,
                    "zone_id": z["zone_id"],
                    "measure_id": z.get("measure_id", ""),
                    "png": str(m_png),
                    "bbox": list(m_crop_box),
                })

            systems_out.append({
                "system": sys_idx,
                "png": str(sys_png),
                "bbox": list(sys_crop_box),
                "measures": m_entries,
            })

    return {
        "source_image": str(img_path),
        "image_size": [img_w, img_h],
        "systems": systems_out,
        "measure_pngs": measure_pngs,
    }
