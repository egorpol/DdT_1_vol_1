"""Interactive MEI Review Workbench (v3) HTML generator.

Builds an offline-ready HTML review dashboard (inline CSS/JS, cropped interactive
Verovio SVGs, and relative local facsimile crops) with live in-HTML controls for:
  1. Show / Hide Raw OMR pane (default: Hidden; when shown, placed after AI-Edited MEI
     so Facsimile and AI-Edited MEI always remain immediate neighbors)
  2. Layout orientation: Stacked (Facsimile TOP / AI-Edited MEI BOTTOM) vs Side-by-Side
  3. Review Scope: System + Bars | System-Wide (ideal for sparse music) | Bars Only,
     plus per-system "Bars (N)" expand/collapse overrides
  4. Code view: Full MEI XML (pretty-printed, syntax-highlighted, full-element
     hover/click highlighting, interactive xml:id/#ref/facs cross-linking, Events & Text
     alignment chips) | DSL | DSL + MEI | Hidden
  5. Aligned interactive Verovio SVG hover/click <-> full MEI XML element highlighting
     <-> facsimile measure bounding-box sync (with textarea caret jump in edit mode)
  6. Interactive mei-friend-style Facsimile Bounding-Box Editor (Off / View / Edit) on
     both system strips and a collapsible full-page BSB facsimile view: drag-move,
     8-handle resize, optional Shift/snap neighbor barline adjust, draw new zone,
     delete/unlink zone, reassign <measure @facs>, reset/undo, and <zone> XML diff export
  7. Live in-browser MEI XML editing (measure-by-measure AND system-wide) with instant
     DOMParser XML validation, Reset, Modified badges, and unified-diff export to Chat/JSON
  8. Zoom presets (S / M / L), system-wide & per-measure grading, "Pass all bars" shortcut,
     localStorage persistence of grades, XML edits, zone edits, and view preferences.
"""
from __future__ import annotations

import copy
import html
import json
import os
import re
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from edition_pipeline.edition_config import edition_root_for, load_edition_config

from .dsl import MEI, MEI_NS, XML_ID
from .locale_guard import ensure_c_locale

ET.register_namespace("", MEI_NS)
_XMLNS_ATTR_RE = re.compile(r'\s+xmlns="http://www\.music-encoding\.org/ns/mei"')
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_WORKBENCH_JS_PATH = Path(__file__).with_name("review_workbench.js")

VALID_SCOPES = frozenset({"both", "system", "measures"})
VALID_LAYOUTS = frozenset({"stacked", "side"})
VALID_RAW_MODES = frozenset({"hidden", "shown"})
VALID_CODE_MODES = frozenset({"hidden", "dsl", "mei", "both"})
VALID_ZOOMS = frozenset({"s", "m", "l"})
VALID_ZONE_MODES = frozenset({"off", "view", "edit"})

_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_SVG_NS_MAP = {"s": _SVG_NS}
_XML_ID_ATTR_RE = re.compile(r"""xml:id\s*=\s*(?:"([^"]+)"|'([^']+)')""")

_TEXT_BEARING_TAGS = frozenset({
    "dir", "annot", "syl", "verse", "fing", "dynam", "tempo",
    "rend", "p", "head", "label", "title", "harm", "lyric",
})
_MAX_EVENT_CHIPS = 24


def _parent_depth(rel_path: str) -> int:
    depth = 0
    for part in rel_path.split("/"):
        if part == "..":
            depth += 1
        else:
            break
    return depth


def _rel_src(target: str | Path | None, html_out: Path) -> str:
    if not target:
        return ""
    try:
        abs_target = os.path.abspath(str(target))
        abs_base = os.path.dirname(os.path.abspath(str(html_out)))
        rel_abs = os.path.relpath(abs_target, abs_base).replace(os.sep, "/")
        res_target = str(Path(target).resolve())
        res_base = str(Path(html_out).resolve().parent)
        rel_res = os.path.relpath(res_target, res_base).replace(os.sep, "/")
        # Preserve in-repo symlinks (e.g., 01_.../img -> external corpus) so local HTTP servers rooted at the repo can serve them.
        return rel_res if _parent_depth(rel_res) < _parent_depth(rel_abs) else rel_abs
    except ValueError:
        return str(target)


def _safe_script_json(payload: Any) -> str:
    """Serialize RFC-8259 valid JSON safe for embedding inside an HTML <script> element."""
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def review_meta_sidecar_path(html_path: Path) -> Path:
    """Return the sidecar metadata path ``<review_html>.meta.json`` for ``html_path``."""
    return Path(html_path).with_suffix(".meta.json")


