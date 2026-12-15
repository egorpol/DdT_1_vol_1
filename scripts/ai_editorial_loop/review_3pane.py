"""Interactive MEI Review Workbench (v2) HTML generator.

Builds an offline-ready HTML review dashboard (inline CSS/JS with relative local crop paths)
with live in-HTML toggles for:
  1. Show / Hide Raw OMR pane (default: Hidden; when shown, placed after AI-Edited MEI
     so Facsimile and AI-Edited MEI always remain immediate neighbors)
  2. Layout orientation: Stacked (Facsimile TOP / AI-Edited MEI BOTTOM) vs Side-by-Side
  3. Review Scope: System + Bars | System-Wide (ideal for sparse music) | Bars Only,
     plus per-system "Bars (N)" expand/collapse overrides
  4. Code view: Full MEI XML (pretty-printed, syntax-highlighted, interactive xml:id/#ref
     cross-highlighting, Events & Text alignment chips) | DSL | DSL + MEI | Hidden
  5. Live in-browser MEI XML editing (measure-by-measure AND system-wide) with instant
     DOMParser XML validation, Reset, Modified badges, and unified-diff export to Chat/JSON
  6. Zoom presets (S / M / L), system-wide & per-measure grading, "Pass all bars" shortcut,
     localStorage persistence of grades, edits, and view preferences.
"""
from __future__ import annotations

import copy
import html
import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .dsl import MEI, MEI_NS, XML_ID

ET.register_namespace("", MEI_NS)
_XMLNS_ATTR_RE = re.compile(r'\s+xmlns="http://www\.music-encoding\.org/ns/mei"')
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_WORKBENCH_JS_PATH = Path(__file__).with_name("review_workbench.js")

VALID_SCOPES = frozenset({"both", "system", "measures"})
VALID_LAYOUTS = frozenset({"stacked", "side"})
VALID_RAW_MODES = frozenset({"hidden", "shown"})
VALID_CODE_MODES = frozenset({"hidden", "dsl", "mei", "both"})
VALID_ZOOMS = frozenset({"s", "m", "l"})

_TEXT_BEARING_TAGS = frozenset({
    "dir", "annot", "syl", "verse", "fing", "dynam", "tempo",
    "rend", "p", "head", "label", "title", "harm", "lyric",
})
_MAX_EVENT_CHIPS = 24


def _rel_src(target: str | Path | None, html_out: Path) -> str:
    if not target:
        return ""
    try:
        return os.path.relpath(Path(target).resolve(), html_out.resolve().parent).replace(os.sep, "/")
    except ValueError:
        return str(target)


def _safe_script_json(payload: Any) -> str:
    """Serialize JSON safely for embedding inside an HTML <script> element."""
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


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


