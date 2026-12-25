"""Pure-stdlib helpers for isolated Stage 3b zoomed-PNG visual adjudication.

Keeps zoomed BSB/Verovio PNG inspection inside read-only adjudication subagents so
the coordinator receives only compact text verdicts and ready-to-apply patch ops.
Strictly stdlib-only so both Antigravity `run_workflow` (system python3) and pytest
(.venv/bin/python) can import and test this module directly.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from edition_pipeline.fingerprints import sha256_json
from edition_pipeline.receipts import REPO_ROOT, atomic_write_json, build_stage3b_receipt, write_receipt

ADJUDICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "batch_id": {"type": "string"},
        "stem": {"type": "string"},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "measure_id": {"type": "string"},
                    "measure_n": {"type": "string"},
                    "system": {"type": "integer"},
                    "verdict": {
                        "type": "string",
                        "enum": [
                            "confirmed",
                            "false_positive",
                            "editorial_note",
                            "needs_coordinator_review",
                        ],
                    },
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "evidence": {"type": "string"},
                    "layer_duration_check": {"type": "string"},
                    "ops": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                },
                "required": [
                    "measure_id",
                    "measure_n",
                    "system",
                    "verdict",
                    "confidence",
                    "evidence",
                    "layer_duration_check",
                    "ops",
                ],
            },
        },
        "batch_notes": {"type": "string"},
    },
    "required": ["batch_id", "stem", "decisions", "batch_notes"],
}

ADJUDICATOR_INSTRUCTIONS = """You are an independent Stage 3b musicological adjudicator for Samuel Scheidt's Tabulatura Nova (DdT Vol. 1, ed. Max Seiffert, 1892, BSB bsb00023110).

ROLE & ISOLATION:
- You are READ-ONLY. Never modify any file on disk and never run shell commands.
- Your job is to visually verify every candidate Stage 3a finding against the native-resolution zoomed BSB facsimile PNG and Stage-2 Verovio PNG via `read_file`, then return a strict JSON adjudication via `finish`.
- Stage 3a auditors occasionally emit false positives (e.g., misreading a ledger line, confusing C3/F4/C1 clefs, flagging a printed cautionary accidental, or flagging an intentional editorial convention). NEVER accept a finding on trust — inspect the zoomed BSB crop pixel-by-pixel!

DECISION RULES:
1. For EVERY measure in your batch, call `read_file` on its zoomed `facs_measure_png` AND `verovio_measure_png` (plus `facs_system_png` and any listed `neighbor_crops` for tie/clef/cross-bar findings).
2. Choose one `verdict` per measure:
   - `"confirmed"`: The BSB facsimile unequivocally proves Stage 2 MEI has a real discrepancy. Emit exact, complete, ready-to-apply `ops` matching the Stage 2 `patch_ops` JSON schema (`replace_measure_dsl`, `replace_layer_dsl`, `set_pitch`, `set_dur`, `set_accid`, `set_cross_staff`, `add_tie`, `remove_tie`, `add_slur`, `remove_slur`, `add_dir`, `add_fermata`, `delete_event`).
   - `"false_positive"`: The Stage 2 MEI already matches the 1892 BSB print faithfully; emit `ops: []`.
   - `"editorial_note"`: The printed 1892 DdT score has an intentional quirk (e.g. Kritische Bemerkung, diplomatic `<space>`, split bar, fingering/heading handled during assembly) requiring an editorial `<annot>` or assembly flag rather than altering the notation; emit `ops: []` (unless a notation fix is also needed) and state the exact note in `evidence`.
   - `"needs_coordinator_review"`: Scan ink is genuinely illegible/ambiguous or requires a multi-bar cross-page/structural decision; emit `ops: []` and explain exactly what the coordinator must inspect.
3. Verify layer duration arithmetic in `layer_duration_check` BEFORE emitting any `replace_measure_dsl` or `replace_layer_dsl` op (8.0 quarters in 4/2, 4.0 in 4/4, 6.0 in 6/4, 3.0 in 3/4, or explicit `@metcon="false"` for intentional incomplete/split/final-long bars).
4. Clef landmarks:
   - G2: lines e4,g4,b4,d5,f5; spaces f4,a4,c5,e5.
   - F4: lines g2,b2,d3,f3,a3; spaces a2,c3,e3,g3.
   - C1: lines c4,e4,g4,b4,d5; spaces d4,f4,a4,c5.
   - C3: lines f3,a3,c4,e4,g4; spaces g3,b3,d4,f4.
   - C4: lines d3,f3,a3,c4,e4; spaces e3,g3,b3,d4.
