#!/usr/bin/env python3
"""Build an interactive two-stage (blind-then-reveal) UI for the 120-bar spot-check."""
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from ai_editorial_loop import notehead_geometry as ng  # noqa: E402
from ai_editorial_loop.patch_ops import measure_surface_indices  # noqa: E402
from ai_editorial_loop.render import extract_svg_layout_boxes, render_mei_to_svg_pages  # noqa: E402

SVG = "{http://www.w3.org/2000/svg}"
CROP_SCALE = 2
SPOILER_STRINGS = (
    "answer_key",
    "ground_truth",
    "planted",
    "error_type",
    "calibration_key",
    "staff_dsl",
    "pname",
)


def _editorial_files(root: Path = ROOT) -> dict[str, Path]:
    data = json.loads((root / "validation" / "editorial-works.json").read_text(encoding="utf-8"))
    return {
        work["key"]: root / work["file"]
        for work in data.get("works") or []
        if work.get("key") and work.get("file")
    }


def _scan_spoilers(text: str, label: str, *, forbidden_terms: tuple[str, ...] = ()) -> None:
    lowered = text.lower()
    for term in (*SPOILER_STRINGS, *forbidden_terms):
        if term and term.lower() in lowered:
            raise ValueError(f"Spoiler/leak term {term!r} found in {label}")


def _draw_pitchless_ruler(raw: Image.Image, box: tuple[int, int, int, int], system: Any) -> Image.Image:
    """Overlay faint blue staff lines and first ledger lines ONLY — no pitch labels or clef text."""
    ruler = raw.copy().convert("RGBA")
    overlay = Image.new("RGBA", ruler.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay, "RGBA")
    left, top, right, _ = box
    blue = (27, 82, 166)
    for track in system.staves:
        def y_at(pos: int, absolute_x: int) -> float:
            return (system.crop_uly + track.pos_to_y(pos, absolute_x - system.crop_ulx) - top) * CROP_SCALE

        for pos in range(-2, 11, 2):
            xs = [*range(left, right, 12), right - 1]
            alpha = 85 if pos in (-2, 10) else 135
            draw.line(
                [((x - left) * CROP_SCALE, y_at(pos, x)) for x in xs],
                fill=(*blue, alpha),
                width=2,
            )
    return Image.alpha_composite(ruler, overlay).convert("RGB")