def _atomic_write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_review_meta_sidecar(out_html: Path, review_meta: dict[str, Any]) -> Path:
    """Atomically write ``<out_html>.meta.json`` bound to the HTML file currently on disk."""
    out_html = Path(out_html)
    st = out_html.stat()
    payload = {
        **review_meta,
        "sidecar_version": 1,
        "html_size": int(st.st_size),
        "html_mtime_ns": int(st.st_mtime_ns),
    }
    sidecar = review_meta_sidecar_path(out_html)
    _atomic_write_text(sidecar, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return sidecar


def _indent_preserving_mixed(
    el: ET.Element,
    *,
    space: str = "  ",
    level: int = 0,
    preserve_space: bool = False,
) -> None:
    """Pretty-indent structural XML containers without altering mixed-content, text-bearing, or xml:space='preserve' text."""
    if not isinstance(el.tag, str):
        return
    xml_space = el.get(_XML_SPACE)
    if xml_space == "preserve":
        preserve_space = True
    elif xml_space == "default":
        preserve_space = False
    local_tag = el.tag.rsplit("}", 1)[-1]
    if preserve_space or local_tag in _TEXT_BEARING_TAGS:
        return
    if len(el) == 0:
        return
    has_mixed = bool((el.text and el.text.strip()) or any(ch.tail and ch.tail.strip() for ch in el))
    if has_mixed:
        return
    child_indent = "\n" + space * (level + 1)
    closing_indent = "\n" + space * level
    el.text = child_indent
    for idx, ch in enumerate(el):
        if isinstance(ch.tag, str):
            _indent_preserving_mixed(ch, space=space, level=level + 1, preserve_space=preserve_space)
        ch.tail = child_indent if idx + 1 < len(el) else closing_indent


def _effective_ancestor_preserve_space(root: ET.Element, target: ET.Element) -> bool:
    """Compute effective xml:space state along the ancestor chain from root down to target."""
    def _walk(node: ET.Element, inherited: bool) -> bool | None:
        state = inherited
        if isinstance(node.tag, str):
            sp = node.get(_XML_SPACE)
            if sp == "preserve":
                state = True
            elif sp == "default":
                state = False
        if node is target:
            return state
        for ch in node:
            found = _walk(ch, state)
            if found is not None:
                return found
        return None

    return bool(_walk(root, False))


def _pretty_mei_element(el: ET.Element, *, preserve_space: bool = False) -> str:
    el_copy = copy.deepcopy(el)
    if isinstance(el_copy.tag, str):
        _indent_preserving_mixed(el_copy, space="  ", preserve_space=preserve_space)
    raw = ET.tostring(el_copy, encoding="unicode")
    if isinstance(el_copy.tag, str):
        raw = _XMLNS_ATTR_RE.sub("", raw, count=1)
    return raw.strip()


def _extract_measure_events(m_el: ET.Element) -> list[dict[str, str]]:
    """Extract text & control events in a measure for quick alignment inspection."""
    events: list[dict[str, str]] = []
    # 1. Lyrics (<syl>) and editorial accidentals (<accid func="edit">) attached to notes
    for note in m_el.iter(f"{MEI}note"):
        nid = note.get(XML_ID, "")
        for syl in note.findall(f".//{MEI}syl"):
            txt = "".join(syl.itertext()).strip()
            wp = syl.get("wordpos", "")
            con = syl.get("con", "")
            meta = f"({wp}{'-' if con == 'd' else ''})" if (wp or con) else ""
            events.append({
                "kind": "syl",
                "label": f'syl "{txt}"{meta}',
                "ref": nid,
                "detail": f"→ #{nid}" if nid else "",
            })
        for acc in note.findall(f"{MEI}accid"):
            if acc.get("func") == "edit":
                events.append({
                    "kind": "edit",
                    "label": f"edit accid={acc.get('accid', '?')}",
                    "ref": nid,
                    "detail": f"({acc.get('place', '')}) → #{nid}" if nid else f"({acc.get('place', '')})",
                })

    # 2. Measure-level control events & annotations
    for ch in m_el:
        if not isinstance(ch.tag, str):
            continue
        tag = ch.tag.rsplit("}", 1)[-1]
        cid = ch.get(XML_ID, "")
        if tag in ("dir", "dynam", "tempo"):
            txt = " ".join("".join(ch.itertext()).split())
            sid = (ch.get("startid") or "").removeprefix("#")
            loc = f"→ #{sid}" if sid else f"st.{ch.get('staff', '?')} t={ch.get('tstamp', '?')}"
            events.append({"kind": "dir", "label": f'{tag} "{txt}"', "ref": cid or sid, "detail": loc})
        elif tag == "fing":
            txt = " ".join("".join(ch.itertext()).split())
            ref = (ch.get("startid") or "").removeprefix("#")
            events.append({
                "kind": "fing",
                "label": f"fing {txt}",
                "ref": ref or cid,
                "detail": f"→ #{ref}" if ref else f"t={ch.get('tstamp', '?')}",
            })
        elif tag in ("tie", "slur"):
            sid = (ch.get("startid") or "").removeprefix("#")
            eid = (ch.get("endid") or "").removeprefix("#")
            ts = ch.get("tstamp", "")
            ts2 = ch.get("tstamp2", "")
            span = f"#{sid or ('t=' + ts)}→#{eid or ('t2=' + ts2)}"
            events.append({"kind": tag, "label": tag, "ref": sid or eid or cid, "detail": span})
        elif tag in ("fermata", "ornam", "trill", "mordent", "turn", "pedal"):
            ref = (ch.get("startid") or "").removeprefix("#")
            events.append({
                "kind": "fermata",
                "label": tag,
                "ref": ref or cid,
                "detail": f"→ #{ref}" if ref else f"st.{ch.get('staff', '?')} t={ch.get('tstamp', '?')}",
            })
        elif tag == "repeatMark":
            events.append({
                "kind": "repeat",
                "label": f"repeatMark:{ch.get('func', '')}",
                "ref": cid,
                "detail": f"st.{ch.get('staff', '?')} t={ch.get('tstamp', '?')}",
            })
        elif tag == "annot":
            txt = " ".join("".join(ch.itertext()).split())
            short = (txt[:48] + "…") if len(txt) > 48 else txt
            lbl = ch.get("label") or ch.get("type") or "annot"
            events.append({"kind": "annot", "label": lbl, "ref": cid, "detail": short})
    return events


def group_section_measure_slices(
    sec: ET.Element,
    *,
    surface_id: str | None = None,
) -> tuple[dict[str, tuple[int, int]], list[list[str]]]:
    """Losslessly partition ``<section>`` children into measure slices and system lists.

    Every non-measure child between the previous ``<measure>`` and the next ``<measure>``
    (``<scoreDef>``, ``<sb>``, ``<pb>``, ``<annot>``, ``<dir>``, comments, etc.) is
    attached to that following measure's slice so export and round-trip apply never drop
    intervening section content. When ``surface_id`` is provided on a multi-page work,
    ``systems`` lists only the 1..K systems belonging to that ``<pb facs="#<surface_id>"/>``
    page, while ``measure_slices`` covers all measures in ``<section>``.
    """
    children = list(sec)
    filter_by_surface = bool(surface_id)

    measure_slices: dict[str, tuple[int, int]] = {}
    systems: list[list[str]] = []
    cur_sys: list[str] = []
    pending_start: int | None = None
    in_target_page = not filter_by_surface

    for idx, ch in enumerate(children):
        tag = ch.tag.rsplit("}", 1)[-1] if isinstance(ch.tag, str) else ""
        if tag == "pb":
            if in_target_page and cur_sys:
                systems.append(cur_sys)
                cur_sys = []
            if filter_by_surface:
                pb_surf = (ch.get("facs") or "").removeprefix("#")
                in_target_page = pb_surf == surface_id
            if pending_start is None:
                pending_start = idx
        elif tag == "sb":
            if in_target_page and cur_sys:
                systems.append(cur_sys)
                cur_sys = []
            if pending_start is None:
                pending_start = idx
        elif tag == "measure":
            mid = ch.get(XML_ID, "")
            start = pending_start if pending_start is not None else idx
            pending_start = None
            if mid:
                measure_slices[mid] = (start, idx + 1)
                if in_target_page:
                    cur_sys.append(mid)
        else:
            if pending_start is None:
                pending_start = idx

    if in_target_page and cur_sys:
        systems.append(cur_sys)
    return measure_slices, systems


def extract_edited_mei_details(
    edited_mei: Path,
    bundles: list[dict[str, Any]],
) -> tuple[
    dict[str, str],
    dict[str, list[dict[str, str]]],
    dict[int, str],
    dict[int, list[dict[str, str]]],
]:
    """Extract per-measure and per-system pretty MEI XML and event summaries losslessly."""
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    root = ET.parse(edited_mei, parser=parser).getroot()
    sec = root.find(f".//{MEI}section")
    if sec is None:
        return {}, {}, {}, {}
    sec_preserve_space = _effective_ancestor_preserve_space(root, sec)

    children = list(sec)
    measure_slices, _ = group_section_measure_slices(sec)
    measure_xml: dict[str, str] = {}
    measure_events: dict[str, list[dict[str, str]]] = {}

    for mid, (start_idx, end_idx) in measure_slices.items():
        parts = children[start_idx:end_idx]
        m_el = parts[-1]
        measure_xml[mid] = "\n".join(
            _pretty_mei_element(el, preserve_space=sec_preserve_space) for el in parts
        )
        measure_events[mid] = _extract_measure_events(m_el)

    system_xml: dict[int, str] = {}
    system_events: dict[int, list[dict[str, str]]] = {}
    for b in bundles:
        sys_no = int(b["system"])
        sys_chunks: list[str] = []
        sys_ev: list[dict[str, str]] = []
        for m in b["measures"]:
            mid = m.get("measure_id", "")
            mn = m.get("measure_n", "")
            if mid in measure_xml:
                sys_chunks.append(measure_xml[mid])
            for ev in measure_events.get(mid, []):
                sys_ev.append({**ev, "measure_n": str(mn)})
        system_xml[sys_no] = "\n\n".join(sys_chunks)
        system_events[sys_no] = sys_ev

    return measure_xml, measure_events, system_xml, system_events


def _render_event_chips_html(events: list[dict[str, str]], *, show_measure_prefix: bool = False) -> str:
    if not events:
        return ""
    chips: list[str] = []
    # Cap visible event chips per drawer at _MAX_EVENT_CHIPS (24) to keep cards compact.
    for ev in events[:_MAX_EVENT_CHIPS]:
        kind = html.escape(ev.get("kind", "other"), quote=True)
        prefix = f"m.{html.escape(ev['measure_n'])} " if (show_measure_prefix and ev.get("measure_n")) else ""
        label = html.escape(ev.get("label", ""))
        detail = html.escape(ev.get("detail", ""))
        ref = html.escape(ev.get("ref", ""), quote=True)
        ref_attr = f' data-ref="{ref}" title="Click to highlight #{ref} in MEI XML"' if ref else ""
        chips.append(
            f'<button type="button" class="ev-chip ev-{kind}"{ref_attr}>'
            f'<span class="ev-lbl">{prefix}{label}</span>'
            + (f' <span class="ev-det">{detail}</span>' if detail else "")
            + "</button>"
        )
    if len(events) > _MAX_EVENT_CHIPS:
        chips.append(f'<span class="ev-more">+{len(events) - _MAX_EVENT_CHIPS} more events</span>')
    return f'<div class="event-strip" aria-label="Text and control events">{"".join(chips)}</div>'


def _serialize_svg_node(
    el: ET.Element,
    *,
    mei_ids: set[str] | None = None,
    in_defs: bool = False,
    href_remap: dict[str, str] | None = None,
    override_id: str | None = None,
) -> str:
    """Serialize an SVG ET.Element cleanly without mutating global ET namespace state.

    Outside ``<defs>``, Verovio ``id`` attributes matching known MEI ``xml:id`` values
    (or ``.id-<mei_id>`` split-element classes) are converted to ``data-mei-id`` and raw
    ``id`` attributes are stripped so multiple SVG panes never create duplicate DOM IDs
    or shadow real MEI elements with synthetic Verovio helper IDs (stem/barLine/flag).
    """
    if not isinstance(el.tag, str):
        return ""
    tag = el.tag.rsplit("}", 1)[-1]
    now_in_defs = in_defs or tag == "defs"

    attrs_parts: list[str] = []
    mei_id_val: str | None = None
    cls_val = el.get("class") or ""

    if not now_in_defs:
        raw_id = el.get("id") or ""
        if raw_id and (mei_ids is None or raw_id in mei_ids):
            mei_id_val = raw_id
        elif cls_val:
            for tok in cls_val.split():
                if tok.startswith("id-") and len(tok) > 3:
                    cand = tok[3:]
                    if mei_ids is None or cand in mei_ids:
                        mei_id_val = cand
                        break

    for k, v in el.attrib.items():
        if k == "id" and not now_in_defs:
            continue
        if k == "id" and override_id is not None:
            v = override_id
        if k.startswith(f"{{{_XLINK_NS}}}"):
            aname = "xlink:" + k.rsplit("}", 1)[-1]
        elif k.startswith("{http://www.w3.org/XML/1998/namespace}"):
            aname = "xml:" + k.rsplit("}", 1)[-1]
        elif k.startswith("{"):
            aname = k.rsplit("}", 1)[-1]
        else:
            aname = k
        if href_remap and aname in ("xlink:href", "href") and v.startswith("#"):
            target_id = v[1:]
            if target_id in href_remap:
                v = "#" + href_remap[target_id]
        attrs_parts.append(f' {aname}="{html.escape(v, quote=True)}"')

    if mei_id_val:
        attrs_parts.append(f' data-mei-id="{html.escape(mei_id_val, quote=True)}"')

    attrs_str = "".join(attrs_parts)
    if len(el) == 0 and not el.text:
        return f"<{tag}{attrs_str}/>"

    inner: list[str] = []
    if el.text:
        inner.append(html.escape(el.text))
    for ch in el:
        inner.append(_serialize_svg_node(ch, mei_ids=mei_ids, in_defs=now_in_defs, href_remap=href_remap))
        if ch.tail:
            inner.append(html.escape(ch.tail))
    return f"<{tag}{attrs_str}>{''.join(inner)}</{tag}>"


def extract_interactive_svg_data(
    edited_crops: dict[str, Any] | None,
    *,
    mei_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Slice pre-rendered Verovio page SVGs into per-system interactive inline SVGs.

    Emits one shared hidden ``<defs>`` sprite (deduplicating identical glyph definitions
    and remapping any colliding IDs across multi-page SVGs) and one ``<svg>`` per system
    preserving system-level ``<g class="tie">`` / ``<g class="syl">`` control events.
    """
    if not edited_crops:
        return {"defs_html": "", "system_svgs": {}, "measure_viewboxes": {}}

    systems = edited_crops.get("systems") or []
    measure_viewboxes: dict[str, list[float]] = {
        str(k): [float(x) for x in v]
        for k, v in (edited_crops.get("measure_svg_viewboxes") or {}).items()
        if isinstance(v, (list, tuple)) and len(v) == 4
    }

    parsed_pages: dict[str, tuple[str, str, list[ET.Element], float, float, dict[str, str]]] = {}
    defs_by_id: dict[str, str] = {}
    defs_chunks: list[str] = []
    system_svgs: dict[int, str] = {}
    per_svg_counter: dict[str, int] = {}
    page_counter = 0

    for s_entry in systems:
        svg_raw = s_entry.get("svg")
        if not svg_raw:
            continue
        svg_path = Path(svg_raw)
        if not svg_path.is_file():
            continue
        key = str(svg_path.resolve())
        if key not in parsed_pages:
            try:
                root = ET.parse(svg_path).getroot()
            except ET.ParseError:
                continue
            page_counter += 1
            page_remap: dict[str, str] = {}
            defs_el = root.find(f".//{{{_SVG_NS}}}defs")
            if defs_el is not None:
                def_children = list(defs_el)
                # Fixed-point pass: detect colliding IDs (including wrapper defs with forward
                # or backward internal <use xlink:href="#..."> references) before deduplicating.
                changed = True
                while changed:
                    changed = False
                    for ch in def_children:
                        cid = ch.get("id")
                        if not cid or cid in page_remap:
                            continue
                        candidate = _serialize_svg_node(
                            ch, mei_ids=mei_ids, in_defs=True, href_remap=page_remap or None
                        )
                        if cid in defs_by_id and defs_by_id[cid] != candidate:
                            new_id = f"{cid}-p{page_counter}"
                            while new_id in defs_by_id or new_id in page_remap.values():
                                new_id += "x"
                            page_remap[cid] = new_id
                            changed = True
                for ch in def_children:
                    cid = ch.get("id")
                    if not cid:
                        defs_chunks.append(
                            _serialize_svg_node(ch, mei_ids=mei_ids, in_defs=True, href_remap=page_remap or None)
                        )
                        continue
                    eff_id = page_remap.get(cid, cid)
                    final_def = _serialize_svg_node(
                        ch,
                        mei_ids=mei_ids,
                        in_defs=True,
                        href_remap=page_remap or None,
                        override_id=(eff_id if eff_id != cid else None),
                    )
                    if eff_id not in defs_by_id:
                        defs_by_id[eff_id] = final_def
                        defs_chunks.append(final_def)
            def_svg = root.find(".//s:svg[@class='definition-scale']", _SVG_NS_MAP)
            vb_str = (def_svg.get("viewBox") if def_svg is not None else None) or "0 0 28000 33120"
            vb_parts = [float(p) for p in vb_str.split()]
            def_w, def_h = (vb_parts[2], vb_parts[3]) if len(vb_parts) == 4 else (28000.0, 33120.0)
            pm = (def_svg if def_svg is not None else root).find(".//s:g[@class='page-margin']", _SVG_NS_MAP)
            pm_transform = pm.get("transform", "") if pm is not None else ""
            search_root = pm if pm is not None else (def_svg if def_svg is not None else root)
            sys_els = [
                g for g in search_root.findall(".//s:g", _SVG_NS_MAP)
                if "system" in (g.get("class") or "").split()
            ]
            parsed_pages[key] = (pm_transform, vb_str, sys_els, def_w, def_h, page_remap)

        pm_transform, _, sys_els, def_w, def_h, page_remap = parsed_pages[key]
        per_svg_counter[key] = per_svg_counter.get(key, 0) + 1
        idx_1based = int(s_entry.get("page_system_index") or per_svg_counter[key])
        if idx_1based < 1 or idx_1based > len(sys_els):
            continue
        sys_el = sys_els[idx_1based - 1]
        sys_no = int(s_entry["system"])
        vb = s_entry.get("svg_viewbox")
        if isinstance(vb, (list, tuple)) and len(vb) == 4:
            vx, vy, vw, vh = (float(vb[0]), float(vb[1]), max(1.0, float(vb[2])), max(1.0, float(vb[3])))
        else:
            vx, vy, vw, vh = (0.0, 0.0, def_w, def_h)

        sys_inner = _serialize_svg_node(
            sys_el, mei_ids=mei_ids, in_defs=False, href_remap=page_remap or None
        )
        pm_open = f'<g class="page-margin" transform="{html.escape(pm_transform, quote=True)}">' if pm_transform else '<g class="page-margin">'
        vb_attr = f"{vx:g} {vy:g} {vw:g} {vh:g}"
        system_svgs[sys_no] = (
            f'<svg class="verovio-svg" data-vrv-kind="system" data-system="{sys_no}" '
            f'viewBox="{vb_attr}" width="{vw / 10.0:.1f}" height="{vh / 10.0:.1f}" '
            f'xmlns="{_SVG_NS}" xmlns:xlink="{_XLINK_NS}">'
            f'{pm_open}{sys_inner}</g></svg>'
        )

    defs_html = ""
    if defs_chunks:
        defs_html = (
            f'<svg class="svg-defs-sprite" aria-hidden="true" '
            f'style="position:absolute;width:0;height:0;overflow:hidden" '
            f'xmlns="{_SVG_NS}" xmlns:xlink="{_XLINK_NS}">'
            f'<defs>{"".join(defs_chunks)}</defs></svg>'
        )

    return {
        "defs_html": defs_html,
        "system_svgs": system_svgs,
        "measure_viewboxes": measure_viewboxes,
    }


def extract_facsimile_details(
    edited_mei: Path | None,
    bundles: list[dict[str, Any]],
    facs_crops: dict[str, Any] | None,
    out_html: Path,
    *,
    bsb_stem: str = "",
    surface_index: int | None = None,
) -> dict[str, Any]:
    """Extract authoritative <surface> and <zone> metadata plus clamped crop boxes."""
    measure_sys: dict[str, int] = {}
    measure_n_map: dict[str, str] = {}
    ordered_measures: list[dict[str, Any]] = []
    for b in bundles:
        sys_no = int(b["system"])
        for m in b.get("measures", []):
            mid = m.get("measure_id", "")
            mn = str(m.get("measure_n", ""))
            if mid:
                measure_sys[mid] = sys_no
                measure_n_map[mid] = mn
                ordered_measures.append({
                    "measure_id": mid,
                    "measure_n": mn,
                    "system": sys_no,
                    "facs_zone_id": "",
                })

    surface_id = ""
    surf_ulx = 0
    surf_uly = 0
    surf_lrx = 0
    surf_lry = 0
    graphic_w = 0
    graphic_h = 0
    zones_out: list[dict[str, Any]] = []
    measure_facs: dict[str, str] = {}
    existing_mei_ids: list[str] = []
    chosen_surf: ET.Element | None = None

    if edited_mei is not None and Path(edited_mei).is_file():
        root = ET.parse(edited_mei).getroot()
        existing_mei_ids = sorted({el.get(XML_ID, "") for el in root.iter() if el.get(XML_ID)})
        for m_el in root.findall(f".//{MEI}measure"):
            mid = m_el.get(XML_ID, "")
            facs_toks = [t.removeprefix("#") for t in (m_el.get("facs") or "").split() if t]
            if mid and facs_toks:
                measure_facs[mid] = facs_toks[0]

        bundle_zone_ids = {measure_facs[m["measure_id"]] for m in ordered_measures if m["measure_id"] in measure_facs}
        surfaces = root.findall(f".//{MEI}facsimile/{MEI}surface")
        if surface_index is not None and 1 <= surface_index <= len(surfaces):
            chosen_surf = surfaces[surface_index - 1]
        elif surfaces:
            best_overlap = -1
            for s_el in surfaces:
                s_zids = {z.get(XML_ID, "") for z in s_el.findall(f"{MEI}zone")}
                ov = len(s_zids & bundle_zone_ids)
                if ov > best_overlap:
                    best_overlap = ov
                    chosen_surf = s_el

        if chosen_surf is not None:
            surface_id = chosen_surf.get(XML_ID, "")
            g_el = chosen_surf.find(f"{MEI}graphic")
            graphic_w = int(round(float(g_el.get("width") or 0))) if g_el is not None else 0
            graphic_h = int(round(float(g_el.get("height") or 0))) if g_el is not None else 0
            has_surf_box = all(chosen_surf.get(k) is not None for k in ("ulx", "uly", "lrx", "lry"))
            if has_surf_box:
                surf_ulx = int(round(float(chosen_surf.get("ulx") or 0)))
                surf_uly = int(round(float(chosen_surf.get("uly") or 0)))
                surf_lrx = int(round(float(chosen_surf.get("lrx") or 0)))
                surf_lry = int(round(float(chosen_surf.get("lry") or 0)))
            else:
                surf_ulx, surf_uly = 0, 0
                surf_lrx = int(round(float(chosen_surf.get("lrx") or graphic_w or 0)))
                surf_lry = int(round(float(chosen_surf.get("lry") or graphic_h or 0)))

            zone_to_measure = {zid: mid for mid, zid in measure_facs.items() if mid in measure_sys}
            for z_el in chosen_surf.findall(f"{MEI}zone"):
                if z_el.get("type") not in (None, "measure"):
                    continue
                zid = z_el.get(XML_ID, "")
                if not zid:
                    continue
                ulx = int(round(float(z_el.get("ulx") or 0)))
                uly = int(round(float(z_el.get("uly") or 0)))
                lrx = int(round(float(z_el.get("lrx") or 0)))
                lry = int(round(float(z_el.get("lry") or 0)))
                mid = zone_to_measure.get(zid, "")
                zones_out.append({
                    "zone_id": zid,
                    "ulx": ulx,
                    "uly": uly,
                    "lrx": lrx,
                    "lry": lry,
                    "measure_id": mid,
                    "measure_n": measure_n_map.get(mid, ""),
                    "system": measure_sys.get(mid, 0),
                })

    for m_rec in ordered_measures:
        m_rec["facs_zone_id"] = measure_facs.get(m_rec["measure_id"], "")

    facs_crops = facs_crops or {}
    img_size_raw = facs_crops.get("image_size")
    img_w = int(img_size_raw[0]) if isinstance(img_size_raw, (list, tuple)) and len(img_size_raw) == 2 else 0
    img_h = int(img_size_raw[1]) if isinstance(img_size_raw, (list, tuple)) and len(img_size_raw) == 2 else 0
    if (img_w <= 0 or img_h <= 0) and facs_crops.get("source_image") and Path(facs_crops["source_image"]).is_file():
        try:
            from PIL import Image
            with Image.open(facs_crops["source_image"]) as im:
                img_w, img_h = im.size
        except Exception:
            pass
    if surf_lrx <= surf_ulx and (graphic_w > 0 or img_w > 0):
        surf_ulx, surf_lrx = 0, (graphic_w or img_w)
    if surf_lry <= surf_uly and (graphic_h > 0 or img_h > 0):
        surf_uly, surf_lry = 0, (graphic_h or img_h)

    surf_w = max(0, surf_lrx - surf_ulx)
    surf_h = max(0, surf_lry - surf_uly)

    def _image_crop_to_surface_box(box: list[Any] | tuple[Any, ...]) -> list[int]:
        px1, py1, px2, py2 = (float(v) for v in box)
        if img_w > 0 and img_h > 0 and surf_w > 0 and surf_h > 0:
            # Clamp pixel box to JPEG dimensions first, then map linearly into MEI surface space.
            px1 = max(0.0, min(float(img_w - 1), px1))
            py1 = max(0.0, min(float(img_h - 1), py1))
            px2 = max(px1 + 1.0, min(float(img_w), px2))
            py2 = max(py1 + 1.0, min(float(img_h), py2))
            sx = surf_w / float(img_w)
            sy = surf_h / float(img_h)
            x1 = int(round(surf_ulx + px1 * sx))
            y1 = int(round(surf_uly + py1 * sy))
            x2 = int(round(surf_ulx + px2 * sx))
            y2 = int(round(surf_uly + py2 * sy))
        else:
            x1, y1, x2, y2 = (int(round(v)) for v in (px1, py1, px2, py2))
        if surf_w > 0 and surf_h > 0:
            x1 = max(surf_ulx, min(surf_lrx - 1, x1))
            y1 = max(surf_uly, min(surf_lry - 1, y1))
            x2 = max(x1 + 1, min(surf_lrx, x2))
            y2 = max(y1 + 1, min(surf_lry, y2))
        return [x1, y1, x2, y2]

    system_crops: dict[str, list[int]] = {}
    measure_crops: dict[str, list[int]] = {}
    for s_rec in facs_crops.get("systems") or []:
        bbox = s_rec.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            system_crops[str(int(s_rec["system"]))] = _image_crop_to_surface_box(bbox)
        for m_rec in s_rec.get("measures") or []:
            mbbox = m_rec.get("bbox")
            mmid = str(m_rec.get("measure_id") or "")
            if mmid and isinstance(mbbox, (list, tuple)) and len(mbbox) == 4:
                measure_crops[mmid] = _image_crop_to_surface_box(mbbox)

    page_image = ""
    repo_root = edition_root_for(edited_mei or out_html)
    cfg = load_edition_config(repo_root)
    src_img = facs_crops.get("source_image")
    if src_img and Path(src_img).is_file():
        src_path = Path(src_img)
        in_repo_cand = cfg.corpus_path(repo_root) / cfg.paths.img_subdir / src_path.name
        if in_repo_cand.is_file():
            try:
                if os.path.samefile(in_repo_cand, src_path):
                    src_path = in_repo_cand
            except OSError:
                pass
        page_image = _rel_src(src_path, out_html)
    else:
        cand_stems: list[str] = []
        if bsb_stem:
            cand_stems.append(bsb_stem)
        if chosen_surf is not None:
            g_el = chosen_surf.find(f"{MEI}graphic")
            g_target = g_el.get("target", "") if g_el is not None else ""
            number = cfg.parse_page_number(g_target)
            if number is not None:
                cand_stems.append(cfg.page_stem(number))
        for st in cand_stems:
            cand = cfg.img_path(repo_root, st)
            if cand.is_file():
                page_image = _rel_src(cand, out_html)
                break

    return {
        "surface_id": surface_id,
        "has_facsimile": chosen_surf is not None,
        "surface_bounds": {
            "ulx": surf_ulx,
            "uly": surf_uly,
            "lrx": surf_lrx,
            "lry": surf_lry,
        },
        "width": surf_w,
        "height": surf_h,
        "image_size": [img_w, img_h] if (img_w > 0 and img_h > 0) else None,
        "page_image": page_image,
        "system_crops": system_crops,
        "measure_crops": measure_crops,
        "zones": zones_out,
        "measures": ordered_measures,
        "existing_mei_ids": existing_mei_ids,
    }


def _extract_default_instrument(root: ET.Element) -> tuple[str, int | None, str]:
    """Read opening <scoreDef> <instrDef midi.instrnum> to pick an offline synth default.

    Prefers explicit per-staff ``<staffDef>/<instrDef>`` elements (as written by
    ``assemble_work_mei.py``). Falls back to a parent ``<staffGrp>/<instrDef>`` while
    ignoring the raw ``musiconn.scoresearch`` OMR placeholder
    (``midi.instrnum="0"`` with ``midi.volume="77%"`` on ``<staffGrp>``).
    """
    opening = root.find(f".//{MEI}music//{MEI}scoreDef")
    if opening is None:
        opening = root.find(f".//{MEI}scoreDef")
    if opening is None:
        return ("organ", None, "")

    instr = None
    for sdef in opening.iter(f"{MEI}staffDef"):
        instr = sdef.find(f"{MEI}instrDef")
        if instr is not None:
            break

    if instr is None:
        parents = {child: parent for parent in opening.iter() for child in parent}
        for sdef in opening.iter(f"{MEI}staffDef"):
            parent = parents.get(sdef)
            if parent is None:
                continue
            cand = parent.find(f"{MEI}instrDef")
            if cand is None:
                continue
            # Raw OMR MusicXML->MEI emits a placeholder <instrDef midi.instrnum="0" midi.volume="77%"/> on <staffGrp>.
            if (cand.get("midi.instrnum") or "").strip() == "0" and (cand.get("midi.volume") or "").strip() == "77%":
                continue
            instr = cand
            break

    if instr is None:
        return ("organ", None, "")

    raw_prog = (instr.get("midi.instrnum") or "").strip()
    if not raw_prog:
        return ("organ", None, "")
    try:
        prog = int(raw_prog)
    except ValueError:
        return ("organ", None, "")
    if prog < 0 or prog > 127:
        return ("organ", None, "")
    if prog == 6:
        return ("harpsichord", prog, "Harpsichord (GM 6)")
    if 0 <= prog <= 5:
        label = "Piano (GM 0)" if prog == 0 else f"Piano (GM {prog})"
        return ("piano", prog, label)
    if 16 <= prog <= 20:
        label = "Church organ (GM 19)" if prog == 19 else f"Organ (GM {prog})"
        return ("organ", prog, label)
    return ("organ", prog, f"GM {prog}")


def _extract_page_tempo_metadata(
    tm: list[dict[str, Any]],
    measures_out: dict[str, list[int]],
) -> tuple[float, bool]:
    """Compute opening base quarter-note BPM and multi-tempo flag for the reviewed page."""
    if measures_out:
        page_start_ms = min(w[0] for w in measures_out.values())
        page_end_ms = max(w[1] for w in measures_out.values())
    else:
        page_start_ms = 0
        page_end_ms = max((int(round(float(e.get("tstamp", 0) or 0))) for e in tm), default=0)

    opening_tempo: float | None = None
    in_page_tempos: list[tuple[int, float]] = []
    for entry in tm:
        t_raw = entry.get("tempo")
        if t_raw is None:
            continue
        try:
            t_val = float(t_raw)
        except (TypeError, ValueError):
            continue
        if not (t_val > 0 and t_val == t_val and t_val != float("inf")):
            continue
        ts = int(round(float(entry.get("tstamp", 0) or 0)))
        if ts <= page_start_ms:
            opening_tempo = t_val
        elif ts < page_end_ms:
            in_page_tempos.append((ts, t_val))

    if opening_tempo is None:
        cutoff_ms = in_page_tempos[0][0] if in_page_tempos else page_end_ms
        in_range_pts: list[tuple[float, float]] = []
        all_pts: list[tuple[float, float]] = []
        for entry in tm:
            q_raw = entry.get("qstamp")
            t_raw = entry.get("tstamp")
            if q_raw is None or t_raw is None:
                continue
            try:
                q_val = float(q_raw)
                t_ms = float(t_raw)
            except (TypeError, ValueError):
                continue
            all_pts.append((q_val, t_ms))
            if page_start_ms <= t_ms <= cutoff_ms:
                in_range_pts.append((q_val, t_ms))

        pts = in_range_pts if len(in_range_pts) >= 2 else all_pts
        if len(pts) >= 2:
            dq = pts[-1][0] - pts[0][0]
            dt = pts[-1][1] - pts[0][1]
            if dq > 0 and dt > 0:
                opening_tempo = (dq / (dt / 1000.0)) * 60.0

    base_bpm = opening_tempo if (opening_tempo is not None and opening_tempo > 0) else 120.0
    if abs(base_bpm - round(base_bpm)) < 0.05:
        base_bpm = float(round(base_bpm))
    else:
        base_bpm = round(base_bpm, 2)

    distinct_tempos: list[float] = [base_bpm]
    for _, t_val in in_page_tempos:
        if all(abs(t_val - prev) > 0.05 for prev in distinct_tempos):
            distinct_tempos.append(t_val)
    return base_bpm, len(distinct_tempos) > 1


def extract_audio_data(
    edited_mei: Path | None,
    bundles: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract compact offline Web Audio playback events and measure windows via Verovio.

    Filters events strictly to the measures shown on this review page (supporting both
    single-page Stage 3 files and multi-page assembled ``--work-mei`` slices) while using
    the full Verovio timemap so boundary measures keep exact end times and cross-page ties
    never silence page-opening notes.
    """
    empty: dict[str, Any] = {
        "has_audio": False,
        "base_bpm": 120.0,
        "has_tempo_changes": False,
        "default_timbre": "organ",
        "encoded_program": None,
        "encoded_instrument_label": "",
        "staves": [],
        "measures": {},
        "systems": {},
        "notes": [],
    }
    if edited_mei is None or not Path(edited_mei).is_file():
        return empty

    sys_measure_ids: dict[int, list[str]] = {}
    bundle_measure_ids: list[str] = []
    for b in bundles:
        sys_no = int(b["system"])
        mids: list[str] = []
        for m in b.get("measures", []):
            mid = m.get("measure_id", "")
            if mid:
                mids.append(mid)
                bundle_measure_ids.append(mid)
        sys_measure_ids[sys_no] = mids

    bundle_measure_set = set(bundle_measure_ids)
    if not bundle_measure_set:
        return empty

    try:
        root = ET.parse(edited_mei).getroot()
    except ET.ParseError:
        return empty

    # Staff labels from initial <staffDef> (e.g. "S1 (G2)", "S2 (F4)", "S3 (C4)")
    staff_labels: dict[int, str] = {}
    for sd in root.findall(f".//{MEI}staffDef"):
        sn_raw = sd.get("n")
        if not sn_raw or not sn_raw.isdigit():
            continue
        sn = int(sn_raw)
        if sn in staff_labels:
            continue
        clef_shape = sd.get("clef.shape") or ""
        clef_line = sd.get("clef.line") or ""
        if not clef_shape:
            c_el = sd.find(f"{MEI}clef")
            if c_el is not None:
                clef_shape = c_el.get("shape") or ""
                clef_line = c_el.get("line") or ""
        clef_tag = f"{clef_shape}{clef_line}" if clef_shape else ""
        staff_labels[sn] = f"S{sn} ({clef_tag})" if clef_tag else f"Staff {sn}"

    # Map every MEI <note xml:id> -> (measure_id, staff_n) and collect tie continuations.
    note_meta: dict[str, tuple[str, int]] = {}
    present_staves: set[int] = set()
    tie_prev_by_end: dict[str, str] = {}
    attr_tie_open: dict[tuple[int, str, str, str], str] = {}

    for m_el in root.findall(f".//{MEI}measure"):
        mid = m_el.get(XML_ID, "")
        in_page = mid in bundle_measure_set
        for s_el in m_el.findall(f"{MEI}staff"):
            sn_raw = s_el.get("n") or "1"
            sn = int(sn_raw) if sn_raw.isdigit() else 1
            if in_page:
                present_staves.add(sn)
            for l_el in s_el.findall(f"{MEI}layer"):
                ln = l_el.get("n") or "1"
                for n_el in l_el.findall(f".//{MEI}note"):
                    nid = n_el.get(XML_ID, "")
                    if not nid:
                        continue
                    if in_page:
                        note_meta[nid] = (mid, sn)
                    # Fallback for @tie="i|m|t" encoding when explicit <tie> elements are absent.
                    t_attr = (n_el.get("tie") or "").strip()
                    pkey = (sn, ln, n_el.get("pname") or "", n_el.get("oct") or "")
                    if t_attr in ("m", "t") and pkey in attr_tie_open:
                        tie_prev_by_end.setdefault(nid, attr_tie_open[pkey])
                    if t_attr in ("i", "m"):
                        attr_tie_open[pkey] = nid
                    elif t_attr == "t":
                        attr_tie_open.pop(pkey, None)

    # Explicit <tie startid="#a" endid="#b"> takes priority; open circular-repeat ties without startid are ignored.
    for t_el in root.findall(f".//{MEI}tie"):
        sid = (t_el.get("startid") or "").strip().lstrip("#")
        eid = (t_el.get("endid") or "").strip().lstrip("#")
        if sid and eid and sid != eid:
            tie_prev_by_end[eid] = sid

    try:
        ensure_c_locale()
        import verovio

        tk = verovio.toolkit()
        tk.setOptions({"breaks": "encoded", "expandNever": True})
        if not tk.loadFile(str(edited_mei)):
            return empty
        tm = tk.renderToTimemap({"includeMeasures": True, "includeRests": True})
    except Exception:
        return empty

    if not isinstance(tm, list) or not tm:
        return empty

    # Measure start/end windows across the full timemap so final page measures keep exact end_ms.
    measure_on_seq: list[tuple[str, int]] = []
    last_tstamp = 0
    for entry in tm:
        ts = int(round(float(entry.get("tstamp", 0) or 0)))
        if ts > last_tstamp:
            last_tstamp = ts
        m_on = entry.get("measureOn")
        if m_on:
            measure_on_seq.append((str(m_on), ts))

    all_measure_windows: dict[str, list[int]] = {}
    for idx, (mid, start_ms) in enumerate(measure_on_seq):
        end_ms = measure_on_seq[idx + 1][1] if idx + 1 < len(measure_on_seq) else last_tstamp
        if end_ms < start_ms:
            end_ms = start_ms
        all_measure_windows[mid] = [start_ms, end_ms]

    measures_out: dict[str, list[int]] = {
        mid: list(all_measure_windows[mid])
        for mid in bundle_measure_ids
        if mid in all_measure_windows
    }

    raw_notes: list[dict[str, Any]] = []
    seen_note_ids: set[str] = set()
    for entry in tm:
        for nid_raw in entry.get("on") or ():
            nid = str(nid_raw)
            if nid in seen_note_ids or nid not in note_meta:
                continue
            mv = tk.getMIDIValuesForElement(nid)
            if not isinstance(mv, dict) or "pitch" not in mv:
                continue
            try:
                pitch = int(round(float(mv["pitch"])))
                t_ms = int(round(float(mv.get("time", entry.get("tstamp", 0)))))
                d_ms = max(1, int(round(float(mv.get("duration", 0)))))
            except (TypeError, ValueError):
                continue
            if pitch < 0 or pitch > 127:
                continue
            seen_note_ids.add(nid)
            mid, sn = note_meta[nid]
            raw_notes.append({
                "id": nid,
                "mid": mid,
                "staff": sn,
                "t": t_ms,
                "d": d_ms,
                "pitch": pitch,
            })
            if mid not in all_measure_windows:
                if mid in measures_out:
                    measures_out[mid][0] = min(measures_out[mid][0], t_ms)
                    measures_out[mid][1] = max(measures_out[mid][1], t_ms + d_ms)
                else:
                    measures_out[mid] = [t_ms, t_ms + d_ms]

    if not raw_notes and not measures_out:
        return empty

    by_id = {n["id"]: n for n in raw_notes}
    raw_notes.sort(key=lambda n: (n["t"], n["staff"], n["pitch"], n["id"]))

    notes_out: list[list[Any]] = []
    for n in raw_notes:
        prev_id = tie_prev_by_end.get(n["id"], "")
        if prev_id:
            prev_n = by_id.get(prev_id)
            if (
                prev_n is None
                or prev_n["pitch"] != n["pitch"]
                or prev_n["staff"] != n["staff"]
                or abs((prev_n["t"] + prev_n["d"]) - n["t"]) > 25
            ):
                prev_id = ""
        row: list[Any] = [n["id"], n["mid"], n["staff"], n["t"], n["d"], n["pitch"]]
        if prev_id:
            row.append(prev_id)
        notes_out.append(row)

    systems_out: dict[str, list[int]] = {}
    for sys_no, mids in sys_measure_ids.items():
        wins = [measures_out[mid] for mid in mids if mid in measures_out]
        if wins:
            systems_out[str(sys_no)] = [min(w[0] for w in wins), max(w[1] for w in wins)]

    staves_out = [
        {"n": sn, "label": staff_labels.get(sn, f"Staff {sn}")}
        for sn in sorted(present_staves)
    ]
    base_bpm, has_tempo_changes = _extract_page_tempo_metadata(tm, measures_out)
    default_timbre, encoded_program, encoded_instrument_label = _extract_default_instrument(root)

    return {
        "has_audio": bool(notes_out),
        "base_bpm": base_bpm,
        "has_tempo_changes": has_tempo_changes,
        "default_timbre": default_timbre,
        "encoded_program": encoded_program,
        "encoded_instrument_label": encoded_instrument_label,
        "staves": staves_out,
        "measures": measures_out,
        "systems": systems_out,
        "notes": notes_out,
    }


def _validate_choice(name: str, value: str, valid: frozenset[str]) -> str:
    if value not in valid:
        raise ValueError(f"Invalid {name}={value!r}; expected one of {sorted(valid)}")
    return value


def build_3pane_review_html(
    *,
    title: str,
    bsb_stem: str,
    printed_page: int,
    bundles: list[dict[str, Any]],
    raw_crops: dict[str, Any] | None,
    edited_crops: dict[str, Any] | None,
    raw_dsl_by_measure: dict[str, dict[str, list[str]]],
    gate_report: dict[str, Any],
    out_html: Path,
    edited_mei_path: Path | None = None,
    edited_mei_by_measure: dict[str, str] | None = None,
    events_by_measure: dict[str, list[dict[str, str]]] | None = None,
    edited_mei_by_system: dict[int, str] | None = None,
    events_by_system: dict[int, list[dict[str, str]]] | None = None,
    facs_crops: dict[str, Any] | None = None,
    facsimile_data: dict[str, Any] | None = None,
    surface_index: int | None = None,
    physical_bsb_stem: str | None = None,
    unit_id: str | None = None,
    default_scope: str = "both",
    default_layout: str = "stacked",
    default_raw: str = "hidden",
    default_code: str = "mei",
    default_zoom: str = "m",
    default_zones: str = "view",
    stage0_dir: Path | None = None,
    render_mode: str | None = None,
    facs_image_path: Path | None = None,
    position_data: dict[str, Any] | None = None,
    storage_prefix: str = "ddt-01-review-v2:",
    api_path: str = "/api/review-state",
    calibration_mode: bool = False,
) -> Path:
    """Write the interactive Review Workbench (v3) HTML page and return its path."""
    _validate_choice("default_scope", default_scope, VALID_SCOPES)
    _validate_choice("default_layout", default_layout, VALID_LAYOUTS)
    _validate_choice("default_raw", default_raw, VALID_RAW_MODES)
    _validate_choice("default_code", default_code, VALID_CODE_MODES)
    _validate_choice("default_zoom", default_zoom, VALID_ZOOMS)
    _validate_choice("default_zones", default_zones, VALID_ZONE_MODES)
    if calibration_mode:
        position_data = None
        raw_crops = None
        gate_report = {
            **(gate_report or {}),
            "passed": True,
            "blocking_error_count": 0,
            "warning_count": 0,
            "blocking_errors": [],
            "warnings": [],
        }

    if edited_mei_path is not None and any(
        x is None
        for x in (edited_mei_by_measure, events_by_measure, edited_mei_by_system, events_by_system)
    ):
        ex_m_mei, ex_m_ev, ex_s_mei, ex_s_ev = extract_edited_mei_details(Path(edited_mei_path), bundles)
        if edited_mei_by_measure is None:
            edited_mei_by_measure = ex_m_mei
        if events_by_measure is None:
            events_by_measure = ex_m_ev
        if edited_mei_by_system is None:
            edited_mei_by_system = ex_s_mei
        if events_by_system is None:
            events_by_system = ex_s_ev

    edited_mei_by_measure = edited_mei_by_measure or {}
    events_by_measure = events_by_measure or {}
    edited_mei_by_system = edited_mei_by_system or {}
    events_by_system = events_by_system or {}

    out_html = Path(out_html).resolve()
    out_html.parent.mkdir(parents=True, exist_ok=True)

    mei_ids: set[str] = set()
    for xml_chunk in (*edited_mei_by_measure.values(), *edited_mei_by_system.values()):
        for m1, m2 in _XML_ID_ATTR_RE.findall(xml_chunk or ""):
            mei_ids.add(m1 or m2)
    if not mei_ids and edited_mei_path is not None and Path(edited_mei_path).is_file():
        mei_root = ET.parse(edited_mei_path).getroot()
        for el in mei_root.iter():
            xid = el.get(XML_ID)
            if xid:
                mei_ids.add(xid)

    svg_data = extract_interactive_svg_data(edited_crops, mei_ids=mei_ids or None)
    system_svgs = svg_data["system_svgs"]
    measure_viewboxes = svg_data["measure_viewboxes"]

    if facsimile_data is None:
        facsimile_data = extract_facsimile_details(
            edited_mei_path,
            bundles,
            facs_crops,
            out_html,
            bsb_stem=bsb_stem,
            surface_index=surface_index,
        )

    audio_data = extract_audio_data(edited_mei_path, bundles)
    audio_measure_windows = audio_data.get("measures") or {}
    audio_system_windows = audio_data.get("systems") or {}
    has_audio = bool(audio_data.get("has_audio"))
    audio_base_bpm = float(audio_data.get("base_bpm") or 120.0)
    audio_bpm_val = max(1, round(audio_base_bpm))
    audio_bpm_min = max(1, round(audio_base_bpm * 0.25))
    audio_bpm_max = max(audio_bpm_min + 1, round(audio_base_bpm * 3.0))
    audio_default_timbre = str(audio_data.get("default_timbre") or "organ")
    audio_encoded_instr_label = str(audio_data.get("encoded_instrument_label") or "")
    audio_timbre_title = (
        f"Offline Web Audio synthesis · MEI encoded: {audio_encoded_instr_label}"
        if audio_encoded_instr_label
        else "Offline Web Audio synthesis (default: Organ)"
    )
    audio_bpm_title = (
        "Effective quarter-note BPM scaled from opening encoded tempo (page has tempo changes)"
        if audio_data.get("has_tempo_changes")
        else f"Effective quarter-note BPM (100% = ♩ {audio_bpm_val})"
    )

    raw_crops = raw_crops or {}
    edited_crops = edited_crops or {}
    raw_sys_map = {s["system"]: s for s in raw_crops.get("systems", [])}
    raw_meas_map = raw_crops.get("measure_pngs", {})
    ed_sys_map = {s["system"]: s for s in edited_crops.get("systems", [])}
    ed_meas_map = edited_crops.get("measure_pngs", {})

    total_bars = sum(len(b["measures"]) for b in bundles)
    repo_root = edition_root_for(edited_mei_path or out_html)
    cfg = load_edition_config(repo_root)
    number = cfg.parse_page_number(bsb_stem)
    resolved_physical_stem = physical_bsb_stem or (cfg.page_stem(number) if number is not None else "")

    def repo_rel(path: Path | None) -> str:
        return os.path.relpath(path.resolve(), repo_root) if path is not None else ""

    # Normalize optional CV notehead-position data & map pixel coordinates into surface space.
    pos_payload: dict[str, Any] = {}
    pos_measures: dict[str, dict[str, Any]] = {}
    pos_rulers_by_sys: dict[str, Any] = {}
    if isinstance(position_data, dict) and position_data:
        s_bounds_pos = facsimile_data.get("surface_bounds") or {}
        s_ulx = float(s_bounds_pos.get("ulx", 0))
        s_uly = float(s_bounds_pos.get("uly", 0))
        s_w = float(facsimile_data.get("width") or 0)
        s_h = float(facsimile_data.get("height") or 0)
        p_im = position_data.get("image_size") or facsimile_data.get("image_size")
        im_w = float(p_im[0]) if isinstance(p_im, (list, tuple)) and len(p_im) == 2 else 0.0
        im_h = float(p_im[1]) if isinstance(p_im, (list, tuple)) and len(p_im) == 2 else 0.0
        scale_x = (s_w / im_w) if (im_w > 0 and s_w > 0) else 1.0
        scale_y = (s_h / im_h) if (im_h > 0 and s_h > 0) else 1.0

        def _map_pt(px: float, py: float) -> list[float]:
            return [round(s_ulx + float(px) * scale_x, 1), round(s_uly + float(py) * scale_y, 1)]

        for mid_k, mrec in (position_data.get("measures") or {}).items():
            mc = dict(mrec)
            mapped_fn = []
            for fn in mrec.get("flagged_notes") or []:
                fc = dict(fn)
                if "abs_x" in fc and "abs_y_enc" in fc:
                    mx, my = _map_pt(fc["abs_x"], fc["abs_y_enc"])
                    fc["surf_x"] = mx
                    fc["surf_y_enc"] = my
                    if "abs_y_best" in fc:
                        _, myb = _map_pt(fc["abs_x"], fc["abs_y_best"])
                        fc["surf_y_best"] = myb
                mapped_fn.append(fc)
            mc["flagged_notes"] = mapped_fn
            pos_measures[str(mid_k)] = mc

        for sk_raw, rsys in (position_data.get("rulers_by_system") or {}).items():
            staves_mapped = []
            for st_r in rsys.get("staves") or []:
                lines_mapped = [
                    [_map_pt(pt[0], pt[1]) for pt in line_pts]
                    for line_pts in (st_r.get("lines") or [])
                ]
                staves_mapped.append({
                    "staff_n": st_r.get("staff_n"),
                    "clef": st_r.get("clef", ""),
                    "median_spacing": round(float(st_r.get("median_spacing", 18.4)) * scale_y, 2),
                    "line_labels": list(st_r.get("line_labels") or []),
                    "lines": lines_mapped,
                })
            pos_rulers_by_sys[str(sk_raw)] = {
                "system": rsys.get("system"),
                "staves": staves_mapped,
            }

        pos_payload = {
            "threshold": position_data.get("threshold", 0.70),
            "breve_threshold": position_data.get("breve_threshold", 0.50),
            "flagged_measure_count": sum(1 for m in pos_measures.values() if m.get("flagged")),
            "measures": pos_measures,
            "rulers_by_system": pos_rulers_by_sys,
        }

    has_position_data = bool(pos_measures or pos_rulers_by_sys)
    has_position_flags = bool(pos_payload.get("flagged_measure_count"))
    has_staff_rulers = bool(pos_rulers_by_sys)
    default_ruler_state = "on" if has_staff_rulers else "off"
    default_sort_state = "flagged" if has_position_flags else "score"
    if calibration_mode:
        has_position_data = False
        has_position_flags = False
        has_staff_rulers = False
        default_ruler_state = "off"
        default_sort_state = "score"
        pos_payload = {}
        pos_measures = {}
        pos_rulers_by_sys = {}

    review_targets: dict[str, Any] = {}
    mei_sha256 = ""
    music_sha256 = ""
    measure_target_hashes: dict[str, str] = {}
    system_target_hashes: dict[str, str] = {}
    if edited_mei_path is not None and Path(edited_mei_path).is_file():
        try:
            from edition_pipeline.review_status import compute_mei_review_targets

            review_targets = compute_mei_review_targets(edited_mei_path)
            mei_sha256 = str(review_targets.get("mei_sha256") or "")
            music_sha256 = str(review_targets.get("music_sha256") or "")
            pages = review_targets.get("pages") or []
            page = None
            if surface_index and 1 <= int(surface_index) <= len(pages):
                page = pages[int(surface_index) - 1]
            elif pages:
                page = pages[0]
            if page:
                measure_target_hashes = dict(page.get("measure_target_hashes") or {})
                system_target_hashes = dict(page.get("system_target_hashes") or {})
            else:
                measure_target_hashes = dict(review_targets.get("measure_target_hashes") or {})
        except Exception:
            review_targets = {}

    review_meta = {
        "workbench_version": 3,
        "review_id": out_html.stem,
        "edited_mei_rel": repo_rel(edited_mei_path),
        "out_html_rel": repo_rel(out_html),
        "stage0_dir_rel": repo_rel(stage0_dir),
        "render_mode": render_mode or ("work" if surface_index is not None else "page"),
        **({"facs_image_rel": repo_rel(facs_image_path)} if facs_image_path else {}),
        "bsb_stem": bsb_stem,
        "physical_bsb_stem": resolved_physical_stem,
        "unit_id": unit_id or "",
        "printed_page": printed_page,
        "surface_id": facsimile_data.get("surface_id", ""),
        "surface_index": surface_index,
        "total_systems": len(bundles),
        "total_bars": total_bars,
        "total_zones": len(facsimile_data.get("zones", [])),
        "has_interactive_svg": bool(system_svgs),
        "has_audio": has_audio,
        "has_position_data": has_position_data,
        "position_flagged_count": 0 if calibration_mode else int(pos_payload.get("flagged_measure_count") or 0),
        "calibration_mode": bool(calibration_mode),
        "storage_prefix": storage_prefix,
        "api_path": api_path,
        "mei_sha256": mei_sha256,
        "music_sha256": music_sha256,
        "measure_target_hashes": measure_target_hashes,
        "system_target_hashes": system_target_hashes,
        "gate_passed": True if calibration_mode else gate_report.get("passed", False),
        "gate_blocking_errors": 0 if calibration_mode else gate_report.get("blocking_error_count", 0),
        "gate_warnings": 0 if calibration_mode else gate_report.get("warning_count", 0),
        "defaults": {
            "layout": default_layout,
            "scope": default_scope,
            "raw": default_raw,
            "code": default_code,
            "zoom": default_zoom,
            "zones": default_zones,
        },
    }

    original_mei_payload: dict[str, dict[str, str]] = {"systems": {}, "measures": {}}
    sections_html: list[str] = []
    measure_crops_map = facsimile_data.get("measure_crops") or {}

    for sys_orig_idx, bundle in enumerate(bundles):
        sys_no = int(bundle["system"])
        sys_key = f"sys-{sys_no}"
        facs_sys_src = _rel_src(bundle["crops"].get("facs_system_png"), out_html)
        raw_sys_src = _rel_src(raw_sys_map.get(sys_no, {}).get("png"), out_html)
        ed_sys_src = _rel_src(ed_sys_map.get(sys_no, {}).get("png"), out_html)

        m_nums = [str(m["measure_n"]) for m in bundle["measures"] if m.get("measure_n")]
        bar_range_str = (
            f"mm. {m_nums[0]}–{m_nums[-1]}"
            if len(m_nums) > 1
            else (f"m. {m_nums[0]}" if m_nums else f"{bundle['measure_count']} bars")
        )

        kb_html = ""
        if bundle.get("kritische_bemerkungen"):
            kb_items = "".join(
                f"<li><strong>{html.escape(k['id'])} ({html.escape(k['key'])}):</strong> {html.escape(k['text'])}</li>"
                for k in bundle["kritische_bemerkungen"]
            )
            kb_html = f'<div class="kb-box"><strong>Seiffert Kritische Bemerkungen:</strong><ul>{kb_items}</ul></div>'

        inc = bundle["incoming_state"]
        meter = inc["meter"]
        meter_str = f"{meter.get('count', '?')}/{meter.get('unit', '?')}" + (
            f" ({meter['sym']})" if meter.get("sym") else ""
        )
        clefs_str = ", ".join(f"St.{k}:{v}" for k, v in sorted(inc["clefs"].items()))

        sys_dsl_lines: list[str] = []
        for m in bundle["measures"]:
            mn = m["measure_n"]
            ed_dsl = m.get("dsl", {})
            st_parts = [f"St.{st}: " + " // ".join(lys) for st, lys in sorted(ed_dsl.items())]
            sys_dsl_lines.append(f"m.{mn} | " + "  |  ".join(st_parts))
        sys_dsl_txt = "\n".join(sys_dsl_lines)
        sys_mei_txt = edited_mei_by_system.get(sys_no, edited_mei_by_system.get(str(sys_no), ""))  # type: ignore[arg-type]
        original_mei_payload["systems"][str(sys_no)] = sys_mei_txt
        sys_mei_lines = sys_mei_txt.count("\n") + 1 if sys_mei_txt else 0
        sys_events = events_by_system.get(sys_no, events_by_system.get(str(sys_no), []))  # type: ignore[arg-type]
        sys_events_html = _render_event_chips_html(sys_events, show_measure_prefix=True)
        sys_has_events = "1" if sys_events else "0"
        sys_has_kb = "1" if bundle.get("kritische_bemerkungen") else "0"
        sys_has_findings = "0" if calibration_mode else ("1" if bundle.get("findings_count") else "0")

        bars_html: list[str] = []
        sys_pos_flagged_count = 0
        sys_pos_min_score = 1.0
        for bar_orig_idx, m in enumerate(bundle["measures"]):
            mid = m["measure_id"]
            mn = m["measure_n"]
            s_idx = m["system_measure_index"]
            bar_id = mid or f"unmapped-s{sys_no}-b{s_idx}"
            raw_mid = m.get("raw_measure_id", mid)
            facs_m_src = _rel_src(m["crops"].get("facs_measure_png"), out_html)
            raw_m_src = _rel_src(raw_meas_map.get(raw_mid), out_html)
            ed_m_src = _rel_src(ed_meas_map.get(mid), out_html)

            findings = [] if calibration_mode else m.get("findings", [])
            has_findings = "1" if findings else "0"
            has_kb = "1" if m.get("kritische_bemerkungen") else "0"
            m_events = events_by_measure.get(mid, [])
            has_events = "1" if m_events else "0"
            m_events_html = _render_event_chips_html(m_events, show_measure_prefix=False)

            pos_m = pos_measures.get(mid) or {}
            pos_flagged = "1" if pos_m.get("flagged") else "0"
            pos_min_sc = float(pos_m.get("min_score", 1.0)) if pos_m else 1.0
            if pos_flagged == "1":
                sys_pos_flagged_count += 1
                sys_pos_min_score = min(sys_pos_min_score, pos_min_sc)

            pos_items_html = ""
            if pos_flagged == "1":
                pos_lis = []
                for fn in (pos_m.get("flagged_notes") or [])[:8]:
                    best_hint = f" → print near {fn['best_pitch_label']}" if fn.get("best_pitch_label") else ""
                    pos_lis.append(
                        f'<li class="sev-error"><code>pitch_position</code>: '
                        f'st.{html.escape(str(fn.get("staff_n", "?")))} '
                        f'{html.escape(str(fn.get("pitch", "?")))} ({html.escape(str(fn.get("clef", "")))}, '
                        f'dur={html.escape(str(fn.get("dur", "")))}) score={float(fn.get("score", 0.0)):.2f}'
                        f'{html.escape(best_hint)}</li>'
                    )
                pos_items_html = "".join(pos_lis)

            if findings or pos_items_html:
                items = "".join(
                    f'<li class="sev-{html.escape(f.get("severity", "warning"), quote=True)}">'
                    f'<code>{html.escape(f.get("check", ""))}</code>: {html.escape(f.get("message", ""))}</li>'
                    for f in findings[:12]
                ) + pos_items_html
                findings_badges = f'<ul class="findings-list">{items}</ul>'
            elif calibration_mode:
                findings_badges = ""
            else:
                findings_badges = '<div class="clean-badge">Gate clean</div>'

            pos_badge_html = (
                f'<span class="sys-badge badge-pos-flag" title="CV notehead-position check flagged '
                f'{int(pos_m.get("flagged_note_count", 0))} note(s) (min score {pos_min_sc:.2f})">'
                f'⚠ Pitch {pos_min_sc:.2f}</span>'
                if pos_flagged == "1"
                else ""
            )

            m_crop_box = measure_crops_map.get(mid)
            if facs_m_src and m_crop_box and len(m_crop_box) == 4 and has_staff_rulers:
                mx1, my1, mx2, my2 = m_crop_box
                facs_m_content = (
                    f'<div class="facs-stage" data-facs-scope="measure" data-system="{sys_no}" '
                    f'data-measure-id="{html.escape(mid, quote=True)}" data-crop-box="{mx1},{my1},{mx2},{my2}">'
                    f'<img loading="lazy" src="{html.escape(facs_m_src, quote=True)}" '
                    f'alt="Facsimile m.{html.escape(str(mn), quote=True)}" draggable="false">'
                    f'<svg class="facs-ruler-svg" data-facs-scope="measure" data-system="{sys_no}" '
                    f'data-measure-id="{html.escape(mid, quote=True)}" '
                    f'viewBox="{mx1} {my1} {max(1, mx2 - mx1)} {max(1, my2 - my1)}" '
                    f'preserveAspectRatio="none" aria-label="Staff ruler overlay for m.{html.escape(str(mn), quote=True)}"></svg>'
                    f'</div>'
                )
            elif facs_m_src:
                facs_m_content = f'<img loading="lazy" src="{html.escape(facs_m_src, quote=True)}" alt="Facsimile m.{html.escape(str(mn), quote=True)}">'
            else:
                facs_m_content = '<div class="missing">No crop</div>'

            alignment_badges = "".join(
                f'<span class="sys-badge badge-warn">{label}</span>'
                for field, label in (
                    ("is_placeholder", "OMR placeholder"),
                    ("omr_dropped", "Dropped in OMR"),
                    ("omr_merged_source", "Merged source"),
                    ("omr_merged_continuation", "Merged continuation"),
                )
                if m.get(field)
            )
            raw_dsl = raw_dsl_by_measure.get(raw_mid, {})
            ed_dsl = m.get("dsl", {})
            raw_dsl_txt = "\n".join(
                f"St.{st}: " + " // ".join(lys) for st, lys in sorted(raw_dsl.items())
            ) or "No raw OMR transcription"
            ed_dsl_txt = "\n".join(
                f"St.{st}: " + " // ".join(lys) for st, lys in sorted(ed_dsl.items())
            )
            m_mei_txt = edited_mei_by_measure.get(mid, "")
            original_mei_payload["measures"][bar_id] = m_mei_txt
            m_mei_lines = m_mei_txt.count("\n") + 1 if m_mei_txt else 0

            fills_txt = " · ".join(
                f"{k}: {v['actual_quarters']}/{v['expected_quarters']}" + (" ✓" if v["complete"] else " ✗")
                for k, v in sorted(m.get("layer_fills", {}).items())
            )

            bar_kb_html = ""
            if m.get("kritische_bemerkungen"):
                bar_kb_html = '<div class="kb-inline">' + " | ".join(
                    html.escape(k["text"]) for k in m["kritische_bemerkungen"]
                ) + "</div>"

            ed_m_fallback = (
                '<img loading="lazy" src="' + html.escape(ed_m_src, quote=True)
                + '" alt="Edited MEI m.' + html.escape(str(mn), quote=True) + '">'
                if ed_m_src else '<div class="missing">No crop</div>'
            )
            m_vb = measure_viewboxes.get(mid)
            if m_vb and sys_no in system_svgs:
                vb_str = f"{m_vb[0]:g} {m_vb[1]:g} {m_vb[2]:g} {m_vb[3]:g}"
                ed_m_content = (
                    f'<div class="vrv-wrap vrv-measure-host" data-vrv-measure-id="{html.escape(mid, quote=True)}" '
                    f'data-system="{sys_no}" data-viewbox="{vb_str}">{ed_m_fallback}</div>'
                )
            else:
                ed_m_content = ed_m_fallback

            bar_has_audio = has_audio and (mid in audio_measure_windows)
            # Pane order: 1. Facsimile, 2. AI-Edited MEI, 3. Raw OMR (hidden by default)
            bars_html.append(f"""
            <article class="bar-card" data-bar-id="{html.escape(bar_id, quote=True)}" data-measure-n="{html.escape(str(mn), quote=True)}" data-system="{sys_no}" data-orig-index="{bar_orig_idx}" data-flagged="{has_findings}" data-pos-flagged="{pos_flagged}" data-pos-score="{pos_min_sc:.4f}" data-kb="{has_kb}" data-events="{has_events}">
              <header class="bar-head">
                <div class="bar-title">
                  <strong>{html.escape(f"m. {mn}" if mn else f"Zone {s_idx}")}</strong>
                  {pos_badge_html}
                  {alignment_badges}
                  <span class="edited-pill is-hidden" data-edited-badge>MEI edited</span>
                  <span class="stale-target-badge is-hidden" data-stale-target-badge>Changed since review</span>
                  <span class="muted">Sys {sys_no}, T.{s_idx} · <code>{html.escape(mid)}</code> · {html.escape(fills_txt)}</span>
                </div>
                <div class="bar-controls">
                  <button type="button" class="mini-btn play-btn" data-action="play-measure" data-measure-id="{html.escape(bar_id, quote=True)}" aria-pressed="false" title="Play m. {html.escape(str(mn), quote=True)} audio with per-note highlighting (Space)"{' disabled' if not bar_has_audio else ''}>▶</button>
                  <div class="grade-buttons" role="group" aria-label="Grade measure {html.escape(str(mn), quote=True)}">
                    <button type="button" class="grade-btn" data-grade="pass">Pass</button>
                    <button type="button" class="grade-btn" data-grade="minor">Minor</button>
                    <button type="button" class="grade-btn" data-grade="major">Major</button>
                    <button type="button" class="grade-btn clear-btn" data-grade="">Clear</button>
                  </div>
                </div>
              </header>
              {bar_kb_html}
              <div class="bar-panes">
                <figure class="pane pane-facs">
                  <figcaption><span class="pane-tag tag-facs">Facsimile</span> BSB 1892</figcaption>
                  <div class="img-wrap">{facs_m_content}</div>
                </figure>
                <figure class="pane pane-edited">
                  <figcaption><span class="pane-tag tag-edited">AI-Edited MEI</span> Verovio 6.4.1{' (Interactive SVG)' if (m_vb and sys_no in system_svgs) else ''} <span class="stale-svg-badge is-hidden" data-stale-svg-badge>XML edited — re-render via CLI to update SVG</span></figcaption>
                  <div class="img-wrap">{ed_m_content}</div>
                </figure>
                <figure class="pane pane-raw">
                  <figcaption><span class="pane-tag tag-raw">Raw OMR</span> Original</figcaption>
                  <div class="img-wrap">{'<img loading="lazy" src="' + html.escape(raw_m_src, quote=True) + '" alt="Raw OMR m.' + html.escape(str(mn), quote=True) + '">' if raw_m_src else '<div class="missing">No crop</div>'}</div>
                  <pre class="dsl-box raw-dsl">{html.escape(raw_dsl_txt)}</pre>
                </figure>
              </div>
              <div class="code-drawer" data-target-kind="measure" data-target-id="{html.escape(bar_id, quote=True)}">
                {m_events_html}
                <div class="dsl-block">
                  <div class="code-bar">
                    <span class="code-label">Compact DSL (m. {html.escape(str(mn))})</span>
                  </div>
                  <pre class="dsl-box">{html.escape(ed_dsl_txt)}</pre>
                </div>
                <div class="mei-block">
                  <div class="code-bar">
                    <span class="code-label">Full MEI XML (m. {html.escape(str(mn))} · {m_mei_lines} lines)</span>
                    <div class="code-actions">
                      <span class="xml-status" data-xml-status></span>
                      <button type="button" class="mini-btn" data-action="toggle-edit">Edit MEI</button>
                      <button type="button" class="mini-btn is-hidden" data-action="reset-mei">Reset</button>
                      <button type="button" class="mini-btn" data-action="expand-mei">Expand</button>
                      <button type="button" class="mini-btn" data-action="copy-mei">Copy XML</button>
                    </div>
                  </div>
                  <pre class="mei-view" data-mei-view></pre>
                  <textarea class="mei-editor is-hidden" data-mei-editor spellcheck="false" aria-label="Edit MEI XML for measure {html.escape(str(mn), quote=True)}"></textarea>
                </div>
              </div>
              <div class="bar-footer">
                <div class="bar-findings">{findings_badges}</div>
                <div class="note-col">
                  <textarea class="bar-note" rows="2" placeholder="Editorial / grading notes for m. {html.escape(str(mn), quote=True)}…"></textarea>
                  <label class="note-resolved is-hidden" data-note-resolved-wrap><input type="checkbox" data-note-resolved> Mark note resolved</label>
                </div>
              </div>
            </article>""")

        sys_crop_box = (facsimile_data.get("system_crops") or {}).get(str(sys_no))
        if facs_sys_src and sys_crop_box and len(sys_crop_box) == 4:
            cx1, cy1, cx2, cy2 = sys_crop_box
            sys_ruler_svg = (
                f'<svg class="facs-ruler-svg" data-facs-scope="system" data-system="{sys_no}" '
                f'viewBox="{cx1} {cy1} {max(1, cx2 - cx1)} {max(1, cy2 - cy1)}" '
                f'preserveAspectRatio="none" aria-label="Staff ruler overlay for System {sys_no}"></svg>'
                if has_staff_rulers
                else ""
            )
            facs_sys_content = (
                f'<div class="facs-stage" data-facs-scope="system" data-system="{sys_no}" '
                f'data-crop-box="{cx1},{cy1},{cx2},{cy2}">'
                f'<img src="{html.escape(facs_sys_src, quote=True)}" alt="Facsimile system {sys_no}" draggable="false">'
                f'{sys_ruler_svg}'
                f'<svg class="facs-zones-svg" data-facs-scope="system" data-system="{sys_no}" '
                f'viewBox="{cx1} {cy1} {max(1, cx2 - cx1)} {max(1, cy2 - cy1)}" '
                f'preserveAspectRatio="none" aria-label="Facsimile measure bounding boxes for System {sys_no}"></svg>'
                f'</div>'
            )
        elif facs_sys_src:
            facs_sys_content = f'<img src="{html.escape(facs_sys_src, quote=True)}" alt="Facsimile system {sys_no}">'
        else:
            facs_sys_content = '<div class="missing">No crop</div>'

        if sys_no in system_svgs:
            ed_sys_content = f'<div class="vrv-wrap" data-vrv-system="{sys_no}">{system_svgs[sys_no]}</div>'
            ed_sys_label = f"Verovio 6.4.1 · Interactive SVG (Sys {sys_no})"
        elif ed_sys_src:
            ed_sys_content = f'<img src="{html.escape(ed_sys_src, quote=True)}" alt="AI-Edited MEI system {sys_no}">'
            ed_sys_label = f"Verovio 6.4.1 (Sys {sys_no})"
        else:
            ed_sys_content = '<div class="missing">No crop</div>'
            ed_sys_label = f"Verovio 6.4.1 (Sys {sys_no})"

        sys_has_audio = has_audio and (str(sys_no) in audio_system_windows)
        sys_pos_flagged = "1" if sys_pos_flagged_count > 0 else "0"
        sys_pos_badge = (
            f'<span class="sys-badge badge-pos-flag">⚠ {sys_pos_flagged_count} pitch flag(s)</span>'
            if sys_pos_flagged_count > 0
            else ""
        )
        sections_html.append(f"""
        <section class="system-block" id="{sys_key}" data-system="{sys_no}" data-orig-index="{sys_orig_idx}" data-bar-range="{html.escape(bar_range_str, quote=True)}" data-flagged="{sys_has_findings}" data-pos-flagged="{sys_pos_flagged}" data-pos-score="{sys_pos_min_score:.4f}" data-kb="{sys_has_kb}" data-events="{sys_has_events}">
          <header class="sys-head">
            <div class="sys-title">
              <h2>System {sys_no} <span class="muted">({html.escape(bar_range_str)} · {bundle['measure_count']} bars · {html.escape(meter_str)} · {html.escape(clefs_str)} · key {html.escape(inc['key_sig'])})</span></h2>
              {'' if calibration_mode else f'<span class="sys-badge {"badge-warn" if bundle["findings_count"] else "badge-ok"}">{bundle["findings_count"]} finding(s)</span>'}
              <span class="stale-target-badge is-hidden" data-sys-stale-target-badge>Changed since review</span>
              {sys_pos_badge}
              <span class="edited-pill is-hidden" data-sys-edited-badge>Sys MEI edited</span>
              <span class="sys-badge badge-warn is-hidden" data-sys-conflict-badge>⚠ Sys Pass with Major bar</span>
            </div>
            <div class="sys-controls">
              <button type="button" class="mini-btn play-btn" data-action="play-system" data-system="{sys_no}" aria-pressed="false" title="Play System {sys_no} audio with per-note highlighting (Space)"{' disabled' if not sys_has_audio else ''}>▶ Play Sys</button>
              <div class="grade-buttons sys-grade-buttons" role="group" aria-label="Grade System {sys_no}">
                <button type="button" class="grade-btn" data-sys-grade="pass">Sys Pass</button>
                <button type="button" class="grade-btn" data-sys-grade="minor">Minor</button>
                <button type="button" class="grade-btn" data-sys-grade="major">Major</button>
                <button type="button" class="grade-btn clear-btn" data-sys-grade="">Clear</button>
              </div>
              <button type="button" class="mini-btn pass-all-btn" data-action="pass-all-bars" title="Grade visible ungraded bars Pass"{' disabled' if default_scope == 'system' or not bundle['measure_count'] else ''}>✓ {'0 ungraded' if default_scope == 'system' or not bundle['measure_count'] else f"Pass {bundle['measure_count']} ungraded"}</button>
              <button type="button" class="mini-btn bars-toggle-btn" data-action="toggle-sys-bars" aria-expanded="{'false' if default_scope == 'system' else 'true'}">Bars ({bundle['measure_count']})</button>
            </div>
          </header>
          {kb_html}
          <div class="system-workspace">
            <div class="system-panes">
              <figure class="pane pane-facs">
                <figcaption><span class="pane-tag tag-facs">Facsimile</span> BSB p. {printed_page}, Sys {sys_no}</figcaption>
                <div class="img-wrap">{facs_sys_content}</div>
              </figure>
              <figure class="pane pane-edited">
                <figcaption><span class="pane-tag tag-edited">AI-Edited MEI</span> {html.escape(ed_sys_label)} <span class="stale-svg-badge is-hidden" data-stale-svg-badge>XML edited — re-render via CLI to update SVG</span></figcaption>
                <div class="img-wrap">{ed_sys_content}</div>
              </figure>
              <figure class="pane pane-raw">
                <figcaption><span class="pane-tag tag-raw">Raw OMR</span> Aligned Strip (Sys {sys_no})</figcaption>
                <div class="img-wrap">{'<img src="' + html.escape(raw_sys_src, quote=True) + '" alt="Raw OMR system ' + str(sys_no) + '">' if raw_sys_src else '<div class="missing">No crop</div>'}</div>
              </figure>
            </div>
            <div class="sys-editorial-row">
              <textarea class="sys-note" rows="2" placeholder="System-wide editorial / correction notes for System {sys_no} ({html.escape(bar_range_str, quote=True)}) — ideal for sparse passages or cross-bar changes…"></textarea>
              <label class="note-resolved is-hidden" data-sys-note-resolved-wrap><input type="checkbox" data-sys-note-resolved> Mark note resolved</label>
            </div>
            <div class="code-drawer sys-code-drawer" data-target-kind="system" data-target-id="{sys_no}">
              {sys_events_html}
              <div class="dsl-block">
                <div class="code-bar">
                  <span class="code-label">System {sys_no} Compact DSL ({html.escape(bar_range_str)})</span>
                </div>
                <pre class="dsl-box">{html.escape(sys_dsl_txt)}</pre>
              </div>
              <div class="mei-block">
                <div class="code-bar">
                  <span class="code-label">System {sys_no} Full MEI XML ({html.escape(bar_range_str)} · {sys_mei_lines} lines)</span>
                  <div class="code-actions">
                    <span class="xml-status" data-xml-status></span>
                    <button type="button" class="mini-btn" data-action="toggle-edit">Edit System MEI</button>
                    <button type="button" class="mini-btn is-hidden" data-action="reset-mei">Reset</button>
                    <button type="button" class="mini-btn" data-action="expand-mei">Expand</button>
                    <button type="button" class="mini-btn" data-action="copy-mei">Copy XML</button>
                  </div>
                </div>
                <pre class="mei-view" data-mei-view></pre>
                <textarea class="mei-editor is-hidden" data-mei-editor spellcheck="false" aria-label="Edit System {sys_no} MEI XML"></textarea>
              </div>
            </div>
          </div>
          <div class="bar-grid">{''.join(bars_html)}</div>
        </section>""")

    full_facs_html = ""
    s_bounds = facsimile_data.get("surface_bounds") or {}
    f_ulx = int(s_bounds.get("ulx", 0))
    f_uly = int(s_bounds.get("uly", 0))
    f_lrx = int(s_bounds.get("lrx", facsimile_data.get("width", 0)))
    f_lry = int(s_bounds.get("lry", facsimile_data.get("height", 0)))
    fw = max(0, f_lrx - f_ulx)
    fh = max(0, f_lry - f_uly)
    if facsimile_data.get("page_image") and fw > 0 and fh > 0:
        fimg = html.escape(facsimile_data["page_image"], quote=True)
        z_count = len(facsimile_data.get("zones", []))
        full_facs_html = f"""
<details class="full-facs-panel" id="full-page-facs-panel">
  <summary>Full-Page Facsimile &amp; Bounding-Box Editor (BSB p. {printed_page} · {fw}×{fh} · {z_count} zone(s))</summary>
  <div class="full-facs-body">
    <div class="full-facs-bar">
      <button type="button" class="mini-btn" id="full-facs-edit-toggle" data-action="toggle-zone-edit">Enable Edit Boxes</button>
      <span class="muted">Click a box to select &amp; sync; enable Edit Boxes to drag, resize, draw, or relink zones (also active on system strips).</span>
    </div>
    <div class="facs-stage facs-stage-page" data-facs-scope="page" data-crop-box="{f_ulx},{f_uly},{f_lrx},{f_lry}">
      <img loading="lazy" src="{fimg}" alt="Full BSB facsimile page {printed_page}" draggable="false">
      <svg class="facs-zones-svg" data-facs-scope="page" viewBox="{f_ulx} {f_uly} {fw} {fh}" preserveAspectRatio="none" aria-label="Full-page facsimile bounding boxes"></svg>
    </div>
  </div>
</details>"""

    meta_json = _safe_script_json(review_meta)
    mei_json = _safe_script_json(original_mei_payload)
    facs_json = _safe_script_json(facsimile_data)
    audio_json = _safe_script_json(audio_data)
    position_json = _safe_script_json(pos_payload)
    workbench_js = _WORKBENCH_JS_PATH.read_text(encoding="utf-8")

    page_html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #f4f3ee;
    --surface: #ffffff;
    --surface-soft: #faf9f6;
    --text: #1b1c1f;
    --muted: #5b5e68;
    --line: #d6d3c7;
    --line-strong: #bdb9a8;
    --pass: #15803d; --pass-bg: #dcfce7;
    --minor: #b45309; --minor-bg: #fef3c7;
    --major: #b91c1c; --major-bg: #fee2e2;
    --accent: #1d4ed8; --accent-bg: #dbeafe;
    --edit: #7c3aed; --edit-bg: #ede9fe;
    --code-bg: #f7f8fb;
    --code-line: #e2e6ef;
    --mono: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font: 13.5px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
    background: var(--bg);
    color: var(--text);
  }}
  .is-hidden {{ display: none !important; }}

  /* Sticky Top Workbench Header */
  header.topbar {{
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(255, 255, 255, 0.97);
    backdrop-filter: blur(8px);
    border-bottom: 1px solid var(--line);
    box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
  }}
  .topbar-row {{
    max-width: 1920px;
    margin: 0 auto;
    padding: 8px 16px;
    display: flex;
    flex-wrap: wrap;
    gap: 8px 14px;
    align-items: center;
    justify-content: space-between;
  }}
  .settings-bar.is-pinned {{
    position: sticky; top: var(--topbar-height, 112px); z-index: 19;
    background: var(--surface-soft); border-bottom: 1px solid var(--line);
  }}
  .topbar-row.row-settings {{
    border-top: 1px solid #eceae2;
    background: var(--surface-soft);
    padding-block: 6px;
    justify-content: flex-start;
    gap: 8px 14px;
  }}
  .title-block h1 {{ font-size: 0.98rem; margin: 0; line-height: 1.25; }}
  .title-block .muted {{ font-size: 0.78rem; }}
  #filter-select {{ max-width: 175px; }}
  #filter-count {{ max-width: 130px; }}
  .topbar-row > .ctrl-group, .topbar-row .seg {{ max-width: 100%; flex-wrap: wrap; }}
  @media (min-width: 1100px) {{
    .topbar > .topbar-row:first-child {{ gap: 8px; padding-block: 6px; }}
    .topbar .title-block {{ flex: 1 1 160px; min-width: 115px; }}
    .title-block h1, .title-block .muted {{ overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }}
    .topbar .stats {{ flex: 1 1 240px; min-width: 0; gap: 3px; line-height: 1.25; }}
    .topbar .stats .pill {{ padding: 2px 6px; white-space: nowrap; }}
    .topbar .save-status {{ max-width: 145px; line-height: 1.25; }}
    .topbar .io-controls {{ white-space: nowrap; }}
  }}
  .stats {{
    display: flex; flex-wrap: wrap; gap: 6px;
    font-variant-numeric: tabular-nums; font-size: 0.8rem;
  }}
  .pill {{
    padding: 2px 8px; border-radius: 999px;
    border: 1px solid var(--line); background: var(--surface-soft); font-weight: 500;
  }}
  .pill.pass {{ background: var(--pass-bg); color: var(--pass); border-color: #86efac; }}
  .pill.minor {{ background: var(--minor-bg); color: var(--minor); border-color: #fcd34d; }}
  .pill.major {{ background: var(--major-bg); color: var(--major); border-color: #fca5a5; }}
  .pill.edit {{ background: var(--edit-bg); color: var(--edit); border-color: #c4b5fd; }}
  .pill.zone-edit {{ background: #e0f2fe; color: #0369a1; border-color: #7dd3fc; }}

  .save-status {{ font-size: 0.8rem; }}
  .save-status:empty {{ display: none; }}
  .save-status.major {{ font-weight: 700; }}
  .workbench-banner {{
    padding: 8px 12px; margin-bottom: 10px; border-radius: 5px;
    background: var(--minor-bg); color: var(--minor);
  }}
  .workbench-banner button {{ margin-left: 6px; }}
  .stale-svg-badge {{ color: var(--minor); background: var(--minor-bg); padding: 0 5px; border-radius: 4px; }}
  .pane-edited.is-stale {{ border-color: #fcd34d; }}
  .system-block, .bar-card {{ scroll-margin-top: calc(var(--topbar-height, 112px) + 12px); }}
  .is-kb-active {{ outline: 2px solid var(--accent); outline-offset: 2px; }}

  /* Sticky Inspector & Zone Editor Row */
  .topbar-row.row-inspector {{
    border-top: 1px solid #eceae2;
    background: #fcfcfa;
    padding-block: 5px;
    justify-content: space-between;
    gap: 6px 12px;
    font-size: 0.78rem;
  }}
  .inspector-status {{
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0;
  }}
  .inspector-badge {{
    font: 11.5px/1.3 var(--mono); padding: 2px 7px; border-radius: 4px;
    background: #eef2ff; color: #1e3a8a; border: 1px solid #bfdbfe;
  }}
  .zone-toolbar {{
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px; max-width: 100%;
  }}
  .zone-toolbar label {{
    display: inline-flex; align-items: center; gap: 3px; color: var(--muted); font-weight: 600; font-size: 0.74rem;
    max-width: 100%;
  }}
  #zone-measure-select {{ min-width: 0; }}
  .zone-num {{
    width: 62px; font: 11.5px/1.3 var(--mono); padding: 2px 4px;
    border: 1px solid var(--line-strong); border-radius: 4px; background: #fff; color: var(--text);
  }}
  .zone-toolbar .mini-btn.danger {{ color: var(--major); border-color: #fca5a5; background: #fff5f5; }}
  .zone-toolbar .mini-btn.danger:hover {{ background: #fee2e2; }}
  .zone-toolbar .mini-btn.draw-active {{ background: #0284c7; color: #fff; border-color: #0284c7; }}

  .io-controls {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
  .io-controls button, #toggle-settings-btn, #toggle-audio-btn {{
    font: inherit; font-size: 0.8rem; padding: 4px 9px; border-radius: 6px;
    border: 1px solid var(--line-strong); background: var(--surface); cursor: pointer;
    font-weight: 500; color: var(--text);
  }}
  .io-controls button:hover, #toggle-settings-btn:hover, #toggle-audio-btn:hover {{ background: #f1f0ea; }}
  #toggle-audio-btn {{ white-space: nowrap; font-variant-numeric: tabular-nums; }}
  .io-controls button.primary {{ background: var(--accent); border-color: var(--accent); color: #fff; }}
  .io-controls button.primary:hover {{ background: #1e40af; }}

  /* Segmented Control Groups in Settings Row */
  .ctrl-group {{
    display: inline-flex; align-items: center; gap: 6px; font-size: 0.8rem;
  }}
  .ctrl-label {{ color: var(--muted); font-weight: 600; font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.03em; }}
  .seg {{
    display: inline-flex; border: 1px solid var(--line-strong); border-radius: 6px;
    overflow: hidden; background: var(--surface);
  }}
  .seg button {{
    font: inherit; font-size: 0.78rem; padding: 3px 9px; border: 0;
    border-right: 1px solid var(--line); background: transparent;
    color: var(--text); cursor: pointer; font-weight: 500; white-space: nowrap;
  }}
  .seg button:last-child {{ border-right: 0; }}
  .seg button:hover {{ background: #f3f2ec; }}
  .seg button.active {{ background: var(--text); color: #fff; }}

  .toggle-pill {{
    font: inherit; font-size: 0.78rem; padding: 4px 10px; border-radius: 6px;
    border: 1px solid var(--line-strong); background: var(--surface);
    color: var(--muted); cursor: pointer; font-weight: 600;
  }}
  .toggle-pill.active {{
    background: #fef3c7; color: #92400e; border-color: #f59e0b;
  }}
  .ctrl-select {{
    font: inherit; font-size: 0.78rem; padding: 3px 8px; border-radius: 6px;
    border: 1px solid var(--line-strong); background: var(--surface); color: var(--text);
  }}
  .shortcut-hint {{
    margin-left: auto; color: var(--muted); font-size: 0.74rem;
  }}
  kbd {{
    display: inline-block; padding: 0 4px; border: 1px solid var(--line-strong);
    border-radius: 3px; background: var(--surface); font: 11px/1.4 var(--mono); color: var(--text);
  }}

  /* Main Container */
  main {{ max-width: 1920px; margin: 0 auto; padding: 12px 16px 48px; }}

  /* Export Panel */
  .export-panel {{
    background: var(--surface); border: 1px solid var(--line); border-radius: 8px;
    padding: 8px 12px; margin-bottom: 14px;
  }}
  .export-panel summary {{ cursor: pointer; font-weight: 600; font-size: 0.88rem; user-select: none; }}
  .export-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0 6px; }}
  .export-bar button, .export-bar select {{
    max-width: 100%;
    font: inherit; font-size: 0.8rem; padding: 3px 9px; border-radius: 5px;
    border: 1px solid var(--line-strong); background: var(--surface); cursor: pointer;
  }}
  .copy-status {{ font-size: 0.8rem; color: var(--pass); font-weight: 600; }}
  textarea.export-textarea {{
    width: 100%; font: 12px/1.4 var(--mono); padding: 8px;
    border: 1px solid var(--line); border-radius: 4px; background: var(--code-bg); resize: vertical;
  }}

  /* System Block */
  .system-block {{
    background: var(--surface); border: 1px solid var(--line); border-radius: 8px;
    padding: 12px; margin-bottom: 18px;
  }}
  .system-block[data-sys-grade="pass"] {{ border-left: 5px solid var(--pass); }}
  .system-block[data-sys-grade="minor"] {{ border-left: 5px solid var(--minor); }}
  .system-block[data-sys-grade="major"] {{ border-left: 5px solid var(--major); }}
  .sys-head {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 8px 12px; margin-bottom: 8px; padding-bottom: 8px; border-bottom: 1px solid #efede6;
  }}
  .sys-title {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }}
  .sys-head h2 {{ font-size: 0.96rem; margin: 0; }}
  .sys-controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }}
  .muted {{ color: var(--muted); font-weight: 400; font-size: 0.82rem; }}
  .sys-badge {{ font-size: 0.74rem; padding: 2px 7px; border-radius: 4px; font-weight: 600; }}
  .badge-ok {{ background: var(--pass-bg); color: var(--pass); }}
  .badge-warn {{ background: var(--minor-bg); color: var(--minor); }}
  .edited-pill {{
    font-size: 0.72rem; padding: 2px 7px; border-radius: 999px;
    background: var(--edit-bg); color: var(--edit); font-weight: 700;
  }}
  .kb-box {{ background: #eef2ff; border-left: 4px solid var(--accent); padding: 7px 10px; margin-bottom: 8px; border-radius: 4px; font-size: 0.84rem; }}
  .kb-box ul {{ margin: 4px 0 0 18px; padding: 0; }}
  .kb-inline {{ background: #eef2ff; border-left: 3px solid var(--accent); padding: 4px 8px; margin-bottom: 6px; font-size: 0.82rem; }}

  /* Raw OMR Visibility Toggle */
  body[data-raw="hidden"] .pane-raw {{ display: none; }}

  /* Panes: Stacked (Top/Bottom) vs Side-by-Side */
  .pane {{
    margin: 0; border: 1px solid var(--line); border-radius: 5px;
    padding: 5px 6px 6px; background: #fff; min-width: 0;
  }}
  .pane figcaption {{
    font-size: 0.74rem; color: var(--muted); margin-bottom: 4px;
    display: flex; align-items: center; gap: 6px; font-weight: 500;
  }}
  .pane-tag {{
    display: inline-block; padding: 1px 6px; border-radius: 3px;
    font-weight: 700; font-size: 0.7rem; letter-spacing: 0.02em; text-transform: uppercase;
  }}
  .tag-facs {{ background: #f3e8d2; color: #7c4a03; }}
  .tag-edited {{ background: #dbeafe; color: #1e40af; }}
  .tag-raw {{ background: #eceef2; color: #4b5563; }}

  .img-wrap {{ display: flex; align-items: flex-start; justify-content: flex-start; overflow-x: auto; }}
  .system-panes .pane img {{ display: block; width: 100%; height: auto; }}

  /* Interactive Verovio SVG Styling */
  .vrv-wrap {{ width: 100%; line-height: 0; }}
  .bar-panes .vrv-wrap {{ width: auto; max-width: 100%; }}
  .verovio-svg {{
    display: block; width: 100%; height: auto; color: #111;
    font-family: Times, "Times New Roman", serif; overflow: visible;
  }}
  .bar-panes .pane-edited .verovio-svg {{ width: auto; max-width: 100%; height: auto; overflow: hidden; }}
  body[data-layout="stacked"][data-zoom="s"] .bar-panes .pane-edited .verovio-svg {{ max-height: 210px; }}
  body[data-layout="stacked"][data-zoom="m"] .bar-panes .pane-edited .verovio-svg {{ max-height: 290px; }}
  body[data-layout="stacked"][data-zoom="l"] .bar-panes .pane-edited .verovio-svg {{ max-height: 420px; }}
  body[data-layout="side"][data-zoom="s"] .bar-panes .pane-edited .verovio-svg {{ max-height: 230px; }}
  body[data-layout="side"][data-zoom="m"] .bar-panes .pane-edited .verovio-svg {{ max-height: 340px; }}
  body[data-layout="side"][data-zoom="l"] .bar-panes .pane-edited .verovio-svg {{ max-height: 520px; }}
  .verovio-svg g.ending, .verovio-svg g.fing, .verovio-svg g.reh, .verovio-svg g.tempo {{ font-weight: bold; }}
  .verovio-svg g.dir, .verovio-svg g.dynam, .verovio-svg g.mNum {{ font-style: italic; }}
  .verovio-svg g.label {{ font-weight: normal; }}
  .verovio-svg ellipse, .verovio-svg path, .verovio-svg polygon, .verovio-svg polyline, .verovio-svg rect {{ stroke: currentColor; }}
  .verovio-svg g.placeholder {{ visibility: hidden; }}
  .verovio-svg [data-mei-id] {{ cursor: pointer; }}
  .verovio-svg g.note, .verovio-svg g.rest, .verovio-svg g.mRest, .verovio-svg g.accid,
  .verovio-svg g.clef, .verovio-svg g.tie, .verovio-svg g.slur, .verovio-svg g.syl,
  .verovio-svg g.dir, .verovio-svg g.fermata, .verovio-svg g.fing, .verovio-svg g.repeatMark,
  .verovio-svg g.dynam, .verovio-svg g.tempo, .verovio-svg g.keySig, .verovio-svg g.meterSig {{
    pointer-events: bounding-box;
  }}
  .verovio-svg rect.vrv-measure-box {{
    fill: transparent; stroke: none; pointer-events: all;
  }}
  .verovio-svg g.measure.vrv-measure-hover > rect.vrv-measure-box {{
    fill: rgba(37, 99, 235, 0.08); stroke: rgba(37, 99, 235, 0.45); stroke-width: 32;
  }}
  .verovio-svg g.measure.vrv-measure-selected > rect.vrv-measure-box {{
    fill: rgba(217, 119, 6, 0.11); stroke: rgba(217, 119, 6, 0.72); stroke-width: 42;
  }}
  .verovio-svg .vrv-hover {{ color: #2563eb; fill: #2563eb; }}
  .verovio-svg .vrv-selected {{ color: #dc2626; fill: #dc2626; }}
  .verovio-svg .vrv-playing {{ color: #059669; fill: #059669; }}
  .verovio-svg g.measure.vrv-measure-playing > rect.vrv-measure-box {{
    fill: rgba(5, 150, 105, 0.08); stroke: rgba(5, 150, 105, 0.55); stroke-width: 36;
  }}
  .facs-zone.zone-playing .facs-zone-rect {{
    fill: rgba(5, 150, 105, 0.14); stroke: #059669; stroke-width: 2.5;
  }}

  /* Offline Web Audio Playback Controls */
  .bar-controls {{
    display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
  }}
  .play-btn {{
    font-weight: 600; color: #047857; border-color: #a7f3d0; background: #ecfdf5;
    min-width: 28px;
  }}
  .play-btn:hover:not(:disabled) {{ background: #d1fae5; border-color: #34d399; }}
  .play-btn.is-playing {{
    background: #059669; color: #fff; border-color: #059669;
  }}
  .play-btn:disabled {{ opacity: 0.42; cursor: not-allowed; }}
  .bar-card.is-playing-card {{
    border-color: #059669; box-shadow: 0 0 0 2px rgba(5, 150, 105, 0.16);
  }}
  .row-audio {{
    border-top: 1px solid #e7e5dc;
    background: #f3faf7; padding-block: 5px;
    gap: 5px 12px; justify-content: flex-start;
  }}
  .audio-tempo-group {{
    gap: 4px 6px;
  }}
  .row-audio .seg button {{ padding-inline: 6px; }}
  .row-audio > .audio-transport {{ flex-wrap: nowrap; }}
  .audio-tempo-slider {{
    width: 112px; accent-color: #059669; cursor: pointer; margin: 0;
  }}
  .audio-num-wrap {{
    display: inline-flex; align-items: center; gap: 2px;
    font-size: 0.76rem; color: var(--muted); white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }}
  .audio-num {{
    width: 52px; font: 11.5px/1.3 var(--mono); padding: 2px 4px;
    border: 1px solid var(--line-strong); border-radius: 4px;
    background: #fff; color: var(--text); text-align: right;
  }}
  .audio-status {{
    font-size: 0.74rem; font-weight: 600; color: #065f46;
    background: #d1fae5; border: 1px solid #a7f3d0; border-radius: 999px;
    padding: 2px 7px; overflow-wrap: anywhere;
  }}
  .audio-staves {{
    display: inline-flex; flex-wrap: wrap; align-items: center; gap: 8px;
    font-size: 0.74rem; color: var(--text);
  }}
  .audio-staves label, .audio-loop-label {{
    display: inline-flex; align-items: center; gap: 4px; cursor: pointer;
    font-size: 0.74rem; user-select: none;
  }}
  .row-audio input[type="checkbox"] {{ margin: 0; }}
  #toggle-audio-btn.is-playing {{
    background: #059669; color: #fff; border-color: #059669;
  }}

  /* Facsimile Bounding-Box Overlay & Full-Page Editor */
  .full-facs-panel {{
    background: var(--surface); border: 1px solid var(--line); border-radius: 8px;
    padding: 8px 12px; margin-bottom: 14px;
  }}
  .full-facs-panel summary {{ cursor: pointer; font-weight: 600; font-size: 0.88rem; user-select: none; }}
  .full-facs-body {{ margin-top: 10px; max-width: 1120px; }}
  .full-facs-bar {{
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
    margin-bottom: 8px; font-size: 0.78rem;
  }}
  .full-facs-bar .mini-btn.active {{
    background: #0284c7; color: #fff; border-color: #0284c7;
  }}
  .facs-stage {{
    position: relative; display: block; width: 100%; line-height: 0;
  }}
  .facs-stage img {{
    display: block; width: 100%; height: auto; user-select: none; -webkit-user-drag: none;
  }}
  .facs-zones-svg {{
    position: absolute; inset: 0; width: 100%; height: 100%;
    overflow: visible;
  }}
  .facs-ruler-svg {{
    position: absolute; inset: 0; width: 100%; height: 100%;
    overflow: visible; pointer-events: none;
  }}
  body[data-ruler="off"] .facs-ruler-svg {{ display: none; }}
  .ruler-line {{
    fill: none; stroke: rgba(37, 99, 235, 0.58); stroke-width: 1.4; vector-effect: non-scaling-stroke;
  }}
  .ruler-ledger {{
    fill: none; stroke: rgba(37, 99, 235, 0.30); stroke-width: 1.1; stroke-dasharray: 5 4; vector-effect: non-scaling-stroke;
  }}
  .ruler-label {{
    font: 700 22px/1 var(--mono); fill: #1d4ed8;
    paint-order: stroke; stroke: rgba(255, 255, 255, 0.92); stroke-width: 5px;
    pointer-events: none; user-select: none;
  }}
  .ruler-mark-enc {{
    fill: rgba(220, 38, 38, 0.16); stroke: #dc2626; stroke-width: 2.2; vector-effect: non-scaling-stroke;
  }}
  .ruler-mark-best {{
    fill: rgba(22, 163, 74, 0.14); stroke: #16a34a; stroke-width: 2.0; stroke-dasharray: 4 2; vector-effect: non-scaling-stroke;
  }}
  .badge-pos-flag {{ background: var(--major-bg); color: var(--major); border-color: #fca5a5; }}
  .bar-card[data-pos-flagged="1"] {{ border-color: #f87171; box-shadow: 0 0 0 1px rgba(220, 38, 38, 0.18); }}
  body[data-zones="off"] .facs-zones-svg {{ display: none; }}
  .facs-zones-svg.draw-mode {{ cursor: crosshair; }}
  .facs-zone-rect {{
    fill: rgba(29, 78, 216, 0.03); stroke: rgba(29, 78, 216, 0.32);
    stroke-width: 4; vector-effect: non-scaling-stroke; cursor: pointer;
  }}
  body[data-zones="edit"] .facs-zone-rect {{
    fill: rgba(2, 132, 199, 0.08); stroke: rgba(2, 132, 199, 0.78);
    stroke-width: 2; cursor: move;
  }}
  .facs-zone.is-unlinked .facs-zone-rect {{
    stroke: rgba(180, 83, 9, 0.75); stroke-dasharray: 6 4;
  }}
  .facs-zone.is-edited .facs-zone-rect {{
    stroke: #7c3aed; fill: rgba(124, 58, 237, 0.10);
  }}
  .facs-zone.zone-hover .facs-zone-rect {{
    fill: rgba(37, 99, 235, 0.18); stroke: #2563eb; stroke-width: 2.5;
  }}
  .facs-zone.zone-selected .facs-zone-rect {{
    fill: rgba(217, 119, 6, 0.16); stroke: #dc2626; stroke-width: 2.5;
  }}
  .facs-zone-label {{
    font: 700 34px/1 system-ui, sans-serif; fill: #1e3a8a;
    paint-order: stroke; stroke: rgba(255, 255, 255, 0.92); stroke-width: 8px;
    pointer-events: none; user-select: none;
  }}
  body[data-zones="view"] .facs-zone:not(.zone-hover):not(.zone-selected) .facs-zone-label {{ opacity: 0.45; }}
  .facs-zone.zone-selected .facs-zone-label {{ fill: #b91c1c; }}
  body[data-zones="edit"] .facs-zones-svg {{ touch-action: none; }}
  .facs-handle {{
    fill: #fff; stroke: #dc2626; stroke-width: 2; vector-effect: non-scaling-stroke;
  }}
  .facs-handle.facs-handle-hit {{ fill: transparent; stroke: none; pointer-events: all; }}
  body:not([data-zones="edit"]) .facs-handle {{ display: none; }}
  .facs-handle[data-handle="nw"], .facs-handle[data-handle="se"] {{ cursor: nwse-resize; }}
  .facs-handle[data-handle="ne"], .facs-handle[data-handle="sw"] {{ cursor: nesw-resize; }}
  .facs-handle[data-handle="n"], .facs-handle[data-handle="s"] {{ cursor: ns-resize; }}
  .facs-handle[data-handle="e"], .facs-handle[data-handle="w"] {{ cursor: ew-resize; }}
  .facs-draw-preview {{
    fill: rgba(2, 132, 199, 0.18); stroke: #0284c7; stroke-width: 2;
    stroke-dasharray: 5 3; vector-effect: non-scaling-stroke; pointer-events: none;
  }}

  /* Layout: STACKED (Facsimile TOP, AI-Edited MEI BOTTOM) */
  body[data-layout="stacked"] .system-panes {{
    display: grid;
    grid-template-columns: 1fr;
    gap: 5px;
  }}
  body[data-layout="stacked"] .system-panes .pane {{
    padding: 4px 6px;
  }}
  body[data-layout="stacked"][data-zoom="s"] .system-panes {{ max-width: min(72%, 1120px); }}
  body[data-layout="stacked"][data-zoom="m"] .system-panes {{ max-width: min(86%, 1480px); }}
  body[data-layout="stacked"][data-zoom="l"] .system-panes {{ max-width: 100%; }}

  body[data-layout="stacked"] .bar-grid {{
    display: grid;
    gap: 10px;
    margin-top: 12px;
  }}
  body[data-layout="stacked"][data-zoom="s"] .bar-grid {{ grid-template-columns: repeat(auto-fill, minmax(400px, 1fr)); }}
  body[data-layout="stacked"][data-zoom="m"] .bar-grid {{ grid-template-columns: repeat(auto-fill, minmax(560px, 1fr)); }}
  body[data-layout="stacked"][data-zoom="l"] .bar-grid {{ grid-template-columns: 1fr; }}

  body[data-layout="stacked"] .bar-panes {{
    display: grid;
    grid-template-columns: 1fr;
    gap: 4px;
  }}
  body[data-layout="stacked"] .bar-panes .pane img {{
    display: block; width: auto; max-width: 100%; height: auto;
  }}
  body[data-layout="stacked"][data-zoom="s"] .bar-panes .pane img {{ max-height: 210px; }}
  body[data-layout="stacked"][data-zoom="m"] .bar-panes .pane img {{ max-height: 290px; }}
  body[data-layout="stacked"][data-zoom="l"] .bar-panes .pane img {{ max-height: 420px; }}

  /* Layout: SIDE-BY-SIDE (Facsimile LEFT, AI-Edited MEI RIGHT [, Raw OMR far-right]) */
  body[data-layout="side"][data-raw="hidden"] .system-panes,
  body[data-layout="side"][data-raw="hidden"] .bar-panes {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 8px;
  }}
  body[data-layout="side"][data-raw="shown"] .system-panes,
  body[data-layout="side"][data-raw="shown"] .bar-panes {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 8px;
  }}
  body[data-layout="side"] .bar-grid {{
    display: grid;
    grid-template-columns: 1fr;
    gap: 10px;
    margin-top: 12px;
  }}
  body[data-layout="side"] .bar-panes .pane img {{
    display: block; width: auto; max-width: 100%; height: auto;
  }}
  body[data-layout="side"][data-zoom="s"] .system-panes {{ max-width: 74%; }}
  body[data-layout="side"][data-zoom="m"] .system-panes {{ max-width: 88%; }}
  body[data-layout="side"][data-zoom="l"] .system-panes {{ max-width: 100%; }}
  body[data-layout="side"][data-zoom="s"] .bar-panes .pane img {{ max-height: 230px; }}
  body[data-layout="side"][data-zoom="m"] .bar-panes .pane img {{ max-height: 340px; }}
  body[data-layout="side"][data-zoom="l"] .bar-panes .pane img {{ max-height: 520px; }}

  @media (max-width: 980px) {{
    body[data-layout="side"] .system-panes,
    body[data-layout="side"] .bar-panes {{ grid-template-columns: 1fr !important; }}
    body[data-layout="stacked"] .bar-grid {{ grid-template-columns: 1fr !important; }}
  }}

  /* Review Scope Visibility (placed AFTER layout rules so display:none wins the cascade) */
  body[data-scope="system"] .bar-grid {{ display: none; }}
  body[data-scope="system"] .system-block.force-bars-open .bar-grid {{ display: grid; margin-top: 12px; }}
  body[data-scope="both"] .system-block.force-bars-closed .bar-grid,
  body[data-scope="measures"] .system-block.force-bars-closed .bar-grid {{ display: none; }}
  body[data-scope="measures"] .system-workspace {{ display: none; }}
  body[data-scope="measures"] .bar-grid {{ margin-top: 4px; }}

  /* System Editorial Row */
  .sys-editorial-row {{ margin-top: 8px; }}
  .stale-target-badge {{
    font-size: 0.72rem; font-weight: 700; color: #9a3412; background: #ffedd5;
    border: 1px solid #fdba74; border-radius: 999px; padding: 0 6px;
  }}
  .note-resolved {{ display: inline-flex; align-items: center; gap: 6px; font-size: 0.75rem; color: var(--muted); margin-top: 4px; }}
  .reviewer-input {{
    min-width: 9rem; padding: 3px 8px; border: 1px solid var(--line-strong, #bdb9a8);
    border-radius: 6px; font: inherit; font-size: 12px;
  }}
  textarea.sys-note, textarea.bar-note {{
    width: 100%; font: inherit; font-size: 0.82rem; padding: 6px 8px;
    border: 1px solid var(--line); border-radius: 5px; resize: vertical; background: #fff;
  }}
  textarea.sys-note:focus, textarea.bar-note:focus {{ outline: 2px solid #93c5fd; border-color: var(--accent); }}

  /* Measure Card */
  .bar-card {{
    min-width: 0;
    border: 1px solid var(--line); border-radius: 7px; padding: 9px 10px;
    background: var(--surface-soft); display: flex; flex-direction: column; gap: 6px;
  }}
  .bar-card[data-grade="pass"] {{ border-left: 5px solid var(--pass); background: #f4fbf6; }}
  .bar-card[data-grade="minor"] {{ border-left: 5px solid var(--minor); background: #fffdf4; }}
  .bar-card[data-grade="major"] {{ border-left: 5px solid var(--major); background: #fff6f6; }}
  .bar-head {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px;
  }}
  .bar-title {{ display: flex; flex-wrap: wrap; align-items: center; gap: 5px; font-size: 0.85rem; }}

  .grade-buttons {{ display: inline-flex; flex-wrap: wrap; gap: 3px; }}
  .grade-btn {{
    padding: 2px 8px; border-radius: 5px; border: 1px solid var(--line-strong);
    background: #fff; cursor: pointer; font-weight: 600; font-size: 0.76rem; color: var(--text);
  }}
  .grade-btn:hover {{ background: #f3f2ec; }}
  .grade-btn[data-grade="pass"].active,
  .grade-btn[data-sys-grade="pass"].active {{ background: var(--pass); color: #fff; border-color: var(--pass); }}
  .grade-btn[data-grade="minor"].active,
  .grade-btn[data-sys-grade="minor"].active {{ background: var(--minor); color: #fff; border-color: var(--minor); }}
  .grade-btn[data-grade="major"].active,
  .grade-btn[data-sys-grade="major"].active {{ background: var(--major); color: #fff; border-color: var(--major); }}

  .mini-btn {{
    font: inherit; font-size: 0.74rem; padding: 2px 8px; border-radius: 5px;
    border: 1px solid var(--line-strong); background: var(--surface); color: var(--text);
    cursor: pointer; font-weight: 500;
  }}
  .mini-btn:hover {{ background: #efeee8; }}
  .mini-btn.active {{ background: var(--edit); color: #fff; border-color: var(--edit); }}
  .pass-all-btn {{ color: var(--pass); border-color: #86efac; background: #f0fdf4; font-weight: 600; }}
  .pass-all-btn:hover {{ background: #dcfce7; }}

  /* Code Drawer Visibility by data-code */
  body[data-code="hidden"] .code-drawer {{ display: none; }}
  body[data-code="hidden"] .raw-dsl,
  body[data-code="mei"] .raw-dsl {{ display: none; }}
  body[data-code="dsl"] .mei-block {{ display: none; }}
  body[data-code="mei"] .dsl-block {{ display: none; }}
  .code-drawer {{
    margin-top: 6px; border: 1px solid var(--code-line); border-radius: 6px;
    background: var(--code-bg); padding: 6px 8px; display: flex; flex-direction: column; gap: 6px;
  }}
  .code-bar {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 6px; margin-bottom: 4px;
  }}
  .code-label {{ font-size: 0.74rem; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: 0.03em; }}
  .code-actions {{ display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }}
  .xml-status {{ font-size: 0.74rem; font-weight: 600; }}
  .xml-status.ok {{ color: var(--pass); }}
  .xml-status.err {{ color: var(--major); }}

  /* Event & Text Alignment Chips */
  .event-strip {{
    display: flex; flex-wrap: wrap; gap: 4px; align-items: center;
    padding-bottom: 5px; border-bottom: 1px dashed var(--code-line);
  }}
  .ev-chip {{
    font: 11px/1.3 var(--mono); padding: 2px 6px; border-radius: 4px;
    border: 1px solid transparent; cursor: pointer; display: inline-flex; gap: 4px; align-items: center;
  }}
  .ev-chip:hover {{ filter: brightness(0.95); }}
  .ev-syl {{ background: #fef3c7; border-color: #f59e0b; color: #92400e; }}
  .ev-dir {{ background: #dbeafe; border-color: #60a5fa; color: #1e3a8a; }}
  .ev-fing {{ background: #e0e7ff; border-color: #818cf8; color: #312e81; }}
  .ev-tie, .ev-slur {{ background: #dcfce7; border-color: #4ade80; color: #166534; }}
  .ev-fermata, .ev-repeat {{ background: #fce7f3; border-color: #f472b6; color: #831843; }}
  .ev-edit {{ background: #ede9fe; border-color: #a78bfa; color: #5b21b6; }}
  .ev-annot {{ background: #fee2e2; border-color: #f87171; color: #991b1b; }}
  .ev-lbl {{ font-weight: 700; }}
  .ev-det {{ opacity: 0.85; }}
  .ev-more {{ font-size: 0.72rem; color: var(--muted); padding: 0 4px; }}

  /* DSL & Full MEI Code Styling */
  .dsl-box {{
    margin: 0; padding: 6px 8px; background: #fff; border: 1px solid var(--code-line);
    border-radius: 4px; font: 11.5px/1.4 var(--mono); white-space: pre-wrap; word-break: break-word;
    max-height: 10em; overflow: auto;
  }}
  .raw-dsl {{ margin-top: 5px; background: #f8f9fb; }}

  .mei-view {{
    margin: 0; padding: 7px 9px; background: #fff; border: 1px solid var(--code-line);
    border-radius: 4px; font: 11.5px/1.42 var(--mono); white-space: pre;
    overflow: auto; max-height: 220px; tab-size: 2; color: #1f2937;
  }}
  .sys-code-drawer .mei-view {{ max-height: 280px; }}
  .mei-view.expanded {{ max-height: none; overflow-y: visible; }}

  textarea.mei-editor {{
    width: 100%; min-height: 220px; font: 11.5px/1.42 var(--mono); padding: 8px 9px;
    border: 2px solid var(--edit); border-radius: 4px; background: #fdfcff; color: #111827;
    resize: vertical; white-space: pre; overflow: auto; tab-size: 2;
  }}
  .sys-code-drawer textarea.mei-editor {{ min-height: 300px; }}
  textarea.mei-editor.expanded {{ min-height: 520px; height: 65vh; }}

  /* Syntax Highlight Tokens for MEI XML */
  .x-tag-ev {{ color: #b45309; background: #fef9c3; border-radius: 2px; padding: 0 2px; font-weight: 700; }}
  .x-attr-align {{ color: #0f766e; font-weight: 600; }}
  .x-txt {{ color: #9a3412; background: #ffedd5; font-weight: 700; border-radius: 2px; padding: 0 2px; }}
  .x-cmt {{ color: #6b7280; font-style: italic; }}
  .mei-id-ref {{
    cursor: pointer; border-radius: 2px; padding: 0 1px;
    border-bottom: 1px dotted #94a3b8;
  }}
  .mei-id-ref:hover {{ background: #fde68a; }}
  .mei-id-ref.id-hl {{ background: #facc15; color: #111; font-weight: 700; outline: 1px solid #ca8a04; }}
  .x-el {{ border-radius: 2px; transition: background-color 80ms ease; }}
  .x-el.xml-el-hover {{ background: #dbeafe; outline: 1px solid #60a5fa; }}
  .x-el.xml-el-selected {{ background: #fef08a; outline: 1.5px solid #d97706; }}

  .bar-footer {{
    display: grid; grid-template-columns: 1fr 1.25fr; gap: 8px; align-items: start;
  }}
  @media (max-width: 780px) {{ .bar-footer {{ grid-template-columns: 1fr; }} }}
  .findings-list {{ margin: 0; padding-left: 16px; font-size: 0.78rem; }}
  .sev-error {{ color: var(--major); }}
  .sev-warning {{ color: var(--minor); }}
  .clean-badge {{ font-size: 0.78rem; color: var(--pass); font-weight: 600; padding-top: 3px; }}
  .missing {{ padding: 14px; text-align: center; color: var(--muted); font-size: 0.8rem; width: 100%; }}
</style>
</head>
<body data-layout="{html.escape(default_layout, quote=True)}" data-scope="{html.escape(default_scope, quote=True)}" data-raw="{html.escape(default_raw, quote=True)}" data-code="{html.escape(default_code, quote=True)}" data-zoom="{html.escape(default_zoom, quote=True)}" data-zones="{html.escape(default_zones, quote=True)}" data-ruler="{default_ruler_state}" data-sort="{default_sort_state}">
<header class="topbar">
  <div class="topbar-row">
    <div class="title-block">
      <h1 title="{html.escape(title, quote=True)}">{html.escape(title)}</h1>
      <div class="muted">{html.escape(bsb_stem)} · DdT p. {printed_page} · {'Review copy' if calibration_mode else ("Gate: " + ("PASSED" if review_meta['gate_passed'] else "BLOCKED") + f" ({review_meta['gate_blocking_errors']} err, {review_meta['gate_warnings']} warn)")}</div>
    </div>
    <div class="stats" id="stats-bar">
      <span class="pill" id="stat-sys" title="Graded systems and system issue counts">Sys: 0/{len(bundles)}</span>
      <span class="pill" id="stat-graded" title="Bars graded">Bars: 0/{total_bars}</span>
      <span class="pill pass" id="stat-pass" title="Bars passed">Pass: 0</span>
      <span class="pill minor" id="stat-minor" title="Bars with minor issues">Minor: 0</span>
      <span class="pill major" id="stat-major" title="Bars with major issues">Major: 0</span>
      <span class="pill edit is-hidden" id="stat-edits">MEI Edits: 0</span>
      <span class="pill zone-edit is-hidden" id="stat-zones">Zones: 0</span>
      <span class="pill" id="stat-acc" title="Bar grade accuracy">Exact: –</span>
    </div>
    <span class="pill save-status" id="save-status" aria-live="polite"></span>
    <div class="ctrl-group">
      <span class="ctrl-label">Filter</span>
      <select id="filter-select" class="ctrl-select" aria-label="Filter items">
        <option value="all">All</option>
        <option value="ungraded">Ungraded only</option>
        <option value="issues">Minor + Major</option>
        <option value="flagged">Gate-flagged</option>
        <option value="position">Position-flagged</option>
        <option value="kb">Kritische Bemerkungen</option>
        <option value="events">Has Text / Events</option>
        <option value="modified">Edited MEI / Zones / Notes</option>
      </select>
      <span class="muted" id="filter-count" aria-live="polite"></span>
      <button type="button" id="toggle-sort-btn" class="toggle-pill{' is-hidden' if not has_position_flags else ''}" aria-pressed="{'true' if default_sort_state == 'flagged' else 'false'}" title="Sort position-flagged systems and bars first (lowest optical score first)">{'Order: Flagged first' if default_sort_state == 'flagged' else 'Order: Score'}</button>
      <button type="button" id="toggle-ruler-btn" class="toggle-pill{' is-hidden' if not has_staff_rulers else ''}" aria-pressed="{'true' if default_ruler_state == 'on' else 'false'}" title="Toggle measured warped Staff Ruler overlay on facsimile panes (G)">{'Ruler: On' if default_ruler_state == 'on' else 'Ruler: Off'}</button>
      <button type="button" id="toggle-audio-btn" class="{'is-hidden' if not has_audio else ''}" aria-controls="audio-row" aria-expanded="{'true' if has_audio else 'false'}" title="Show or hide offline audio &amp; tempo controls (slider, %, BPM, sound, loop, staff mute)">♪ 100% · ♩{audio_bpm_val}</button>
      <button type="button" id="toggle-settings-btn" aria-controls="settings-bar" aria-expanded="false">View ▾</button>
    </div>
    <div class="io-controls">
      <label class="ctrl-label" for="reviewer-name">Reviewer</label>
      <input type="text" id="reviewer-name" class="reviewer-input" placeholder="optional name" autocomplete="name">
      <button type="button" class="primary" id="copy-text-btn">Copy to Chat</button>
      <button type="button" id="copy-json-btn">Copy JSON</button>
      <button type="button" id="export-btn">Export JSON</button>
      <button type="button" id="import-btn">Import JSON</button><input type="file" id="import-input" accept=".json" class="is-hidden">
    </div>
  </div>
  <div class="topbar-row row-inspector{' is-hidden' if default_zones != 'edit' else ''}" id="inspector-row">
    <div class="inspector-status">
      <span class="ctrl-label">Sync</span>
      <span class="inspector-badge" id="sync-status">Hover or click score / XML / zone to cross-highlight</span>
      <button type="button" class="mini-btn is-hidden" id="sync-clear-btn" title="Clear pinned selection (Esc)">Clear</button>
    </div>
    <div class="zone-toolbar is-hidden" id="zone-toolbar" aria-label="Facsimile bounding-box editor">
      <span class="sys-badge badge-warn is-hidden" id="zone-integrity-badge" aria-live="polite"></span>
      <span class="ctrl-label" id="zone-active-id">No zone selected</span>
      <label>Measure
        <select id="zone-measure-select" class="ctrl-select" aria-label="Linked measure for selected zone">
          <option value="">(unlinked)</option>
        </select>
      </label>
      <label>ulx <input type="number" id="zone-ulx" class="zone-num" step="1"></label>
      <label>uly <input type="number" id="zone-uly" class="zone-num" step="1"></label>
      <label>lrx <input type="number" id="zone-lrx" class="zone-num" step="1"></label>
      <label>lry <input type="number" id="zone-lry" class="zone-num" step="1"></label>
      <label title="Also adjust adjacent barline edge when dragging left/right edge (or hold Shift)">
        <input type="checkbox" id="zone-snap-toggle"> Move adjacent edge
      </label>
      <button type="button" class="mini-btn" id="zone-draw-btn" title="Drag on a facsimile pane to draw a new bounding box">+ Draw Zone</button>
      <button type="button" class="mini-btn" id="zone-undo-btn" title="Undo last bounding-box edit" disabled>Undo</button>
      <button type="button" class="mini-btn" id="zone-reset-btn" title="Reset selected zone to original coordinates">Reset</button>
      <button type="button" class="mini-btn danger" id="zone-delete-btn" title="Delete selected zone">Delete</button>
      <button type="button" class="mini-btn" id="zone-reset-all-btn" title="Reset all bounding-box edits">Reset All</button>
    </div>
  </div>
  <div class="topbar-row row-audio{' is-hidden' if not has_audio else ''}" id="audio-row" role="region" aria-label="Audio playback controls">
    <div class="ctrl-group audio-transport">
      <button type="button" class="mini-btn" id="audio-stop-btn" disabled title="Stop playback (Esc)">■ Stop</button>
      <span class="audio-status" id="audio-status" aria-live="polite">Audio ready</span>
      <span class="sys-badge badge-warn is-hidden" id="audio-stale-badge">Pre-edit audio</span>
    </div>
    <div class="ctrl-group audio-tempo-group">
      <span class="ctrl-label">Tempo</span>
      <input type="range" id="audio-tempo-slider" class="audio-tempo-slider" min="25" max="300" step="1" value="100" aria-label="Playback tempo percentage">
      <label class="audio-num-wrap" title="Playback tempo percentage (25–300%)">
        <input type="number" id="audio-tempo-pct" class="audio-num" min="25" max="300" step="1" value="100" aria-label="Tempo percent"> %
      </label>
      <label class="audio-num-wrap" title="{html.escape(audio_bpm_title, quote=True)}">
        ♩=<input type="number" id="audio-tempo-bpm" class="audio-num" min="{audio_bpm_min}" max="{audio_bpm_max}" step="1" value="{audio_bpm_val}" aria-label="Tempo BPM">
      </label>
      <div class="seg" id="audio-speed-seg" role="group" aria-label="Playback speed presets">
        <button type="button" data-audio-speed="0.5">0.5×</button>
        <button type="button" data-audio-speed="0.75">0.75×</button>
        <button type="button" data-audio-speed="1" class="active">1×</button>
        <button type="button" data-audio-speed="1.25">1.25×</button>
        <button type="button" data-audio-speed="1.5">1.5×</button>
        <button type="button" data-audio-speed="2">2×</button>
        <button type="button" data-audio-speed="3">3×</button>
      </div>
    </div>
    <div class="ctrl-group">
      <span class="ctrl-label">Sound</span>
      <div class="seg" id="audio-timbre-seg" role="group" aria-label="Playback instrument" title="{html.escape(audio_timbre_title, quote=True)}">
        <button type="button" data-audio-timbre="organ"{' class="active"' if audio_default_timbre == 'organ' else ''}>Organ</button>
        <button type="button" data-audio-timbre="harpsichord"{' class="active"' if audio_default_timbre == 'harpsichord' else ''}>Harpsichord</button>
        <button type="button" data-audio-timbre="piano"{' class="active"' if audio_default_timbre == 'piano' else ''}>Piano</button>
      </div>
    </div>
    <div class="ctrl-group">
      <label class="audio-loop-label" title="Loop the currently playing bar or system">
        <input type="checkbox" id="audio-loop-toggle"> Loop
      </label>
      <div class="audio-staves" id="audio-staves-wrap" aria-label="Mute or solo staves"></div>
    </div>
  </div>
</header>
<nav class="settings-bar" id="settings-bar" aria-label="View controls">
  <div class="topbar-row row-settings" role="toolbar" aria-label="View settings">
    <div class="ctrl-group">
      <span class="ctrl-label">Layout</span>
      <div class="seg" data-setting="layout">
        <button type="button" data-val="stacked" title="Facsimile on top, AI-Edited MEI directly below">Top / Bottom</button>
        <button type="button" data-val="side" title="Facsimile left, AI-Edited MEI right">Side-by-Side</button>
      </div>
    </div>
    <div class="ctrl-group">
      <span class="ctrl-label">Scope</span>
      <div class="seg" data-setting="scope">
        <button type="button" data-val="both" title="Show both system strips and individual measure cards">System + Bars</button>
        <button type="button" data-val="system" title="System-wide editing and grading only (ideal for sparse music)">System-Wide</button>
        <button type="button" data-val="measures" title="Individual zoomed measure cards only">Bars Only</button>
      </div>
    </div>
    <div class="ctrl-group">
      <span class="ctrl-label">Zones</span>
      <div class="seg" data-setting="zones">
        <button type="button" data-val="off" title="Hide facsimile bounding-box overlays">Off</button>
        <button type="button" data-val="view" title="Show synced facsimile measure outlines on hover and click">View</button>
        <button type="button" data-val="edit" title="Edit facsimile bounding boxes (drag, resize, draw, relink)">Edit Boxes</button>
      </div>
    </div>
    <div class="ctrl-group">
      <button type="button" id="toggle-raw-btn" class="toggle-pill" aria-pressed="false" title="Show or hide the Raw OMR pane">Raw OMR: Hidden</button>
    </div>
    <div class="ctrl-group">
      <span class="ctrl-label">Code</span>
      <div class="seg" data-setting="code">
        <button type="button" data-val="hidden" title="Hide code boxes (images only)">Hidden</button>
        <button type="button" data-val="dsl" title="Compact Voice DSL only">DSL</button>
        <button type="button" data-val="mei" title="Full MEI XML with syntax highlighting and live editor">Full MEI</button>
        <button type="button" data-val="both" title="Both Compact DSL and Full MEI XML">DSL + MEI</button>
      </div>
    </div>
    <div class="ctrl-group">
      <span class="ctrl-label">Zoom</span>
      <div class="seg" data-setting="zoom">
        <button type="button" data-val="s">S</button>
        <button type="button" data-val="m">M</button>
        <button type="button" data-val="l">L</button>
      </div>
    </div>
    <span class="shortcut-hint" title="Keyboard shortcuts (disabled while typing)">
      <kbd>J</kbd>/<kbd>K</kbd> Navigate · <kbd>U</kbd> Ungraded · <kbd>1</kbd>–<kbd>3</kbd>/<kbd>0</kbd> Grade/Clear · <kbd>Space</kbd> Play/Stop · <kbd>[</kbd>/<kbd>]</kbd>/<kbd>\\</kbd> Tempo · <kbd>N</kbd> Note · <kbd>Esc</kbd> Stop / Clear
      <span title="Edit Boxes: Ctrl+Z or Cmd+Z to undo, Delete to remove, arrows to nudge, Shift+arrows for 10 px">· Box keys</span>
      <span title="L Layout · S Scope · Z Zones · R Raw · C Code">· View keys</span>
    </span>
  </div>
</nav>

{svg_data['defs_html']}
<main>
<div class="workbench-banner is-hidden" id="stale-drafts-banner">
  <span data-stale-drafts-text role="status"></span>
  <button type="button" id="keep-stale-drafts-btn">Keep old drafts</button>
  <button type="button" id="discard-stale-drafts-btn">Discard stale drafts</button>
</div>
<div class="workbench-banner is-hidden" id="filter-empty-state">
  <span role="status">No items match this filter.</span>
  <button type="button" id="show-all-btn">Show All</button>
</div>
<details class="export-panel" id="export-panel">
  <summary>Review Output &amp; Proposed MEI / Zone Edits (Copy &amp; Paste to Chat)</summary>
  <div class="export-bar">
    <label for="copy-format" class="muted">Format:</label>
    <select id="copy-format" aria-label="Copy field format">
      <option value="text">Compact Text + Notes + MEI/Zone Diffs</option>
      <option value="json">Full JSON (with edited MEI &amp; zones)</option>
    </select>
    <button type="button" id="copy-box-btn">Copy</button>
    <button type="button" id="select-box-btn">Select All</button>
    <span class="copy-status" id="copy-status" aria-live="polite"></span>
  </div>
  <textarea id="export-text" class="export-textarea" rows="8" readonly aria-label="Copyable review output"></textarea>
  <div class="export-bar">
    <label for="cli-handoff-cmd">CLI handoff</label>
    <button type="button" id="copy-cli-btn">Copy commands</button>
  </div>
  <textarea id="cli-handoff-cmd" class="export-textarea" rows="3" readonly></textarea>
</details>
{full_facs_html}
{''.join(sections_html)}
</main>
<script type="application/json" id="review-orig-mei-data">{mei_json}</script>
<script type="application/json" id="review-facs-data">{facs_json}</script>
<script type="application/json" id="review-audio-data">{audio_json}</script>
<script type="application/json" id="review-position-data">{position_json}</script>
<script>
window.__REVIEW_META__ = {meta_json};
</script>
<script>
{workbench_js}
</script>
</body>
</html>
"""
    _atomic_write_text(out_html, page_html)
    write_review_meta_sidecar(out_html, review_meta)
    return out_html