5. Keep `evidence` concise (1–3 sentences citing exact staff/layer/beat/line-or-space seen in the zoomed BSB crop).
"""

_PACKET_SYS_RE = re.compile(r"^## System (\d+)\b", re.M)
_PACKET_MEAS_RE = re.compile(r"^### m\.([^\s(]+)\s+\(`([^`]+)`", re.M)
_PACKET_FIELD_RE = re.compile(r"^- ([^:]+):\s*`([^`]+)`", re.M)


def stage3_findings_paths(stage3_dir: Path, findings_files: str | list[str] | None = None) -> list[Path]:
    names = findings_files or ["stage3_audit_findings.json"]
    if isinstance(names, str):
        names = [names]
    return [stage3_dir / name for name in names]


def load_stage3_findings(
    stage3_dir: Path,
    findings_files: str | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Load one or more Stage 3a audit findings JSON files and return combined slice list."""
    candidates = stage3_findings_paths(stage3_dir, findings_files)

    slices: list[dict[str, Any]] = []
    for path in candidates:
        if not path.is_file():
            raise FileNotFoundError(f"Missing Stage 3 findings JSON: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            slices.extend(raw)
        elif isinstance(raw, dict) and isinstance(raw.get("slices"), list):
            slices.extend(raw["slices"])
        else:
            raise ValueError(f"Unsupported Stage 3 findings JSON shape in {path}")
    return slices


def _parse_audit_packet_fallback(packet_path: Path) -> dict[str, Any]:
    """Extract crops and Staff DSL from a stage3_audit_packet_*.md when Stage 2 bundles are absent."""
    text = packet_path.read_text(encoding="utf-8")
    sys_parts = re.split(r"(?=^## System \d+\b)", text, flags=re.M)
    by_mid: dict[str, dict[str, Any]] = {}
    by_mn: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []

    for part in sys_parts[1:]:
        sm = _PACKET_SYS_RE.match(part)
        if not sm:
            continue
        sys_no = int(sm.group(1))
        m_parts = re.split(r"(?=^### m\.)", part, flags=re.M)
        sys_hdr = m_parts[0]
        sys_fields = dict(_PACKET_FIELD_RE.findall(sys_hdr))
        facs_sys = sys_fields.get("BSB Facsimile System PNG")
        vrv_sys = sys_fields.get("Stage-2 Verovio System PNG")
        incoming = sys_fields.get("Incoming State")
        for mp in m_parts[1:]:
            mm = _PACKET_MEAS_RE.match(mp)
            if not mm:
                continue
            mn, mid = mm.group(1), mm.group(2)
            m_fields = dict(_PACKET_FIELD_RE.findall(mp))
            staff_dsl = {}
            for k, v in m_fields.items():
                if k.startswith("Staff ") and k.endswith(" DSL"):
                    st_n = k.removeprefix("Staff ").removesuffix(" DSL").strip()
                    staff_dsl[st_n] = [s.strip() for s in v.split(" // ")]
            rec = {
                "system": sys_no,
                "measure_id": mid,
                "measure_n": mn,
                "facs_system_png": facs_sys,
                "verovio_system_png": vrv_sys,
                "facs_measure_png": m_fields.get("Zoomed BSB PNG"),
                "verovio_measure_png": m_fields.get("Zoomed Stage-2 Verovio PNG"),
                "dsl_with_ids": staff_dsl,
                "incoming_state": json.loads(incoming) if incoming else {},
                "meter": {},
                "clefs_entering": {},
                "right_barline": None,
                "kritische_bemerkungen": [],
            }
            by_mid[mid] = rec
            by_mn[mn] = rec
            ordered.append(rec)

    return {"by_mid": by_mid, "by_mn": by_mn, "ordered": ordered}


def load_stage2_bundle_index(
    stage2_dir: Path | None,
    stage3_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Index final Stage 2 bundles (with Stage 3 packet fallback) by stem -> measure maps."""
    index: dict[str, dict[str, Any]] = {}

    if stage2_dir is not None and stage2_dir.is_dir():
        for rep_path in sorted(stage2_dir.glob("*_stage2_report.json")):
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
            stem = rep.get("unit_id") or rep.get("bsb_stem") or rep_path.name.removesuffix("_stage2_report.json")
            bundles_path_raw = (rep.get("final_summary") or {}).get("bundles_json")
            bundles_path = Path(bundles_path_raw) if bundles_path_raw else None
            if bundles_path is None or not bundles_path.is_file():
                # Try relative to stage2_dir by basename
                if bundles_path is not None:
                    alt = stage2_dir / bundles_path.name
                    bundles_path = alt if alt.is_file() else None
            if bundles_path is None or not bundles_path.is_file():
                continue

            bundles = json.loads(bundles_path.read_text(encoding="utf-8"))
            by_mid: dict[str, dict[str, Any]] = {}
            by_mn: dict[str, dict[str, Any]] = {}
            ordered: list[dict[str, Any]] = []
            for b in bundles:
                sys_no = int(b["system"])
                sys_crops = b.get("crops") or {}
                for m in b.get("measures", []):
                    mc = m.get("crops") or {}
                    rec = {
                        "system": sys_no,
                        "measure_id": str(m["measure_id"]),
                        "measure_n": str(m["measure_n"]),
                        "facs_system_png": sys_crops.get("facs_system_png"),
                        "verovio_system_png": sys_crops.get("verovio_system_png"),
                        "facs_measure_png": mc.get("facs_measure_png"),
                        "verovio_measure_png": mc.get("verovio_measure_png"),
                        "dsl_with_ids": m.get("dsl_with_ids") or m.get("dsl") or {},
                        "incoming_state": b.get("incoming_state") or {},
                        "meter": m.get("meter") or {},
                        "clefs_entering": m.get("clefs_entering") or {},
                        "right_barline": m.get("right_barline"),
                        "kritische_bemerkungen": b.get("kritische_bemerkungen") or [],
                    }
                    by_mid[rec["measure_id"]] = rec
                    by_mn[rec["measure_n"]] = rec
                    ordered.append(rec)

            entry = {"by_mid": by_mid, "by_mn": by_mn, "ordered": ordered, "stage2_mei": rep.get("final_mei")}
            index[stem] = entry
            if rep.get("bsb_stem") and rep["bsb_stem"] not in index:
                index[rep["bsb_stem"]] = entry

    if stage3_dir is not None and stage3_dir.is_dir():
        for pkt in sorted(stage3_dir.glob("stage3_audit_packet_*.md")):
            suffix = pkt.stem.removeprefix("stage3_audit_packet_")
            stem = f"bsb00023110_{suffix}" if suffix.isdigit() else suffix
            if stem not in index:
                index[stem] = _parse_audit_packet_fallback(pkt)

    return index


def build_adjudication_batches(
    audit_slices: list[dict[str, Any]],
    bundle_index: dict[str, dict[str, Any]],
    *,
    batch_size: int = 8,
    include_minor: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Group Stage 3a findings by (stem, measure_id), enrich with crops/DSL, and chunk into batches.

    Returns ``(batches, total_input_findings)``.
    """
    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    stem_order: list[str] = []
    total_findings = 0

    for sl in audit_slices:
        stem = str(sl.get("bsb_stem") or sl.get("unit_id") or "")
        printed_page = sl.get("page")
        for f in sl.get("findings", []):
            if not include_minor and f.get("severity") == "minor":
                continue
            total_findings += 1
            if stem not in grouped:
                grouped[stem] = {}
                stem_order.append(stem)
            mid = str(f.get("measure_id") or "")
            mn = str(f.get("measure_n") or "")
            gkey = mid or f"n:{mn}"
            if gkey not in grouped[stem]:
                stem_idx = bundle_index.get(stem) or {}
                meta = (stem_idx.get("by_mid") or {}).get(mid) or (stem_idx.get("by_mn") or {}).get(mn) or {}
                grouped[stem][gkey] = {
                    "stem": stem,
                    "printed_page": printed_page,
                    "system": int(f.get("system") or meta.get("system") or 0),
                    "measure_id": mid or meta.get("measure_id", ""),
                    "measure_n": mn or meta.get("measure_n", ""),
                    "facs_system_png": meta.get("facs_system_png"),
                    "verovio_system_png": meta.get("verovio_system_png"),
                    "facs_measure_png": meta.get("facs_measure_png"),
                    "verovio_measure_png": meta.get("verovio_measure_png"),
                    "dsl_with_ids": meta.get("dsl_with_ids") or {},
                    "incoming_state": meta.get("incoming_state") or {},
                    "meter": meta.get("meter") or {},
                    "clefs_entering": meta.get("clefs_entering") or {},
                    "right_barline": meta.get("right_barline"),
                    "kritische_bemerkungen": meta.get("kritische_bemerkungen") or [],
                    "neighbor_crops": [],
                    "findings": [],
                }
            grouped[stem][gkey]["findings"].append(f)

    # Attach prev/next zoomed crops for measures that have tie findings so cross-bar ties verify cleanly.
    for stem in stem_order:
        stem_idx = bundle_index.get(stem) or {}
        ordered = stem_idx.get("ordered") or []
        pos_by_mid = {rec["measure_id"]: idx for idx, rec in enumerate(ordered)}
        for item in grouped[stem].values():
            if any(f.get("category") == "tie" for f in item["findings"]):
                pos = pos_by_mid.get(item["measure_id"])
                if pos is not None:
                    neighbors = []
                    for rel_label, npos in (("prev", pos - 1), ("next", pos + 1)):
                        if 0 <= npos < len(ordered):
                            nb = ordered[npos]
                            neighbors.append({
                                "relation": rel_label,
                                "measure_n": nb["measure_n"],
                                "measure_id": nb["measure_id"],
                                "facs_measure_png": nb.get("facs_measure_png"),
                                "verovio_measure_png": nb.get("verovio_measure_png"),
                            })
                    item["neighbor_crops"] = neighbors

    batches: list[dict[str, Any]] = []
    chunk_size = max(1, int(batch_size))
    for stem in stem_order:
        items = list(grouped[stem].values())
        items.sort(key=lambda x: (x["system"], int(x["measure_n"]) if str(x["measure_n"]).isdigit() else 999999))
        for part_idx in range(0, len(items), chunk_size):
            chunk = items[part_idx:part_idx + chunk_size]
            suffix = f"_b{part_idx // chunk_size + 1}" if len(items) > chunk_size else ""
            batches.append({
                "batch_id": f"{stem}{suffix}",
                "stem": stem,
                "printed_page": chunk[0].get("printed_page"),
                "measures": chunk,
            })

    return batches, total_findings


def build_adjudication_prompt(batch: dict[str, Any], work_context: str) -> str:
    """Format one isolated adjudication batch prompt with all zoomed crop paths and DSL digests."""
    lines = [
        f"WORK CONTEXT: {work_context}",
        f"Adjudicate batch `{batch['batch_id']}` ({batch['stem']}, printed p. {batch.get('printed_page')}, "
        f"{len(batch['measures'])} measure(s)).",
        "",
        "Inspect EVERY zoomed BSB facsimile PNG and Stage-2 Verovio PNG listed below via `read_file`, "
        "verify each candidate Stage 3a finding against the 1892 BSB print, and return strict JSON via `finish`.",
        "",
    ]
    for item in batch["measures"]:
        lines.append(
            f"## m.{item['measure_n']} (`{item['measure_id']}`, System {item['system']}, "
            f"{len(item['findings'])} candidate finding(s))"
        )
        lines.append(f"- Zoomed BSB PNG: `{item.get('facs_measure_png')}`")
        lines.append(f"- Zoomed Stage-2 Verovio PNG: `{item.get('verovio_measure_png')}`")
        lines.append(f"- BSB System PNG: `{item.get('facs_system_png')}`")
        lines.append(f"- Stage-2 Verovio System PNG: `{item.get('verovio_system_png')}`")
        if item.get("neighbor_crops"):
            lines.append(f"- Neighbor tie crops: `{json.dumps(item['neighbor_crops'], ensure_ascii=False)}`")
        lines.append(f"- Meter: `{json.dumps(item.get('meter', {}), ensure_ascii=False)}` | "
                     f"Clefs entering: `{json.dumps(item.get('clefs_entering', {}), ensure_ascii=False)}` | "
                     f"Right barline: `{item.get('right_barline')}`")
        lines.append(f"- Incoming state: `{json.dumps(item.get('incoming_state', {}), ensure_ascii=False)}`")
        if item.get("kritische_bemerkungen"):
            lines.append(f"- Kritische Bemerkungen: `{json.dumps(item['kritische_bemerkungen'], ensure_ascii=False)}`")
        lines.append(f"- Current Stage-2 DSL with IDs: `{json.dumps(item.get('dsl_with_ids', {}), ensure_ascii=False)}`")
        lines.append("- Stage 3a candidate findings:")
        for idx, f in enumerate(item["findings"], start=1):
            lines.append(f"  {idx}. {json.dumps(f, ensure_ascii=False)}")
        lines.append("")
    return "\n".join(lines)


def aggregate_adjudications(
    batch_results: list[dict[str, Any]],
    *,
    batches: list[dict[str, Any]],
    total_input_findings: int,
    stage3_dir: Path,
    out_filename: str = "stage3_adjudications.json",
    root: Path = REPO_ROOT,
    findings_paths: list[Path] | None = None,
    model: str | None = None,
    prompt_sha256: str | None = None,
) -> dict[str, Any]:
    """Persist full adjudications + ready-to-apply patch plan and return a compact coordinator summary."""
    receipt_path = stage3_dir / "stage3b_adjudication_receipt.json"
    receipt_path.unlink(missing_ok=True)
    meta_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    for b in batches:
        for m in b["measures"]:
            meta_lookup[(b["stem"], m["measure_id"])] = m

    counts_by_verdict = {
        "confirmed": 0,
        "false_positive": 0,
        "editorial_note": 0,
        "needs_coordinator_review": 0,
    }
    ops_by_unit: dict[str, list[dict[str, Any]]] = {}
    compact_decisions: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []

    for res in batch_results:
        stem = str(res["stem"])
        for dec in res.get("decisions", []):
            verdict = dec["verdict"]
            counts_by_verdict[verdict] = counts_by_verdict.get(verdict, 0) + 1
            ops = [op for op in dec.get("ops", []) if isinstance(op, dict) and op.get("op")]
            if verdict == "confirmed" and ops:
                ops_by_unit.setdefault(stem, []).extend(ops)
            compact_decisions.append({
                "stem": stem,
                "system": dec["system"],
                "measure_n": dec["measure_n"],
                "measure_id": dec["measure_id"],
                "verdict": verdict,
                "confidence": dec["confidence"],
                "op_count": len(ops) if verdict == "confirmed" else 0,
                "evidence": dec["evidence"],
            })
            if verdict == "needs_coordinator_review" or (verdict == "confirmed" and dec["confidence"] == "low"):
                m_meta = meta_lookup.get((stem, dec["measure_id"]), {})
                escalations.append({
                    "stem": stem,
                    "system": dec["system"],
                    "measure_n": dec["measure_n"],
                    "measure_id": dec["measure_id"],
                    "verdict": verdict,
                    "confidence": dec["confidence"],
                    "evidence": dec["evidence"],
                    "facs_measure_png": m_meta.get("facs_measure_png"),
                    "verovio_measure_png": m_meta.get("verovio_measure_png"),
                })

    stage3_dir.mkdir(parents=True, exist_ok=True)
    adjudications_path = stage3_dir / out_filename
    atomic_write_json(adjudications_path, batch_results)

    per_unit_ops_files: dict[str, str] = {}
    for stem, ops in sorted(ops_by_unit.items()):
        unit_ops_path = stage3_dir / f"stage3_ops_{stem}.json"
        atomic_write_json(unit_ops_path, {"stem": stem, "ops": ops})
        per_unit_ops_files[stem] = str(unit_ops_path)

    patch_plan = {
        "adjudications_json": str(adjudications_path),
        "total_input_findings": total_input_findings,
        "measure_groups_adjudicated": len(compact_decisions),
        "counts_by_verdict": counts_by_verdict,
        "ops_by_unit": ops_by_unit,
        "per_unit_ops_files": per_unit_ops_files,
        "escalations": escalations,
    }
    patch_plan_path = stage3_dir / "stage3_patch_plan.json"
    atomic_write_json(patch_plan_path, patch_plan)
    receipt = build_stage3b_receipt(
        root=root,
        artifacts={
            "adjudications": adjudications_path, "patch_plan": patch_plan_path,
            **{f"ops_{stem}": Path(path) for stem, path in per_unit_ops_files.items()},
            **{f"findings_{i}": path for i, path in enumerate(findings_paths or [], start=1)},
        },
        context={"model": model, "prompt_sha256": prompt_sha256,
                 "schema_sha256": sha256_json(ADJUDICATION_SCHEMA),
                 "ops_sha256": sha256_json(ops_by_unit)},
    )
    write_receipt(receipt_path, receipt)

    return {
        "adjudications_json": str(adjudications_path),
        "patch_plan_json": str(patch_plan_path),
        "total_input_findings": total_input_findings,
        "measure_groups_adjudicated": len(compact_decisions),
        "counts_by_verdict": counts_by_verdict,
        "confirmed_ops_by_unit": {k: len(v) for k, v in sorted(ops_by_unit.items())},
        "per_unit_ops_files": per_unit_ops_files,
        "escalations": escalations,
        "decisions": compact_decisions,
    }