def extract_edited_mei_details(
    edited_mei: Path,
    bundles: list[dict[str, Any]],
) -> tuple[
    dict[str, str],
    dict[str, list[dict[str, str]]],
    dict[int, str],
    dict[int, list[dict[str, str]]],
]:
    """Extract per-measure and per-system pretty MEI XML and event summaries."""
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    root = ET.parse(edited_mei, parser=parser).getroot()
    sec = root.find(f".//{MEI}section")
    if sec is None:
        return {}, {}, {}, {}
    sec_preserve_space = _effective_ancestor_preserve_space(root, sec)

    # Walk section children and attach preceding scoreDef/sb/pb/comment nodes to the following measure.
    measure_xml: dict[str, str] = {}
    measure_events: dict[str, list[dict[str, str]]] = {}
    pending: list[ET.Element] = []

    for ch in sec:
        if not isinstance(ch.tag, str):
            if ch.tag is ET.Comment:
                pending.append(ch)
            continue
        tag = ch.tag.rsplit("}", 1)[-1]
        if tag == "measure":
            mid = ch.get(XML_ID, "")
            parts = [*pending, ch]
            pending = []
            if mid:
                measure_xml[mid] = "\n".join(
                    _pretty_mei_element(el, preserve_space=sec_preserve_space) for el in parts
                )
                measure_events[mid] = _extract_measure_events(ch)
        elif tag in ("scoreDef", "sb", "pb"):
            pending.append(ch)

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
    default_scope: str = "both",
    default_layout: str = "stacked",
    default_raw: str = "hidden",
    default_code: str = "mei",
    default_zoom: str = "m",
) -> Path:
    """Write the interactive Review Workbench (v2) HTML page and return its path."""
    _validate_choice("default_scope", default_scope, VALID_SCOPES)
    _validate_choice("default_layout", default_layout, VALID_LAYOUTS)
    _validate_choice("default_raw", default_raw, VALID_RAW_MODES)
    _validate_choice("default_code", default_code, VALID_CODE_MODES)
    _validate_choice("default_zoom", default_zoom, VALID_ZOOMS)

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

    raw_crops = raw_crops or {}
    edited_crops = edited_crops or {}
    raw_sys_map = {s["system"]: s for s in raw_crops.get("systems", [])}
    raw_meas_map = raw_crops.get("measure_pngs", {})
    ed_sys_map = {s["system"]: s for s in edited_crops.get("systems", [])}
    ed_meas_map = edited_crops.get("measure_pngs", {})

    total_bars = sum(len(b["measures"]) for b in bundles)
    review_meta = {
        "review_id": out_html.stem,
        "bsb_stem": bsb_stem,
        "printed_page": printed_page,
        "total_systems": len(bundles),
        "total_bars": total_bars,
        "gate_passed": gate_report.get("passed", False),
        "gate_blocking_errors": gate_report.get("blocking_error_count", 0),
        "gate_warnings": gate_report.get("warning_count", 0),
        "defaults": {
            "layout": default_layout,
            "scope": default_scope,
            "raw": default_raw,
            "code": default_code,
            "zoom": default_zoom,
        },
    }

    original_mei_payload: dict[str, dict[str, str]] = {"systems": {}, "measures": {}}
    sections_html: list[str] = []

    for bundle in bundles:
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
        sys_has_findings = "1" if bundle.get("findings_count") else "0"

        bars_html: list[str] = []
        for m in bundle["measures"]:
            mid = m["measure_id"]
            mn = m["measure_n"]
            s_idx = m["system_measure_index"]
            bar_id = mid or f"unmapped-s{sys_no}-b{s_idx}"
            raw_mid = m.get("raw_measure_id", mid)
            facs_m_src = _rel_src(m["crops"].get("facs_measure_png"), out_html)
            raw_m_src = _rel_src(raw_meas_map.get(raw_mid), out_html)
            ed_m_src = _rel_src(ed_meas_map.get(mid), out_html)

            findings = m.get("findings", [])
            has_findings = "1" if findings else "0"
            has_kb = "1" if m.get("kritische_bemerkungen") else "0"
            m_events = events_by_measure.get(mid, [])
            has_events = "1" if m_events else "0"
            m_events_html = _render_event_chips_html(m_events, show_measure_prefix=False)

            if findings:
                items = "".join(
                    f'<li class="sev-{html.escape(f.get("severity", "warning"), quote=True)}">'
                    f'<code>{html.escape(f.get("check", ""))}</code>: {html.escape(f.get("message", ""))}</li>'
                    for f in findings[:12]
                )
                findings_badges = f'<ul class="findings-list">{items}</ul>'
            else:
                findings_badges = '<div class="clean-badge">Gate clean</div>'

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

            # Pane order: 1. Facsimile, 2. AI-Edited MEI, 3. Raw OMR (hidden by default)
            bars_html.append(f"""
            <article class="bar-card" data-bar-id="{html.escape(bar_id, quote=True)}" data-measure-n="{html.escape(str(mn), quote=True)}" data-system="{sys_no}" data-flagged="{has_findings}" data-kb="{has_kb}" data-events="{has_events}">
              <header class="bar-head">
                <div class="bar-title">
                  <strong>{html.escape(f"m. {mn}" if mn else f"Zone {s_idx}")}</strong>
                  {alignment_badges}
                  <span class="edited-pill is-hidden" data-edited-badge>MEI edited</span>
                  <span class="muted">Sys {sys_no}, T.{s_idx} · <code>{html.escape(mid)}</code> · {html.escape(fills_txt)}</span>
                </div>
                <div class="grade-buttons" role="group" aria-label="Grade measure {html.escape(str(mn), quote=True)}">
                  <button type="button" class="grade-btn" data-grade="pass">Pass</button>
                  <button type="button" class="grade-btn" data-grade="minor">Minor</button>
                  <button type="button" class="grade-btn" data-grade="major">Major</button>
                  <button type="button" class="grade-btn clear-btn" data-grade="">Clear</button>
                </div>
              </header>
              {bar_kb_html}
              <div class="bar-panes">
                <figure class="pane pane-facs">
                  <figcaption><span class="pane-tag tag-facs">Facsimile</span> BSB 1892</figcaption>
                  <div class="img-wrap">{'<img loading="lazy" src="' + html.escape(facs_m_src, quote=True) + '" alt="Facsimile m.' + html.escape(str(mn), quote=True) + '">' if facs_m_src else '<div class="missing">No crop</div>'}</div>
                </figure>
                <figure class="pane pane-edited">
                  <figcaption><span class="pane-tag tag-edited">AI-Edited MEI</span> Verovio 6.4.1</figcaption>
                  <div class="img-wrap">{'<img loading="lazy" src="' + html.escape(ed_m_src, quote=True) + '" alt="Edited MEI m.' + html.escape(str(mn), quote=True) + '">' if ed_m_src else '<div class="missing">No crop</div>'}</div>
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
                <textarea class="bar-note" rows="2" placeholder="Editorial / grading notes for m. {html.escape(str(mn), quote=True)}…"></textarea>
              </div>
            </article>""")

        sections_html.append(f"""
        <section class="system-block" id="{sys_key}" data-system="{sys_no}" data-bar-range="{html.escape(bar_range_str, quote=True)}" data-flagged="{sys_has_findings}" data-kb="{sys_has_kb}" data-events="{sys_has_events}">
          <header class="sys-head">
            <div class="sys-title">
              <h2>System {sys_no} <span class="muted">({html.escape(bar_range_str)} · {bundle['measure_count']} bars · {html.escape(meter_str)} · {html.escape(clefs_str)} · key {html.escape(inc['key_sig'])})</span></h2>
              <span class="sys-badge {'badge-warn' if bundle['findings_count'] else 'badge-ok'}">{bundle['findings_count']} finding(s)</span>
              <span class="edited-pill is-hidden" data-sys-edited-badge>Sys MEI edited</span>
            </div>
            <div class="sys-controls">
              <div class="grade-buttons sys-grade-buttons" role="group" aria-label="Grade System {sys_no}">
                <button type="button" class="grade-btn" data-sys-grade="pass">Sys Pass</button>
                <button type="button" class="grade-btn" data-sys-grade="minor">Minor</button>
                <button type="button" class="grade-btn" data-sys-grade="major">Major</button>
                <button type="button" class="grade-btn clear-btn" data-sys-grade="">Clear</button>
              </div>
              <button type="button" class="mini-btn pass-all-btn" data-action="pass-all-bars" title="Mark all {bundle['measure_count']} bars in System {sys_no} as Pass">✓ Pass all {bundle['measure_count']} bars</button>
              <button type="button" class="mini-btn bars-toggle-btn" data-action="toggle-sys-bars" aria-expanded="{'false' if default_scope == 'system' else 'true'}">Bars ({bundle['measure_count']})</button>
            </div>
          </header>
          {kb_html}
          <div class="system-workspace">
            <div class="system-panes">
              <figure class="pane pane-facs">
                <figcaption><span class="pane-tag tag-facs">Facsimile</span> BSB p. {printed_page}, Sys {sys_no}</figcaption>
                <div class="img-wrap">{'<img src="' + html.escape(facs_sys_src, quote=True) + '" alt="Facsimile system ' + str(sys_no) + '">' if facs_sys_src else '<div class="missing">No crop</div>'}</div>
              </figure>
              <figure class="pane pane-edited">
                <figcaption><span class="pane-tag tag-edited">AI-Edited MEI</span> Verovio 6.4.1 (Sys {sys_no})</figcaption>
                <div class="img-wrap">{'<img src="' + html.escape(ed_sys_src, quote=True) + '" alt="AI-Edited MEI system ' + str(sys_no) + '">' if ed_sys_src else '<div class="missing">No crop</div>'}</div>
              </figure>
              <figure class="pane pane-raw">
                <figcaption><span class="pane-tag tag-raw">Raw OMR</span> Aligned Strip (Sys {sys_no})</figcaption>
                <div class="img-wrap">{'<img src="' + html.escape(raw_sys_src, quote=True) + '" alt="Raw OMR system ' + str(sys_no) + '">' if raw_sys_src else '<div class="missing">No crop</div>'}</div>
              </figure>
            </div>
            <div class="sys-editorial-row">
              <textarea class="sys-note" rows="2" placeholder="System-wide editorial / correction notes for System {sys_no} ({html.escape(bar_range_str, quote=True)}) — ideal for sparse passages or cross-bar changes…"></textarea>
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

    meta_json = _safe_script_json(review_meta)
    mei_json = _safe_script_json(original_mei_payload)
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
  .topbar-row.row-settings {{
    border-top: 1px solid #eceae2;
    background: var(--surface-soft);
    padding: 6px 16px;
    justify-content: flex-start;
    gap: 8px 14px;
  }}
  .title-block h1 {{ font-size: 0.98rem; margin: 0; line-height: 1.25; }}
  .title-block .muted {{ font-size: 0.78rem; }}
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

  .io-controls {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
  .io-controls button, .io-controls label.btn {{
    font: inherit; font-size: 0.8rem; padding: 4px 9px; border-radius: 6px;
    border: 1px solid var(--line-strong); background: var(--surface); cursor: pointer;
    font-weight: 500; color: var(--text);
  }}
  .io-controls button:hover, .io-controls label.btn:hover {{ background: #f1f0ea; }}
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
    margin-left: auto; color: var(--muted); font-size: 0.74rem; white-space: nowrap;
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
  textarea.sys-note, textarea.bar-note {{
    width: 100%; font: inherit; font-size: 0.82rem; padding: 6px 8px;
    border: 1px solid var(--line); border-radius: 5px; resize: vertical; background: #fff;
  }}
  textarea.sys-note:focus, textarea.bar-note:focus {{ outline: 2px solid #93c5fd; border-color: var(--accent); }}

  /* Measure Card */
  .bar-card {{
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

  .grade-buttons {{ display: inline-flex; gap: 3px; }}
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
<body data-layout="{html.escape(default_layout, quote=True)}" data-scope="{html.escape(default_scope, quote=True)}" data-raw="{html.escape(default_raw, quote=True)}" data-code="{html.escape(default_code, quote=True)}" data-zoom="{html.escape(default_zoom, quote=True)}">
<header class="topbar">
  <div class="topbar-row">
    <div class="title-block">
      <h1>{html.escape(title)}</h1>
      <div class="muted">{html.escape(bsb_stem)} · DdT p. {printed_page} · Gate: {'PASSED' if review_meta['gate_passed'] else 'BLOCKED'} ({review_meta['gate_blocking_errors']} err, {review_meta['gate_warnings']} warn)</div>
    </div>
    <div class="stats" id="stats-bar">
      <span class="pill" id="stat-sys">Sys: 0/{len(bundles)}</span>
      <span class="pill" id="stat-graded">Bars: 0/{total_bars}</span>
      <span class="pill pass" id="stat-pass">Pass: 0</span>
      <span class="pill minor" id="stat-minor">Minor: 0</span>
      <span class="pill major" id="stat-major">Major: 0</span>
      <span class="pill edit is-hidden" id="stat-edits">MEI Edits: 0</span>
      <span class="pill" id="stat-acc">Exact: –</span>
    </div>
    <div class="io-controls">
      <button type="button" class="primary" id="copy-text-btn">Copy to Chat</button>
      <button type="button" id="copy-json-btn">Copy JSON</button>
      <button type="button" id="export-btn">Export JSON</button>
      <label class="btn">Import JSON <input type="file" id="import-input" accept=".json" hidden></label>
    </div>
  </div>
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
    <div class="ctrl-group">
      <span class="ctrl-label">Filter</span>
      <select id="filter-select" class="ctrl-select" aria-label="Filter items">
        <option value="all">All</option>
        <option value="ungraded">Ungraded only</option>
        <option value="issues">Minor + Major</option>
        <option value="flagged">Gate-flagged</option>
        <option value="kb">Kritische Bemerkungen</option>
        <option value="events">Has Text / Events</option>
        <option value="modified">Edited MEI / Notes</option>
      </select>
    </div>
    <span class="shortcut-hint" title="Keyboard shortcuts (disabled while typing)">
      <kbd>L</kbd> Layout · <kbd>S</kbd> Scope · <kbd>R</kbd> Raw · <kbd>C</kbd> Code
    </span>
  </div>
</header>

<main>
<details class="export-panel" id="export-panel">
  <summary>Review Output &amp; Proposed MEI Edits (Copy &amp; Paste to Chat)</summary>
  <div class="export-bar">
    <label for="copy-format" class="muted">Format:</label>
    <select id="copy-format" aria-label="Copy field format">
      <option value="text">Compact Text + Notes + MEI Diffs</option>
      <option value="json">Full JSON (with edited MEI)</option>
    </select>
    <button type="button" id="copy-box-btn">Copy</button>
    <button type="button" id="select-box-btn">Select All</button>
    <span class="copy-status" id="copy-status" aria-live="polite"></span>
  </div>
  <textarea id="export-text" class="export-textarea" rows="8" readonly aria-label="Copyable review output"></textarea>
</details>
{''.join(sections_html)}
</main>
<script type="application/json" id="review-orig-mei-data">{mei_json}</script>
<script>
window.__REVIEW_META__ = {meta_json};
</script>
<script>
{workbench_js}
</script>
</body>
</html>
"""
    out_html.write_text(page_html, encoding="utf-8")
    return out_html
