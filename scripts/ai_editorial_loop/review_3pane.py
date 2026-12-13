"""Interactive 3-pane HTML benchmark review generator (Facsimile | Raw OMR | AI-Edited MEI).

Generates a self-contained HTML review dashboard for human grading of Stage 0 / Stage 2
output with:
  - Live accuracy summary header (Total bars, Graded, Pass, Minor, Major, Pass %, Acceptable %)
  - Filter controls (All / Ungraded / Minor+Major / Gate-flagged / Has Kritische Bemerkung)
  - Side-by-side 3-pane system strips (BSB Facsimile | Raw OMR | AI-Edited MEI)
  - Per-bar zoomed 3-pane cards with DSL diffs, deterministic gate badges, Kritische Bemerkungen
  - Clickable Pass / Minor / Major grading buttons + notes box + localStorage persistence
  - Live copyable text/JSON field + one-click Copy buttons + Export JSON / Import JSON buttons
"""
from __future__ import annotations

import html
import json
import os
from pathlib import Path
from typing import Any


def _rel_src(target: str | Path | None, html_out: Path) -> str:
    if not target:
        return ""
    try:
        return os.path.relpath(Path(target).resolve(), html_out.resolve().parent).replace(os.sep, "/")
    except ValueError:
        return str(target)


def build_3pane_review_html(
    *,
    title: str,
    bsb_stem: str,
    printed_page: int,
    bundles: list[dict[str, Any]],
    raw_crops: dict[str, Any],
    edited_crops: dict[str, Any],
    raw_dsl_by_measure: dict[str, dict[str, list[str]]],
    gate_report: dict[str, Any],
    out_html: Path,
) -> Path:
    """Write the interactive 3-pane HTML review page and return its path."""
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
    }

    sections_html: list[str] = []
    for bundle in bundles:
        sys_no = bundle["system"]
        facs_sys_src = _rel_src(bundle["crops"].get("facs_system_png"), out_html)
        raw_sys_src = _rel_src(raw_sys_map.get(sys_no, {}).get("png"), out_html)
        ed_sys_src = _rel_src(ed_sys_map.get(sys_no, {}).get("png"), out_html)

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
            findings_badges = ""
            if findings:
                items = "".join(
                    f'<li class="sev-{html.escape(f.get("severity", "warning"))}">'
                    f'<code>{html.escape(f.get("check", ""))}</code>: {html.escape(f.get("message", ""))}</li>'
                    for f in findings[:12]
                )
                findings_badges = f'<ul class="findings-list">{items}</ul>'
            else:
                findings_badges = '<div class="clean-badge">Gate clean for this bar</div>'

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
            )
            raw_dsl_txt = raw_dsl_txt or "No raw OMR transcription"
            ed_dsl_txt = "\n".join(
                f"St.{st}: " + " // ".join(lys) for st, lys in sorted(ed_dsl.items())
            )
            fills_txt = " · ".join(
                f"{k}: {v['actual_quarters']}/{v['expected_quarters']}" + (" ✓" if v["complete"] else " ✗")
                for k, v in sorted(m.get("layer_fills", {}).items())
            )

            bar_kb_html = ""
            if m.get("kritische_bemerkungen"):
                bar_kb_html = '<div class="kb-inline">' + " | ".join(
                    html.escape(k["text"]) for k in m["kritische_bemerkungen"]
                ) + "</div>"

            bars_html.append(f"""
            <article class="bar-card" data-bar-id="{html.escape(bar_id)}" data-measure-n="{html.escape(str(mn))}" data-system="{sys_no}" data-flagged="{has_findings}" data-kb="{has_kb}">
              <header class="bar-head">
                <div class="bar-title">
                  <strong>{html.escape(f"m. {mn}" if mn else f"Zone {s_idx}")}</strong>
                  {alignment_badges}
                  <span class="muted">Sys {sys_no}, T. {s_idx} · <code>{html.escape(mid)}</code> · {html.escape(fills_txt)}</span>
                </div>
                <div class="grade-buttons" role="group" aria-label="Grade measure {html.escape(str(mn))}">
                  <button type="button" class="grade-btn" data-grade="pass">Pass</button>
                  <button type="button" class="grade-btn" data-grade="minor">Minor</button>
                  <button type="button" class="grade-btn" data-grade="major">Major</button>
                  <button type="button" class="grade-btn clear-btn" data-grade="">Clear</button>
                </div>
              </header>
              {bar_kb_html}
              <div class="bar-panes">
                <figure>
                  <figcaption>Facsimile (BSB)</figcaption>
                  {'<img loading="lazy" src="' + html.escape(facs_m_src) + '" alt="Facsimile m.' + html.escape(str(mn)) + '">' if facs_m_src else '<div class="missing">No crop</div>'}
                </figure>
                <figure>
                  <figcaption>Raw OMR</figcaption>
                  {'<img loading="lazy" src="' + html.escape(raw_m_src) + '" alt="Raw OMR m.' + html.escape(str(mn)) + '">' if raw_m_src else '<div class="missing">No crop</div>'}
                  <pre class="dsl-box">{html.escape(raw_dsl_txt)}</pre>
                </figure>
                <figure>
                  <figcaption>AI-Edited MEI</figcaption>
                  {'<img loading="lazy" src="' + html.escape(ed_m_src) + '" alt="Edited MEI m.' + html.escape(str(mn)) + '">' if ed_m_src else '<div class="missing">No crop</div>'}
                  <pre class="dsl-box">{html.escape(ed_dsl_txt)}</pre>
                </figure>
              </div>
              <div class="bar-footer">
                <div class="bar-findings">{findings_badges}</div>
                <textarea class="bar-note" rows="2" placeholder="Editorial / grading notes for m. {html.escape(str(mn))}…"></textarea>
              </div>
            </article>""")

        sections_html.append(f"""
        <section class="system-block" id="sys-{sys_no}">
          <header class="sys-head">
            <h2>System {sys_no} <span class="muted">({bundle['measure_count']} bars · {html.escape(meter_str)} · {html.escape(clefs_str)} · key {html.escape(inc['key_sig'])})</span></h2>
            <span class="sys-badge {'badge-warn' if bundle['findings_count'] else 'badge-ok'}">{bundle['findings_count']} gate finding(s)</span>
          </header>
          {kb_html}
          <div class="system-panes">
            <figure>
              <figcaption>1. BSB Facsimile (p. {printed_page}, Sys {sys_no})</figcaption>
              {'<img src="' + html.escape(facs_sys_src) + '" alt="Facsimile system ' + str(sys_no) + '">' if facs_sys_src else '<div class="missing">No crop</div>'}
            </figure>
            <figure>
              <figcaption>2. Raw OMR (aligned strip)</figcaption>
              {'<img src="' + html.escape(raw_sys_src) + '" alt="Raw OMR system ' + str(sys_no) + '">' if raw_sys_src else '<div class="missing">No crop</div>'}
            </figure>
            <figure>
              <figcaption>3. AI-Edited MEI (Verovio 6.4.1)</figcaption>
              {'<img src="' + html.escape(ed_sys_src) + '" alt="AI-Edited MEI system ' + str(sys_no) + '">' if ed_sys_src else '<div class="missing">No crop</div>'}
            </figure>
          </div>
          <div class="bar-grid">{''.join(bars_html)}</div>
        </section>""")

    page_html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{
    --bg: #f6f5f1; --surface: #fff; --text: #1d1d1f; --muted: #5a5a62; --line: #d6d3c8;
    --pass: #15803d; --pass-bg: #dcfce7;
    --minor: #b45309; --minor-bg: #fef3c7;
    --major: #b91c1c; --major-bg: #fee2e2;
    --accent: #1d4ed8;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font: 14px/1.45 system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }}
  header.topbar {{
    position: sticky; top: 0; z-index: 10; background: var(--surface);
    border-bottom: 1px solid var(--line); padding: 12px 18px;
    display: flex; flex-wrap: wrap; gap: 10px 18px; align-items: center; justify-content: space-between;
  }}
  header.topbar h1 {{ font-size: 1.05rem; margin: 0; }}
  .stats {{ display: flex; flex-wrap: wrap; gap: 8px; font-variant-numeric: tabular-nums; font-size: 0.88rem; }}
  .pill {{ padding: 3px 9px; border-radius: 999px; border: 1px solid var(--line); background: var(--bg); }}
  .pill.pass {{ background: var(--pass-bg); color: var(--pass); border-color: var(--pass); }}
  .pill.minor {{ background: var(--minor-bg); color: var(--minor); border-color: var(--minor); }}
  .pill.major {{ background: var(--major-bg); color: var(--major); border-color: var(--major); }}
  .controls {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  .controls button, .controls select, .controls label.btn {{
    font: inherit; padding: 4px 10px; border-radius: 6px; border: 1px solid var(--line);
    background: var(--surface); cursor: pointer;
  }}
  main {{ max-width: 1840px; margin: 0 auto; padding: 14px 18px 40px; }}
  .system-block {{
    background: var(--surface); border: 1px solid var(--line); border-radius: 8px;
    padding: 14px; margin-bottom: 20px;
  }}
  .sys-head {{ display: flex; justify-content: space-between; align-items: baseline; gap: 12px; margin-bottom: 10px; }}
  .sys-head h2 {{ font-size: 1rem; margin: 0; }}
  .muted {{ color: var(--muted); font-weight: 400; font-size: 0.86rem; }}
  .sys-badge {{ font-size: 0.8rem; padding: 2px 8px; border-radius: 4px; font-weight: 600; }}
  .badge-ok {{ background: var(--pass-bg); color: var(--pass); }}
  .badge-warn {{ background: var(--minor-bg); color: var(--minor); }}
  .kb-box {{ background: #eef2ff; border-left: 4px solid var(--accent); padding: 8px 12px; margin-bottom: 10px; border-radius: 4px; }}
  .kb-box ul {{ margin: 4px 0 0 18px; padding: 0; }}
  .kb-inline {{ background: #eef2ff; border-left: 3px solid var(--accent); padding: 4px 8px; margin-bottom: 8px; font-size: 0.85rem; }}
  .system-panes {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-bottom: 12px; }}
  @media (max-width: 1100px) {{ .system-panes {{ grid-template-columns: 1fr; }} }}
  .system-panes figure, .bar-panes figure {{ margin: 0; border: 1px solid var(--line); border-radius: 4px; padding: 6px; background: #fff; }}
  figcaption {{ font-size: 0.78rem; color: var(--muted); margin-bottom: 4px; font-weight: 600; }}
  figure img {{ display: block; width: 100%; height: auto; }}
  .bar-grid {{ display: grid; gap: 10px; }}
  .bar-card {{ border: 1px solid var(--line); border-radius: 6px; padding: 10px; background: #fcfcfa; }}
  .bar-card[data-grade="pass"] {{ border-left: 5px solid var(--pass); background: #f5fbf7; }}
  .bar-card[data-grade="minor"] {{ border-left: 5px solid var(--minor); background: #fffdf5; }}
  .bar-card[data-grade="major"] {{ border-left: 5px solid var(--major); background: #fff7f7; }}
  .bar-card.is-hidden {{ display: none; }}
  .bar-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }}
  .grade-buttons {{ display: flex; gap: 4px; }}
  .grade-btn {{ padding: 3px 10px; border-radius: 5px; border: 1px solid var(--line); background: #fff; cursor: pointer; font-weight: 600; font-size: 0.82rem; }}
  .grade-btn[data-grade="pass"].active {{ background: var(--pass); color: #fff; border-color: var(--pass); }}
  .grade-btn[data-grade="minor"].active {{ background: var(--minor); color: #fff; border-color: var(--minor); }}
  .grade-btn[data-grade="major"].active {{ background: var(--major); color: #fff; border-color: var(--major); }}
  .bar-panes {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }}
  @media (max-width: 900px) {{ .bar-panes {{ grid-template-columns: 1fr; }} }}
  .dsl-box {{ margin: 6px 0 0; padding: 5px 7px; background: #f3f4f6; border-radius: 4px; font: 11.5px/1.35 ui-monospace, monospace; white-space: pre-wrap; word-break: break-word; max-height: 9em; overflow: auto; }}
  .bar-footer {{ display: grid; grid-template-columns: 1.3fr 1fr; gap: 10px; margin-top: 8px; align-items: start; }}
  @media (max-width: 900px) {{ .bar-footer {{ grid-template-columns: 1fr; }} }}
  .findings-list {{ margin: 0; padding-left: 16px; font-size: 0.8rem; }}
  .sev-error {{ color: var(--major); }}
  .sev-warning {{ color: var(--minor); }}
  .clean-badge {{ font-size: 0.8rem; color: var(--pass); font-weight: 600; }}
  textarea.bar-note {{ width: 100%; font: inherit; font-size: 0.84rem; padding: 5px 7px; border: 1px solid var(--line); border-radius: 4px; resize: vertical; }}
  .export-panel {{
    background: var(--surface); border: 1px solid var(--line); border-radius: 8px;
    padding: 10px 14px; margin-bottom: 16px;
  }}
  .export-panel summary {{ cursor: pointer; font-weight: 600; font-size: 0.92rem; }}
  .export-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0 6px; }}
  .export-bar button, .export-bar select {{
    font: inherit; font-size: 0.84rem; padding: 3px 9px; border-radius: 5px;
    border: 1px solid var(--line); background: var(--surface); cursor: pointer;
  }}
  .copy-status {{ font-size: 0.82rem; color: var(--pass); font-weight: 600; }}
  textarea.export-textarea {{
    width: 100%; font: 12px/1.4 ui-monospace, monospace; padding: 8px;
    border: 1px solid var(--line); border-radius: 4px; background: #f8f9fa; resize: vertical;
  }}
  .missing {{ padding: 16px; text-align: center; color: var(--muted); font-size: 0.82rem; }}
</style>
</head>
<body>
<header class="topbar">
  <div>
    <h1>{html.escape(title)}</h1>
    <div class="muted">{html.escape(bsb_stem)} · DdT p. {printed_page} · Gate: {'PASSED' if review_meta['gate_passed'] else 'BLOCKED'} ({review_meta['gate_blocking_errors']} errors, {review_meta['gate_warnings']} warnings)</div>
  </div>
  <div class="stats" id="stats-bar">
    <span class="pill" id="stat-total">Total: {total_bars}</span>
    <span class="pill" id="stat-graded">Graded: 0</span>
    <span class="pill pass" id="stat-pass">Pass: 0</span>
    <span class="pill minor" id="stat-minor">Minor: 0</span>
    <span class="pill major" id="stat-major">Major: 0</span>
    <span class="pill" id="stat-acc">Exact Pass: – · Pass+Minor: –</span>
  </div>
  <div class="controls">
    <select id="filter-select" aria-label="Filter bars">
      <option value="all">Show all bars</option>
      <option value="ungraded">Ungraded only</option>
      <option value="issues">Minor + Major only</option>
      <option value="flagged">Gate-flagged only</option>
      <option value="kb">Kritische Bemerkungen only</option>
    </select>
    <button type="button" id="copy-text-btn">Copy Text</button>
    <button type="button" id="copy-json-btn">Copy JSON</button>
    <button type="button" id="export-btn">Export JSON</button>
    <label class="btn">Import JSON <input type="file" id="import-input" accept=".json" hidden></label>
  </div>
</header>
<main>
<details open class="export-panel" id="export-panel">
  <summary>Review Output (Copy &amp; Paste to Chat)</summary>
  <div class="export-bar">
    <label for="copy-format" class="muted">Format:</label>
    <select id="copy-format" aria-label="Copy field format">
      <option value="text">Compact Text + Notes</option>
      <option value="json">Full JSON</option>
    </select>
    <button type="button" id="copy-box-btn">Copy</button>
    <button type="button" id="select-box-btn">Select All</button>
    <span class="copy-status" id="copy-status" aria-live="polite"></span>
  </div>
  <textarea id="export-text" class="export-textarea" rows="6" readonly aria-label="Copyable review output"></textarea>
</details>
{''.join(sections_html)}
</main>
<script>
const META = {json.dumps(review_meta, ensure_ascii=False).replace("</", "<\\/")};
const STORAGE_KEY = 'ddt-01-3pane-review:' + META.bsb_stem + ':' + META.review_id;
let grades = {{}};
try {{ grades = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{{}}'); }} catch {{ grades = {{}}; }}

function saveGrades() {{
  try {{ localStorage.setItem(STORAGE_KEY, JSON.stringify(grades)); }} catch {{}}
}}

function computeStats() {{
  const cards = [...document.querySelectorAll('.bar-card')];
  let pass = 0, minor = 0, major = 0;
  for (const card of cards) {{
    const g = grades[card.dataset.barId]?.grade || '';
    if (g === 'pass') pass++;
    else if (g === 'minor') minor++;
    else if (g === 'major') major++;
  }}
  const graded = pass + minor + major;
  const exact = graded ? ((100 * pass) / graded).toFixed(1) + '%' : '–';
  const ok = graded ? ((100 * (pass + minor)) / graded).toFixed(1) + '%' : '–';
  return {{ total: cards.length, graded, pass, minor, major, exact, ok }};
}}

function buildPayload() {{
  return {{
    meta: META,
    summary: computeStats(),
    exported_utc: new Date().toISOString(),
    grades,
  }};
}}

function buildTextSummary() {{
  const s = computeStats();
  const cards = [...document.querySelectorAll('.bar-card')];
  const issues = [];
  const tokens = [];
  for (const card of cards) {{
    const id = card.dataset.barId;
    const mn = card.dataset.measureN;
    const sys = card.dataset.system;
    const rec = grades[id] || {{ grade: '', note: '' }};
    const g = rec.grade || '';
    const note = (rec.note || '').replace(/\\s+/g, ' ').trim();
    tokens.push('m.' + mn + ':' + (g || '-'));
    if (g === 'minor' || g === 'major' || note) {{
      issues.push('- m.' + mn + ' (sys ' + sys + ', ' + id + ') [' + (g || 'ungraded') + ']' + (note ? ': ' + note : ''));
    }}
  }}
  const lines = [
    '# 3-Pane Review: ' + META.bsb_stem + ' (DdT p. ' + META.printed_page + ') [' + META.review_id + ']',
    'Summary: ' + s.graded + '/' + s.total + ' graded | Pass: ' + s.pass + ' | Minor: ' + s.minor + ' | Major: ' + s.major + ' | Exact Pass: ' + s.exact + ' | Pass+Minor: ' + s.ok,
    issues.length ? 'Issues & Notes:\\n' + issues.join('\\n') : 'Issues & Notes: (none)',
    'Grades: ' + tokens.join(' '),
  ];
  return lines.join('\\n');
}}

function refreshExportBox() {{
  const ta = document.getElementById('export-text');
  if (!ta) return;
  const fmt = document.getElementById('copy-format')?.value || 'text';
  ta.value = fmt === 'json' ? JSON.stringify(buildPayload(), null, 2) : buildTextSummary();
}}

async function copyExport(format) {{
  const fmtSelect = document.getElementById('copy-format');
  const panel = document.getElementById('export-panel');
  if (panel && !panel.open) panel.open = true;
  if (format && fmtSelect) fmtSelect.value = format;
  refreshExportBox();
  const ta = document.getElementById('export-text');
  const text = ta.value;
  let ok = false;
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    try {{
      await navigator.clipboard.writeText(text);
      ok = true;
    }} catch {{}}
  }}
  if (!ok) {{
    ta.focus();
    ta.select();
    try {{ ok = document.execCommand('copy'); }} catch {{ ok = false; }}
  }}
  const label = (fmtSelect?.value === 'json') ? 'JSON' : 'Text';
  const status = document.getElementById('copy-status');
  status.textContent = ok ? ('Copied ' + label + '!') : 'Selected — press Ctrl+C to copy';
  setTimeout(() => {{ if (status.textContent.startsWith('Copied')) status.textContent = ''; }}, 2500);
}}

function refreshStats() {{
  const s = computeStats();
  document.getElementById('stat-graded').textContent = 'Graded: ' + s.graded + '/' + s.total;
  document.getElementById('stat-pass').textContent = 'Pass: ' + s.pass;
  document.getElementById('stat-minor').textContent = 'Minor: ' + s.minor;
  document.getElementById('stat-major').textContent = 'Major: ' + s.major;
  document.getElementById('stat-acc').textContent = 'Exact Pass: ' + s.exact + ' · Pass+Minor: ' + s.ok;
  refreshExportBox();
}}

function applyCardState(card) {{
  const rec = grades[card.dataset.barId] || {{ grade: '', note: '' }};
  card.dataset.grade = rec.grade || '';
  for (const btn of card.querySelectorAll('.grade-btn')) {{
    btn.classList.toggle('active', btn.dataset.grade !== '' && btn.dataset.grade === rec.grade);
  }}
  const ta = card.querySelector('.bar-note');
  if (ta && ta.value !== (rec.note || '')) ta.value = rec.note || '';
}}

function applyFilter() {{
  const mode = document.getElementById('filter-select').value;
  for (const card of document.querySelectorAll('.bar-card')) {{
    const g = grades[card.dataset.barId]?.grade || '';
    let show = true;
    if (mode === 'ungraded') show = !g;
    else if (mode === 'issues') show = g === 'minor' || g === 'major';
    else if (mode === 'flagged') show = card.dataset.flagged === '1';
    else if (mode === 'kb') show = card.dataset.kb === '1';
    card.classList.toggle('is-hidden', !show);
  }}
}}

for (const card of document.querySelectorAll('.bar-card')) {{
  applyCardState(card);
  for (const btn of card.querySelectorAll('.grade-btn')) {{
    btn.addEventListener('click', () => {{
      const id = card.dataset.barId;
      const g = btn.dataset.grade;
      grades[id] = {{
        measure_n: card.dataset.measureN,
        system: Number(card.dataset.system),
        grade: g,
        note: card.querySelector('.bar-note').value,
      }};
      if (!g && !grades[id].note) delete grades[id];
      applyCardState(card);
      saveGrades();
      refreshStats();
      applyFilter();
    }});
  }}
  card.querySelector('.bar-note').addEventListener('input', (e) => {{
    const id = card.dataset.barId;
    const prev = grades[id] || {{ measure_n: card.dataset.measureN, system: Number(card.dataset.system), grade: '' }};
    if (!prev.grade && !e.target.value) delete grades[id];
    else grades[id] = {{ ...prev, note: e.target.value }};
    saveGrades();
    refreshExportBox();
  }});
}}

document.getElementById('filter-select').addEventListener('change', applyFilter);
document.getElementById('copy-format').addEventListener('change', refreshExportBox);
document.getElementById('copy-text-btn').addEventListener('click', () => copyExport('text'));
document.getElementById('copy-json-btn').addEventListener('click', () => copyExport('json'));
document.getElementById('copy-box-btn').addEventListener('click', () => copyExport());
document.getElementById('select-box-btn').addEventListener('click', () => {{
  const ta = document.getElementById('export-text');
  ta.focus();
  ta.select();
}});

document.getElementById('export-btn').addEventListener('click', () => {{
  const payload = buildPayload();
  const blob = new Blob([JSON.stringify(payload, null, 2) + '\\n'], {{ type: 'application/json' }});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = META.bsb_stem + '_grades.json';
  a.click();
  URL.revokeObjectURL(a.href);
}});

document.getElementById('import-input').addEventListener('change', async (e) => {{
  const file = e.target.files?.[0];
  if (!file) return;
  try {{
    const data = JSON.parse(await file.text());
    grades = data.grades || data;
    saveGrades();
    for (const card of document.querySelectorAll('.bar-card')) applyCardState(card);
    refreshStats();
    applyFilter();
  }} catch (err) {{
    alert('Could not import JSON: ' + err.message);
  }} finally {{
    e.target.value = '';
  }}
}});

refreshStats();
</script>
</body>
</html>
"""
    out_html.write_text(page_html, encoding="utf-8")
    return out_html
