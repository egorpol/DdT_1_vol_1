#!/usr/bin/env python3
"""Build an interactive 3-pane HTML review page (Facsimile | Raw OMR | AI-Edited MEI)."""
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from ai_editorial_loop.context_bundle import build_page_system_bundles
from ai_editorial_loop.dsl import MEI, XML_ID, mei_measure_to_dsl
from ai_editorial_loop.gate import run_deterministic_gate
from ai_editorial_loop.render import render_mei_page_and_crops
from ai_editorial_loop.review_3pane import build_3pane_review_html


def _extract_raw_dsl(raw_mei: Path) -> dict[str, dict[str, list[str]]]:
    root = ET.parse(raw_mei).getroot()
    all_ties = list(root.findall(f".//{MEI}tie"))
    out: dict[str, dict[str, list[str]]] = {}
    for m in root.findall(f".//{MEI}measure"):
        mid = m.get(XML_ID, "")
        if mid:
            out[mid] = mei_measure_to_dsl(m, all_ties=all_ties, include_ids=False)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", type=int, default=None, help="BSB image number (e.g. 25 for bsb00023110_00025)")
    parser.add_argument("--unit", default=None, help="Optional unit_id key in stage0_manifest.json (for split canon units)")
    parser.add_argument("--stage0-dir", type=Path, required=True, help="Stage 0 output directory containing stage0_manifest.json")
    parser.add_argument("--edited-mei", type=Path, required=True, help="Stage 0 or AI-edited MEI file to review")
    parser.add_argument("--out", type=Path, required=True, help="Output HTML file path")
    parser.add_argument("--render-dir", type=Path, default=None, help="Directory for edited MEI PNG renders (default: <out_stem>_renders next to HTML)")
    parser.add_argument("--title", default=None, help="Custom page title")
    args = parser.parse_args(argv)

    manifest = json.loads((args.stage0_dir / "stage0_manifest.json").read_text(encoding="utf-8"))
    if args.unit:
        page_entry = next((p for p in manifest["pages"] if p.get("unit_id") == args.unit or p["bsb_stem"] == args.unit), None)
        if page_entry is None:
            parser.error(f"Unit {args.unit} not found in {args.stage0_dir / 'stage0_manifest.json'}")
        stem = page_entry.get("unit_id") or page_entry["bsb_stem"]
    elif args.page is not None:
        stem = f"bsb00023110_{args.page:05d}"
        page_entry = next((p for p in manifest["pages"] if p["bsb_stem"] == stem), None)
        if page_entry is None:
            parser.error(f"Page {stem} not found in {args.stage0_dir / 'stage0_manifest.json'}")
    else:
        parser.error("Either --page or --unit must be provided")

    aligned = page_entry.get("facs_systems_aligned", not page_entry.get("zone_mismatch"))
    render_dir = args.render_dir or (args.out.parent / f"{args.out.stem}_edited_renders")
    gate = run_deterministic_gate(
        args.edited_mei,
        staff_roles=page_entry.get("staff_roles"),
        page_mode=True,
        expected_pages=1 if aligned else None,
        expected_systems=page_entry["zone_system_count"] if aligned else None,
        render_dir=render_dir,
        render_prefix=f"{stem}_edited",
        render_measures=True,
    )
    edited_crops = gate.get("verovio") or render_mei_page_and_crops(
        args.edited_mei, render_dir, prefix=f"{stem}_edited", render_measures=True
    )
    bundles = build_page_system_bundles(
        args.edited_mei,
        printed_page=page_entry["printed_page"],
        bsb_stem=page_entry["bsb_stem"],
        zone_systems=page_entry["zone_systems"],
        facs_crops=page_entry["facs_crops"],
        verovio_crops=edited_crops,
        gate_report=gate,
        system_offset=int(page_entry.get("system_offset", 0)),
    )
    raw_dsl = _extract_raw_dsl(Path(page_entry["raw_mei"]))

    title = args.title or f"3-Pane Benchmark Review · {stem} (DdT p. {page_entry['printed_page']})"
    out_path = build_3pane_review_html(
        title=title,
        bsb_stem=stem,
        printed_page=page_entry["printed_page"],
        bundles=bundles,
        raw_crops=page_entry["raw_crops"],
        edited_crops=edited_crops,
        raw_dsl_by_measure=raw_dsl,
        gate_report=gate,
        out_html=args.out,
    )
    print(f"Wrote 3-pane review HTML: {out_path}")
    print(f"Gate passed={gate['passed']} blocking={gate['blocking_error_count']} warnings={gate['warning_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