def _render_scan_assets_for_work(
    mei_root: ET.Element,
    bars: list[dict[str, Any]],
    assets_dir: Path,
    corpus_root: Path,
) -> None:
    owners = measure_surface_indices(mei_root)
    by_surface: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for bar in bars:
        surface_index = owners.get(bar["measure_id"])
        if surface_index is None:
            raise ValueError(f"{bar['bar_id']} ({bar['work_key']} {bar['measure_id']}): missing surface index")
        by_surface[surface_index].append(bar)

    crops_dir = assets_dir / "crops"
    rulers_dir = assets_dir / "rulers"
    systems_dir = assets_dir / "systems"
    for directory in (crops_dir, rulers_dir, systems_dir):
        directory.mkdir(parents=True, exist_ok=True)

    for surface_index, surface_bars in by_surface.items():
        page = ng.load_page_for_mei(mei_root, surface_index=surface_index, corpus_root=corpus_root, use_cache=False)
        if page is None:
            raise ValueError(f"{surface_bars[0]['work_key']}: missing scan geometry for surface {surface_index}")
        with Image.open(page.scan_path) as source:
            scan = source.convert("RGB")
        for bar in surface_bars:
            bar_id = bar["bar_id"]
            system, zone = page.system_for_measure(bar["measure_id"])
            if system is None or zone is None:
                raise ValueError(f"{bar_id}: missing scan zone for {bar['measure_id']}")
            box = (
                max(0, int(zone["ulx"]) - 90),
                max(0, int(zone["uly"]) - 56),
                min(scan.width, int(zone["lrx"]) + 90),
                min(scan.height, int(zone["lry"]) + 56),
            )
            raw = scan.crop(box).resize(
                ((box[2] - box[0]) * CROP_SCALE, (box[3] - box[1]) * CROP_SCALE),
                Image.Resampling.BICUBIC,
            )
            raw.save(crops_dir / f"{bar_id}_raw.png")
            _draw_pitchless_ruler(raw, box, system).save(rulers_dir / f"{bar_id}_ruler.png")

            strip_top = max(0, int(system.crop_uly) - 24)
            strip_bot = min(scan.height, int(system.crop_lry) + 24)
            strip = scan.crop((0, strip_top, scan.width, strip_bot)).convert("RGBA")
            overlay = Image.new("RGBA", strip.size, (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay, "RGBA")
            rect = (
                max(0, int(zone["ulx"]) - 10),
                max(0, int(zone["uly"]) - strip_top - 10),
                min(strip.width - 1, int(zone["lrx"]) + 10),
                min(strip.height - 1, int(zone["lry"]) - strip_top + 10),
            )
            draw.rectangle(rect, fill=(27, 110, 194, 34), outline=(18, 76, 121, 235), width=5)
            Image.alpha_composite(strip, overlay).convert("RGB").save(
                systems_dir / f"{bar_id}_sys.jpg", quality=86
            )


def _sanitize_svg_element(node: ET.Element, work_keys: tuple[str, ...]) -> None:
    """Remove work-identifying IDs and spanning class tokens while preserving glyph defs/uses."""
    for elem in node.iter():
        if elem.tag.endswith("defs"):
            continue
        eid = elem.get("id")
        if eid and (
            elem.get("class") in {"measure", "system", "page", "staff", "layer"}
            or any(wk in eid for wk in work_keys)
        ):
            del elem.attrib["id"]
        cls = elem.get("class")
        if cls and any(wk in cls for wk in work_keys):
            kept = [tok for tok in cls.split() if not any(wk in tok for wk in work_keys)]
            if kept:
                elem.set("class", " ".join(kept))
            else:
                del elem.attrib["class"]
        for attr in list(elem.attrib):
            if attr in {"href", "{http://www.w3.org/1999/xlink}href"}:
                continue
            val = elem.attrib.get(attr, "")
            if any(wk in val for wk in work_keys):
                del elem.attrib[attr]


def _render_svg_assets_for_work(
    mei_path: Path,
    bars: list[dict[str, Any]],
    assets_dir: Path,
    work_keys: tuple[str, ...],
) -> None:
    svgs_dir = assets_dir / "svgs"
    svgs_dir.mkdir(parents=True, exist_ok=True)
    wanted: dict[str, list[str]] = defaultdict(list)
    for bar in bars:
        wanted[bar["measure_id"]].append(bar["bar_id"])

    pages, _, _ = render_mei_to_svg_pages(mei_path)
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    remaining = set(wanted)
    for page in pages:
        if not remaining:
            break
        root = ET.fromstring(page)
        systems = root.findall(f".//{SVG}g[@class='system']")
        if not any(m.get("id") in remaining for s in systems for m in s.findall(f".//{SVG}g[@class='measure']")):
            continue
        boxes = extract_svg_layout_boxes(page)["systems"]
        page_margin = root.find(f".//{SVG}g[@class='page-margin']")
        page_transform = page_margin.get("transform", "") if page_margin is not None else ""
        for bounds in boxes:
            system = systems[bounds["system_index"] - 1]
            for box in bounds["measures"]:
                mid = box["measure_id"]
                if mid not in remaining:
                    continue
                x = bounds["x1"] - 480
                y = bounds["content_y1"] - 1200
                width = bounds["x2"] - x + 480
                height = bounds["content_y2"] - y + 1200
                for bar_id in wanted[mid]:
                    sliced = ET.Element(
                        SVG + "svg",
                        {"id": root.get("id", ""), "viewBox": f"{x:g} {y:g} {width:g} {height:g}"},
                    )
                    for tag in ("desc", "defs", "style"):
                        for node in root.findall(SVG + tag):
                            sliced.append(node)
                    ET.SubElement(
                        sliced,
                        SVG + "rect",
                        x=str(x),
                        y=str(y),
                        width=str(width),
                        height=str(height),
                        fill="white",
                        style="stroke:none",
                    )
                    ET.SubElement(
                        sliced,
                        SVG + "rect",
                        x=str(box["x1"]),
                        y=str(box["y1"] - 380),
                        width=str(box["x2"] - box["x1"]),
                        height=str(box["y2"] - box["y1"] + 760),
                        rx="120",
                        fill="#9cc5ec",
                        opacity="0.38",
                        style="stroke:none",
                        **{"data-bar": bar_id},
                    )
                    group = ET.SubElement(sliced, SVG + "g", {"transform": page_transform})
                    sys_copy = ET.fromstring(ET.tostring(system, encoding="utf-8"))
                    _sanitize_svg_element(sys_copy, work_keys)
                    group.append(sys_copy)
                    svg_bytes = ET.tostring(sliced, encoding="utf-8", default_namespace=None)
                    _scan_spoilers(svg_bytes.decode("utf-8"), f"{bar_id}.svg", forbidden_terms=work_keys)
                    (svgs_dir / f"{bar_id}.svg").write_bytes(svg_bytes)
                remaining.discard(mid)
    if remaining:
        raise ValueError(f"{mei_path}: Verovio did not render system context for {', '.join(sorted(remaining))}")


def _build_review_html(ui_packet: dict[str, Any]) -> str:
    payload = json.dumps(ui_packet, indent=2, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    return HTML_TEMPLATE.replace("__PACKET_JSON__", payload)


def build_spotcheck_ui(
    spotcheck_dir: Path,
    *,
    root: Path = ROOT,
    works_filter: set[str] | None = None,
    render_assets: bool = True,
) -> dict[str, Any]:
    spotcheck_dir = Path(spotcheck_dir)
    packet_path = spotcheck_dir / "spotcheck_packet.json"
    key_path = spotcheck_dir / "spotcheck_key.json"
    if not packet_path.is_file() or not key_path.is_file():
        raise FileNotFoundError(f"Expected spotcheck_packet.json and spotcheck_key.json in {spotcheck_dir}")

    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    key = json.loads(key_path.read_text(encoding="utf-8"))
    packet_bars = {row["bar_id"]: row for row in packet.get("bars") or []}
    key_bars = list(key.get("bars") or [])
    if len(key_bars) != len(packet_bars):
        raise ValueError("spotcheck_packet.json and spotcheck_key.json bar counts differ")

    files = _editorial_files(root)
    by_work: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for bar in key_bars:
        by_work[bar["work_key"]].append(bar)
    all_work_keys = tuple(sorted(by_work))

    assets_dir = spotcheck_dir / "review_assets"
    rendered_works = 0
    rendered_bars = 0
    if render_assets:
        for work_key, bars in sorted(by_work.items()):
            if works_filter and work_key not in works_filter:
                continue
            mei_path = files[work_key]
            mei_root = ET.parse(mei_path).getroot()
            _render_scan_assets_for_work(mei_root, bars, assets_dir, root)
            _render_svg_assets_for_work(mei_path, bars, assets_dir, all_work_keys)
            rendered_works += 1
            rendered_bars += len(bars)

    ui_items = []
    for idx, bar in enumerate(packet.get("bars") or [], start=1):
        bar_id = bar["bar_id"]
        ui_items.append({
            "bar_id": bar_id,
            "index": idx,
            "printed_page": bar.get("printed_page"),
            "assets": {
                "system_strip": f"review_assets/systems/{bar_id}_sys.jpg",
                "raw_crop": f"review_assets/crops/{bar_id}_raw.png",
                "ruler_crop": f"review_assets/rulers/{bar_id}_ruler.png",
                "verovio_svg": f"review_assets/svgs/{bar_id}.svg?v=2",
            },
        })

    ui_packet = {
        "schema_version": 1,
        "packet": spotcheck_dir.name,
        "sample_size": len(ui_items),
        "mode": "two_stage_blind_reveal",
        "items": ui_items,
    }
    html = _build_review_html(ui_packet)
    _scan_spoilers(html, "review.html", forbidden_terms=all_work_keys)
    review_html = spotcheck_dir / "review.html"
    review_html.write_text(html, encoding="utf-8")
    return {
        "ok": True,
        "review_html": str(review_html),
        "bars": len(ui_items),
        "rendered_works": rendered_works,
        "rendered_bars": rendered_bars,
    }


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Blind Facsimile Spot-Check (120 Bars)</title>
<style>
:root {
  color-scheme: light;
  --ink: #1d2730;
  --muted: #505e6b;
  --paper: #f6f5f0;
  --card: #ffffff;
  --border: #cbd3da;
  --accent: #124c79;
  --ok: #1b6e3c;
  --ok-bg: #e7f6ed;
  --bad: #962b22;
  --bad-bg: #fdeceb;
  --warn: #8a5a08;
  --warn-bg: #fff3d6;
}
* { box-sizing: border-box; }
body { margin: 0; color: var(--ink); background: var(--paper); font: 1rem/1.45 system-ui, sans-serif; }
header, main { max-width: 98rem; margin: auto; padding: .9rem clamp(.8rem, 3vw, 2.2rem); }
header { border-bottom: 1px solid var(--border); }
h1, h2, h3 { font-family: Georgia, serif; margin: .2rem 0 .5rem; }
h1 { font-size: clamp(1.45rem, 3.2vw, 2.1rem); }
.subtitle { color: var(--muted); font-size: .92rem; margin: 0 0 .5rem; }
nav, .toolbar, .actions { display: flex; flex-wrap: wrap; align-items: center; gap: .45rem; margin: .5rem 0; }
button, textarea { font: inherit; color: inherit; }
button {
  border: 1px solid #aeb9c4; border-radius: .32rem; padding: .38rem .72rem;
  background: #fff; cursor: pointer; font-weight: 500;
}
button:hover:not(:disabled) { border-color: var(--accent); }
button[aria-pressed="true"], button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
button.pass { border-color: var(--ok); color: var(--ok); background: var(--ok-bg); }
button.pass.selected { background: var(--ok); color: #fff; }
button.fail { border-color: var(--bad); color: var(--bad); background: var(--bad-bg); }
button.fail.selected { background: var(--bad); color: #fff; }
button.defer { border-color: var(--warn); color: var(--warn); background: var(--warn-bg); }
button.defer.selected { background: var(--warn); color: #fff; }
button:disabled { opacity: .5; cursor: default; }
:focus-visible { outline: 3px solid #207bb7; outline-offset: 2px; }
.panel {
  background: var(--card); border: 1px solid var(--border); border-radius: .45rem;
  padding: .9rem 1rem; margin-bottom: .9rem; min-width: 0;
}
.layout { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.15fr); gap: .9rem; align-items: start; }
@media (max-width: 60rem) { .layout { grid-template-columns: 1fr; } }
img { display: block; width: 100%; height: auto; background: #fff; border: 1px solid #e2e7ec; border-radius: .25rem; }
.crop-img { max-height: 36rem; object-fit: contain; width: 100%; }
.sys-img { width: 100%; }
.svg-wrap { overflow-x: auto; background: #fff; border: 1px solid #e2e7ec; border-radius: .25rem; padding: .35rem; }
.svg-wrap img { border: 0; }
.veil {
  border: 2px dashed #9eb3c7; border-radius: .4rem; background: #f2f6fa;
  padding: 2.2rem 1.2rem; text-align: center;
}
.veil p { color: var(--muted); max-width: 34rem; margin: .4rem auto 1rem; }
.reveal-btn { font-size: 1.05rem; padding: .6rem 1.2rem; }
.meta-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: .6rem; margin-bottom: .5rem; }
.pill {
  display: inline-block; padding: .15rem .55rem; border-radius: 999px; font-size: .82rem; font-weight: 700;
  border: 1px solid var(--border); background: #eef3f7; color: var(--ink);
}
.pill.pass { background: var(--ok-bg); color: var(--ok); border-color: var(--ok); }
.pill.fail { background: var(--bad-bg); color: var(--bad); border-color: var(--bad); }
.pill.defer { background: var(--warn-bg); color: var(--warn); border-color: var(--warn); }
textarea {
  width: 100%; min-height: 3.4rem; padding: .45rem .6rem; border: 1px solid #aeb9c4;
  border-radius: .3rem; background: #fff; margin-top: .35rem;
}
.progress-bar { width: 100%; height: .42rem; background: #dde3e9; border-radius: 999px; overflow: hidden; margin-top: .35rem; }
.progress-fill { height: 100%; background: var(--accent); transition: width .15s ease; }
.hint { color: var(--muted); font-size: .86rem; }
#storage-status { color: var(--muted); font-size: .88rem; }
kbd {
  display: inline-block; padding: .05rem .32rem; font-size: .82rem; font-family: inherit; font-weight: 700;
  border: 1px solid #b7c2cc; border-radius: .22rem; background: #f4f6f8;
}
</style></head><body>
<header>
  <h1>Blind Facsimile Spot-Check (120 Bars)</h1>
  <p class="subtitle">Stage 1: read the 1892 print system strip (clef, key signature, prior accidentals) and zoomed bar crop blind. Stage 2: press <kbd>Space</kbd> to reveal the encoded bar and record <kbd>P</kbd> Matches print or <kbd>D</kbd> Discrepancy.</p>
  <nav id="filters" aria-label="Filter bars"></nav>
  <div class="toolbar">
    <button id="prev">Previous · K</button>
    <button id="next">Next · J</button>
    <span id="progress"></span>
    <button id="download">Download spotcheck_responses.json</button>
    <button id="import">Import JSON</button>
    <input id="import-file" type="file" accept=".json,application/json" hidden>
    <span id="storage-status" role="status"></span>
  </div>
  <div class="progress-bar"><div id="progress-fill" class="progress-fill" style="width:0%"></div></div>
</header>
<main id="stage"></main>
<script type="application/json" id="spotcheck-data">__PACKET_JSON__</script>
<script>
(() => {
  const packet = JSON.parse(document.getElementById("spotcheck-data").textContent);
  const endpoint = "/api/packet-state?packet=" + encodeURIComponent(packet.packet);
  const localKey = "ddt-spotcheck-v1:" + packet.packet;

  let decisions = {};
  let draftNotes = {};
  let filter = "unreviewed";
  let currentId = packet.items[0] ? packet.items[0].bar_id : null;
  let showRuler = false;
  let revealedBarId = null;
  let barShownAt = Date.now();
  let revealedAtIso = null;

  const $ = id => document.getElementById(id);
  const nowIso = () => new Date().toISOString();
  function captureDraft() {
    const el = $("bar-note");
    if (el && currentId) draftNotes[currentId] = el.value;
  }

  function statusOf(rec) {
    if (!rec || typeof rec !== "object") return "unreviewed";
    if (rec.matches_print === true) return "pass";
    if (rec.matches_print === false) return "fail";
    if (rec.status === "deferred") return "defer";
    return "unreviewed";
  }

  function isFinal(rec) {
    const st = statusOf(rec);
    return st === "pass" || st === "fail";
  }

  const FILTERS = {
    unreviewed: ["Unreviewed", item => !isFinal(decisions[item.bar_id])],
    all: ["All", () => true],
    pass: ["Matches print", item => statusOf(decisions[item.bar_id]) === "pass"],
    fail: ["Discrepancies", item => statusOf(decisions[item.bar_id]) === "fail"],
    defer: ["Deferred", item => statusOf(decisions[item.bar_id]) === "defer"],
  };

  function visibleItems() {
    return packet.items.filter(FILTERS[filter][1]);
  }

  function saveLocal() {
    try {
      localStorage.setItem(localKey, JSON.stringify({
        schema_version: 1, packet: packet.packet, updated_utc: nowIso(), decisions
      }));
      return true;
    } catch { return false; }
  }

  async function saveDecision(barId, rec) {
    decisions[barId] = rec;
    const localOk = saveLocal();
    try {
      const resp = await fetch(endpoint, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({item_id: barId, decision: rec}),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      $("storage-status").textContent = "Saved to decisions.json";
    } catch {
      $("storage-status").textContent = localOk
        ? "Saved in browser (server unavailable — download JSON before closing)"
        : "Autosave failed — download JSON";
    }
  }

  async function syncAllToServer() {
    try {
      const resp = await fetch(endpoint, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({decisions}),
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      $("storage-status").textContent = "Synced to decisions.json";
    } catch {
      $("storage-status").textContent = "Loaded locally (server unavailable)";
    }
  }

  async function loadInitial() {
    let localDecs = {};
    try {
      const raw = localStorage.getItem(localKey);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed.decisions === "object") localDecs = parsed.decisions;
      }
    } catch {}
    let serverDecs = {};
    try {
      const resp = await fetch(endpoint);
      if (resp.ok) {
        const state = await resp.json();
        if (state && typeof state.decisions === "object") serverDecs = state.decisions;
        $("storage-status").textContent = "Connected to review_server (autosave active)";
      }
    } catch {
      $("storage-status").textContent = "Offline mode (saving to browser localStorage)";
    }
    decisions = {...localDecs, ...serverDecs};
    for (const [k, v] of Object.entries(localDecs)) {
      const s = serverDecs[k];
      if (!s || (v.decided_utc && (!s.decided_utc || v.decided_utc > s.decided_utc))) {
        decisions[k] = v;
      }
    }
    saveLocal();
    const first = visibleItems()[0] || packet.items[0];
    if (first) currentId = first.bar_id;
    render();
  }

  function selectBar(barId) {
    captureDraft();
    currentId = barId;
    revealedBarId = null;
    revealedAtIso = null;
    barShownAt = Date.now();
    render();
  }

  function step(delta) {
    const vis = visibleItems();
    if (!vis.length) return;
    const idx = Math.max(0, vis.findIndex(it => it.bar_id === currentId));
    const next = vis[(idx + delta + vis.length) % vis.length];
    selectBar(next.bar_id);
  }

  function advanceAfterSave(savedId) {
    const vis = visibleItems();
    if (!vis.length) { render(); return; }
    const idx = vis.findIndex(it => it.bar_id === savedId);
    if (idx >= 0) {
      const next = vis[Math.min(idx + 1, vis.length - 1)];
      selectBar(next.bar_id);
    } else {
      selectBar(vis[0].bar_id);
    }
  }

  function revealCurrent() {
    if (!currentId) return;
    if (revealedBarId !== currentId) {
      captureDraft();
      revealedBarId = currentId;
      revealedAtIso = nowIso();
      render();
    }
  }

  async function recordVerdict(kind, {advance = true} = {}) {
    const item = packet.items.find(it => it.bar_id === currentId);
    if (!item) return;
    const noteEl = $("bar-note");
    const note = noteEl ? noteEl.value.trim() : ((decisions[item.bar_id] || {}).note || "");
    const prev = decisions[item.bar_id] || {};
    const blindMs = revealedAtIso
      ? Math.max(0, Date.parse(revealedAtIso) - barShownAt)
      : (typeof prev.blind_read_ms === "number" ? prev.blind_read_ms : Math.max(0, Date.now() - barShownAt));
    const rec = {
      note,
      blind_read_ms: blindMs,
      revealed_utc: revealedAtIso || prev.revealed_utc || nowIso(),
      decided_utc: nowIso(),
    };
    if (kind === "pass") {
      rec.matches_print = true;
      rec.status = "matches_print";
    } else if (kind === "fail") {
      rec.matches_print = false;
      rec.status = "discrepancy";
    } else {
      rec.status = "deferred";
    }
    await saveDecision(item.bar_id, rec);
    if (advance) {
      advanceAfterSave(item.bar_id);
    } else {
      render();
    }
  }

  function render() {
    const nav = $("filters");
    nav.innerHTML = "";
    for (const [key, [label, pred]] of Object.entries(FILTERS)) {
      const count = packet.items.filter(pred).length;
      const btn = document.createElement("button");
      btn.textContent = `${label} (${count})`;
      btn.setAttribute("aria-pressed", String(filter === key));
      btn.onclick = () => {
        filter = key;
        const vis = visibleItems();
        if (vis.length && !vis.some(it => it.bar_id === currentId)) {
          selectBar(vis[0].bar_id);
        } else {
          render();
        }
      };
      nav.appendChild(btn);
    }

    const reviewed = packet.items.filter(it => isFinal(decisions[it.bar_id])).length;
    const discrepancies = packet.items.filter(it => statusOf(decisions[it.bar_id]) === "fail").length;
    const deferred = packet.items.filter(it => statusOf(decisions[it.bar_id]) === "defer").length;
    $("progress").textContent = `${reviewed} / ${packet.sample_size} reviewed · ${discrepancies} discrepancies` +
      (deferred ? ` · ${deferred} deferred` : "");
    $("progress-fill").style.width = `${(100 * reviewed / Math.max(1, packet.sample_size)).toFixed(1)}%`;

    const vis = visibleItems();
    const stage = $("stage");
    if (!vis.length) {
      stage.innerHTML = `<section class="panel"><h2>No bars in "${FILTERS[filter][0]}"</h2>` +
        `<p>All ${reviewed} / ${packet.sample_size} bars are reviewed (${discrepancies} discrepancies). ` +
        `Switch filter above to inspect recorded decisions or click <strong>Download spotcheck_responses.json</strong>.</p></section>`;
      return;
    }

    let item = vis.find(it => it.bar_id === currentId);
    if (!item) {
      item = vis[0];
      currentId = item.bar_id;
      revealedBarId = null;
      revealedAtIso = null;
      barShownAt = Date.now();
    }
    const visIdx = vis.indexOf(item) + 1;
    const saved = decisions[item.bar_id];
    const st = statusOf(saved);
    const isRevealed = revealedBarId === item.bar_id || st === "pass" || st === "fail";
    const noteText = (item.bar_id in draftNotes) ? draftNotes[item.bar_id] : ((saved && saved.note) ? saved.note : "");
    const safeNote = noteText.replace(/&/g, "&amp;").replace(/</g, "&lt;");

    const pillText = st === "pass" ? "Matches print" : st === "fail" ? "Discrepancy" : st === "defer" ? "Deferred" : "Unreviewed";
    const pillCls = st === "unreviewed" ? "pill" : `pill ${st}`;

    stage.innerHTML = `
      <section class="panel">
        <div class="meta-row">
          <div>
            <h2 style="display:inline;margin-right:.6rem">${item.bar_id}</h2>
            <span class="hint">Bar ${item.index} of ${packet.sample_size} (${visIdx} of ${vis.length} in view) · Printed page ${item.printed_page}</span>
          </div>
          <span class="${pillCls}">${pillText}</span>
        </div>
        <h3 style="font-size:1rem;margin-top:.2rem">1892 Print — Full System Strip (target bar outlined)</h3>
        <img class="sys-img" src="${item.assets.system_strip}" alt="System strip for ${item.bar_id}">
      </section>
      <div class="layout">
        <section class="panel">
          <div class="meta-row">
            <h3 style="margin:0">Stage 1: 1892 Print Crop (Blind)</h3>
            <button id="toggle-ruler" aria-pressed="${showRuler}">${showRuler ? "Pitchless staff lines: ON (R)" : "Show pitchless staff lines (R)"}</button>
          </div>
          <img class="crop-img" src="${showRuler ? item.assets.ruler_crop : item.assets.raw_crop}" alt="Facsimile crop for ${item.bar_id}">
        </section>
        <section class="panel">
          <h3 style="margin-top:0">Stage 2: Published Encoding &amp; Verdict</h3>
          ${isRevealed ? `
            <div class="svg-wrap">
              <img src="${item.assets.verovio_svg}" alt="Rendered bar ${item.bar_id}">
            </div>
            <div class="actions" style="margin-top:.8rem">
              <button id="btn-pass" class="pass ${st === "pass" ? "selected" : ""}">Matches print · P</button>
              <button id="btn-fail" class="fail ${st === "fail" ? "selected" : ""}">Discrepancy · D</button>
              <button id="btn-defer" class="defer ${st === "defer" ? "selected" : ""}">Defer · U</button>
            </div>
            <label class="hint" for="bar-note">Note (optional; describe any pitch, accidental, rhythm, or tie discrepancy):</label>
            <textarea id="bar-note" placeholder="e.g. Staff 2 beat 3 print d3 vs encoded c3">${safeNote}</textarea>
            <div class="actions">
              <button id="btn-save-fail" class="fail" style="display:${st === "fail" ? "inline-block" : "none"}">Save note &amp; Next</button>
              <span class="hint">Shortcuts: <kbd>P</kbd> Matches · <kbd>D</kbd> Discrepancy · <kbd>U</kbd> Defer · <kbd>R</kbd> Lines · <kbd>J</kbd>/<kbd>K</kbd> Next/Prev</span>
            </div>
          ` : `
            <div class="veil">
              <p>Read the target bar from the 1892 print first (check clef and key signature at the left of the system strip above), then reveal the published encoding to compare.</p>
              <button id="btn-reveal" class="primary reveal-btn">Reveal published encoding · Space</button>
            </div>
            <label class="hint" for="bar-note" style="display:block;margin-top:.75rem">Optional blind reading note before reveal:</label>
            <textarea id="bar-note" placeholder="Optional quick note before revealing...">${safeNote}</textarea>
          `}
        </section>
      </div>
    `;

    $("toggle-ruler").onclick = () => { captureDraft(); showRuler = !showRuler; render(); };
    if ($("bar-note")) {
      $("bar-note").oninput = e => { draftNotes[item.bar_id] = e.target.value; };
    }
    if (isRevealed) {
      $("btn-pass").onclick = () => recordVerdict("pass", {advance: true});
      $("btn-fail").onclick = async () => {
        await recordVerdict("fail", {advance: false});
        const noteBox = $("bar-note");
        if (noteBox) { noteBox.focus(); }
      };
      $("btn-save-fail").onclick = () => recordVerdict("fail", {advance: true});
      $("btn-defer").onclick = () => recordVerdict("defer", {advance: true});
    } else {
      $("btn-reveal").onclick = revealCurrent;
    }
  }

  $("prev").onclick = () => step(-1);
  $("next").onclick = () => step(1);
  $("download").onclick = () => {
    const out = {
      schema_version: 1,
      packet: packet.packet,
      updated_utc: nowIso(),
      responses: Object.fromEntries(
        Object.entries(decisions).filter(([, v]) => typeof v.matches_print === "boolean")
      ),
      decisions,
    };
    const blob = new Blob([JSON.stringify(out, null, 2) + "\n"], {type: "application/json"});
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "spotcheck_responses.json";
    a.click();
    URL.revokeObjectURL(a.href);
  };
  $("import").onclick = () => $("import-file").click();
  $("import-file").onchange = async evt => {
    const file = evt.target.files[0];
    if (!file) return;
    try {
      const parsed = JSON.parse(await file.text());
      const incoming = parsed.decisions || parsed.responses || parsed;
      if (!incoming || typeof incoming !== "object") throw new Error("Invalid JSON");
      decisions = {...decisions, ...incoming};
      saveLocal();
      await syncAllToServer();
      render();
    } catch (err) {
      alert("Could not import responses: " + err.message);
    }
    evt.target.value = "";
  };

  document.addEventListener("keydown", evt => {
    const tag = (evt.target && evt.target.tagName || "").toLowerCase();
    if (tag === "textarea" || tag === "input") {
      if ((evt.ctrlKey || evt.metaKey) && evt.key === "Enter") {
        evt.preventDefault();
        const st = statusOf(decisions[currentId]);
        recordVerdict(st === "fail" ? "fail" : "pass", {advance: true});
      }
      return;
    }
    if (evt.metaKey || evt.ctrlKey || evt.altKey) return;
    const key = evt.key.toLowerCase();
    if (key === "j") { evt.preventDefault(); step(1); }
    else if (key === "k") { evt.preventDefault(); step(-1); }
    else if (key === "r") { evt.preventDefault(); captureDraft(); showRuler = !showRuler; render(); }
    else if (evt.code === "Space") {
      const saved = decisions[currentId];
      const st = statusOf(saved);
      if (revealedBarId !== currentId && st !== "pass" && st !== "fail") {
        evt.preventDefault();
        revealCurrent();
      }
    } else if (key === "p") {
      const st = statusOf(decisions[currentId]);
      if (revealedBarId === currentId || st === "pass" || st === "fail") {
        evt.preventDefault();
        recordVerdict("pass", {advance: true});
      }
    } else if (key === "d") {
      const st = statusOf(decisions[currentId]);
      if (revealedBarId === currentId || st === "pass" || st === "fail") {
        evt.preventDefault();
        recordVerdict("fail", {advance: false}).then(() => {
          const noteBox = $("bar-note");
          if (noteBox) noteBox.focus();
        });
      }
    } else if (key === "u") {
      const st = statusOf(decisions[currentId]);
      if (revealedBarId === currentId || st === "pass" || st === "fail") {
        evt.preventDefault();
        recordVerdict("defer", {advance: true});
      }
    }
  });

  loadInitial();
})();
</script>
</body></html>
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--spotcheck-dir",
        type=Path,
        default=ROOT / "validation" / "runs" / "benchmark_h1_h5" / "spotcheck",
    )
    parser.add_argument("--work", action="append", default=[], help="Optional work_key filter for incremental SVG/crop refresh")
    parser.add_argument("--no-render", action="store_true", help="Rebuild review.html without re-rendering image/SVG assets")
    args = parser.parse_args(argv)
    result = build_spotcheck_ui(
        args.spotcheck_dir,
        works_filter=set(args.work) if args.work else None,
        render_assets=not args.no_render,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
