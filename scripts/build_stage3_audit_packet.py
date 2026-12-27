#!/usr/bin/env python3
"""Generate Stage 3 adversarial visual audit markdown packets from Stage 2 reports."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from edition_pipeline.edition_config import EditionConfig, edition_root_for, load_edition_config

_INCOMING_ALLOWLIST = ("clefs", "key_sig", "meter")
_BLIND_FORBIDDEN = (
    "Verovio",
    "stage2_edit_mode",
    "Gate findings",
    "active_cross_bar_ties",
)
_STAFF_DSL_RE = re.compile(r"^- Staff \d+ DSL:", re.M)


def validate_blind_audit_packet(text: str) -> None:
    """Reject Stage 3 packets that are not safe to feed a blind auditor."""
    if not isinstance(text, str) or "Mode: blind" not in text:
        raise ValueError("Blind audit packet is missing 'Mode: blind'")
    for token in _BLIND_FORBIDDEN:
        if token in text:
            raise ValueError(f"Blind audit packet contains forbidden Stage-2 anchor {token!r}")
    if _STAFF_DSL_RE.search(text):
        raise ValueError("Blind audit packet contains forbidden Stage-2 Staff DSL anchors")


def _staff_sort_key(staff_n: str) -> tuple[int, int] | tuple[int, str]:
    return (0, int(staff_n)) if str(staff_n).isdigit() else (1, str(staff_n))


def _blind_incoming_state(incoming: dict | None) -> dict:
    src = incoming or {}
    return {key: src[key] for key in _INCOMING_ALLOWLIST if key in src}


def build_audit_packet(
    page: int | None,
    stage2_dir: Path,
    stage3_dir: Path,
    *,
    unit: str | None = None,
    bundles_override: Path | None = None,
    mode: str = "blind",
    use_ruler_crops: bool = False,
    edition_config: EditionConfig | None = None,
) -> Path:
    if mode not in ("blind", "anchored"):
        raise ValueError(f"Unsupported audit packet mode: {mode!r}")
    cfg = edition_config or load_edition_config(edition_root_for(stage2_dir))
    stem = unit or cfg.page_stem(int(page))
    rep_path = stage2_dir / f"{stem}_stage2_report.json"
    rep = json.loads(rep_path.read_text(encoding="utf-8"))
    page_num = int(page if page is not None else rep["page"])
    final_sum = rep["final_summary"]
    bundles = json.loads((bundles_override or Path(final_sum["bundles_json"])).read_text(encoding="utf-8"))

    edit_modes: dict[str, str] = {}
    if mode == "anchored":
        for r in range(1, int(rep["rounds_executed"]) + 1):
            ef = stage2_dir / f"{stem}_iter{r}_edits.json"
            if ef.is_file():
                ed = json.loads(ef.read_text(encoding="utf-8"))
                for sys_val in ed.values():
                    for m in (sys_val or {}).get("measures", []):
                        edit_modes[m["measure_id"]] = m.get("edit_mode", "?")

    n_bars = sum(b["measure_count"] for b in bundles)
    title = (
        "Blind Stage 3 Visual Audit Packet"
        if mode == "blind"
        else "Stage 3 Adversarial Visual Audit Packet"
    )
    lines = [
        f"# {title} — {stem} (p. {cfg.printed_page(page_num)}, {len(bundles)} systems, {n_bars} measures)",
        "",
    ]
    if mode == "blind":
        lines.append("Mode: blind")
        lines.append("")
    for b in bundles:
        lines.append(f"## System {b['system']} ({b['measure_count']} measures)")
        lines.append(f"- BSB Facsimile System PNG: `{b['crops'].get('facs_system_png')}`")
        if mode == "anchored":
            lines.append(f"- Stage-2 Verovio System PNG: `{b['crops'].get('verovio_system_png')}`")
            lines.append(f"- Incoming State: `{json.dumps(b['incoming_state'], ensure_ascii=False)}`")
        else:
            lines.append(
                f"- Incoming State: `{json.dumps(_blind_incoming_state(b.get('incoming_state')), ensure_ascii=False)}`"
            )
        if b.get("kritische_bemerkungen"):
            lines.append(f"- Kritische Bemerkungen: `{json.dumps(b['kritische_bemerkungen'], ensure_ascii=False)}`")
        lines.append("")
        for m in b["measures"]:
            mid = m["measure_id"]
            if mode == "anchored":
                em = edit_modes.get(mid, "?")
                rb = f", right={m['right_barline']}" if m.get("right_barline") else ""
                lines.append(f"### m.{m['measure_n']} (`{mid}`, stage2_edit_mode=`{em}`{rb})")
            else:
                lines.append(f"### m.{m['measure_n']} (`{mid}`)")
            crops = m["crops"]
            zoom_path = crops.get("facs_measure_png")
            if mode == "blind" and not use_ruler_crops:
                zoom_path = crops.get("facs_measure_unruled_png") or zoom_path
            lines.append(f"- Zoomed BSB PNG: `{zoom_path}`")
            if mode == "anchored":
                lines.append(f"- Zoomed Stage-2 Verovio PNG: `{m['crops'].get('verovio_measure_png')}`")
                for st_n in sorted(m.get("dsl", {}), key=_staff_sort_key):
                    lines.append(f"- Staff {st_n} DSL: `{' // '.join(m['dsl'][st_n])}`")
                if m.get("findings"):
                    lines.append(f"- Gate findings: `{json.dumps(m['findings'], ensure_ascii=False)}`")
            lines.append("")

    stage3_dir.mkdir(parents=True, exist_ok=True)
    out_name = f"stage3_audit_packet_{unit}.md" if unit else f"stage3_audit_packet_{page_num:0{cfg.source.page_digits}d}.md"
    out = stage3_dir / out_name
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pages", nargs="+", type=int, default=[])
    ap.add_argument("--units", nargs="+", default=[])
    ap.add_argument("--stage2-dir", type=Path, default=Path("validation/runs/pilot_a/stage2"))
    ap.add_argument("--stage3-dir", type=Path, default=Path("validation/runs/pilot_a/stage3"))
    ap.add_argument("--mode", choices=("blind", "anchored"), default="blind")
    ap.add_argument("--use-ruler-crops", action="store_true")
    ap.add_argument("--edition-config", type=Path)
    args = ap.parse_args()
    cfg = load_edition_config(config_path=args.edition_config) if args.edition_config else None
    for p in args.pages:
        out = build_audit_packet(p, args.stage2_dir, args.stage3_dir, mode=args.mode, use_ruler_crops=args.use_ruler_crops, edition_config=cfg)
        print(f"Wrote {out}")
    for u in args.units:
        out = build_audit_packet(None, args.stage2_dir, args.stage3_dir, unit=u, mode=args.mode, use_ruler_crops=args.use_ruler_crops, edition_config=cfg)
        print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
