"""Pure-stdlib helpers for isolated Stage 3b zoomed-PNG visual adjudication.

Keeps zoomed BSB/Verovio PNG inspection inside read-only adjudication subagents so
the coordinator receives only compact text verdicts and ready-to-apply patch ops.
Strictly stdlib-only so both Antigravity `run_workflow` (system python3) and pytest
(.venv/bin/python) can import and test this module directly.
"""
from __future__ import annotations

import hashlib
import json
import re
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable

from ai_editorial_loop.dsl import DSLSyntaxError, compile_layer_dsl, compile_measure_dsl
from ai_editorial_loop.op_registry import (
    KNOWN_PATCH_OPS,
    OpValidationError,
    build_ops_workflow_schema,
    render_ops_prompt_reference,
    validate_ops,
)
from edition_pipeline.fingerprints import sha256_file, sha256_json
from edition_pipeline.receipts import (
    REPO_ROOT,
    ReceiptVerificationError,
    atomic_write_json,
    build_stage3b_receipt,
    verify_stage3a_receipt,
    write_receipt,
)
from edition_pipeline.work_spec import validate_cross_page_ties

from edition_pipeline.edition_config import edition_root_for, load_edition_config

_EDITION = load_edition_config().edition

VALID_BARLINES = {
    "single", "dbl", "end", "rptstart", "rptend", "rptboth", "invis", "dashed", "dotted", None, "",
}
VALID_METCON = {"true", "false", None, ""}
# Derived from the typed operation registry (includes update_editorial_annot and Track C2 ops).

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
                    "ops": build_ops_workflow_schema(stage="stage3b"),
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

ADJUDICATOR_INSTRUCTIONS = """You are an independent Stage 3b musicological adjudicator for @COMPOSER@'s @TITLE@ (@SOURCE@).

ROLE & ISOLATION:
- You are READ-ONLY. Never modify any file on disk and never run shell commands.
- Your job is to visually verify every candidate Stage 3a finding against the native-resolution zoomed BSB facsimile PNG and Stage-2 Verovio PNG via `read_file`, then return a strict JSON adjudication via `finish`.
- Stage 3a auditors occasionally emit false positives (e.g., misreading a ledger line, confusing C3/F4/C1 clefs, flagging a printed cautionary accidental, or flagging an intentional editorial convention). NEVER accept a finding on trust — inspect the zoomed BSB crop pixel-by-pixel!

DECISION RULES:
1. For EVERY measure in your batch, call `read_file` on its zoomed `facs_measure_png` AND `verovio_measure_png` (plus `facs_system_png` and any listed `neighbor_crops` for tie/clef/cross-bar findings).
2. Choose one `verdict` per measure:
   - `"confirmed"`: The BSB facsimile unequivocally proves Stage 2 MEI has a real discrepancy. Emit exact, complete, ready-to-apply `ops` matching the typed patch-ops schema, including `add_cross_page_tie` for page-boundary ties.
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

""".replace("@COMPOSER@", _EDITION.composer).replace("@TITLE@", _EDITION.title).replace("@SOURCE@", _EDITION.source_label) + render_ops_prompt_reference(stage="stage3b") + """
"""

BLIND_ADJUDICATION_SCHEMA: dict[str, Any] = {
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
                    "staff_line_or_space": {"type": "string"},
                    "pitch_reading": {"type": "string"},
                    "chosen_reading": {
                        "type": "string",
                        "enum": ["A", "B", "custom", "editorial_note", "needs_coordinator_review"],
                    },
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "evidence": {"type": "string"},
                    "layer_duration_check": {"type": "string"},
                    "custom_staff_dsl": {"type": ["object", "null"]},
                    "custom_right_barline": {"type": ["string", "null"]},
                    "custom_left_barline": {"type": ["string", "null"]},
                    "custom_metcon": {"type": ["string", "null"]},
                },
                "required": [
                    "measure_id",
                    "measure_n",
                    "system",
                    "staff_line_or_space",
                    "pitch_reading",
                    "chosen_reading",
                    "confidence",
                    "evidence",
                    "layer_duration_check",
                    "custom_staff_dsl",
                ],
            },
        },
        "batch_notes": {"type": "string"},
    },
    "required": ["batch_id", "stem", "decisions", "batch_notes"],
}

BLIND_ADJUDICATOR_INSTRUCTIONS = """You are an independent Stage 3b musicological adjudicator for @COMPOSER@'s @TITLE@ (@SOURCE@).

ROLE & ISOLATION:
- You are READ-ONLY. Never modify any file on disk and never run shell commands.
- Inspect ONLY the BSB facsimile crops listed in the prompt. Two unlabelled readings are provided; xml:ids are omitted.
- Two unlabelled canonical readings (Reading A and Reading B) are provided. You do not know which source produced which reading.

DECISION RULES:
1. For EVERY measure, `read_file` the zoomed `facs_measure_png` and `facs_system_png` (plus facsimile neighbor crops when listed).
2. FIRST record `staff_line_or_space` for the disputed landmark, THEN `pitch_reading`.
3. Choose `chosen_reading`:
   - `"A"` or `"B"` if that reading matches the 1892 BSB print.
   - `"custom"` if neither reading is faithful; supply `custom_staff_dsl` compiled as Voice DSL.
   - `"editorial_note"` only for non-pitch printed quirks that need an annotation rather than a notation change.
   - `"needs_coordinator_review"` if the ink is illegible or the decision is structural.
4. `editorial_note` is forbidden for pitch, octave, or accidental disputes.
5. Verify layer duration arithmetic in `layer_duration_check` before choosing a replacement reading.
6. Keep `evidence` concise (1–3 sentences citing the zoomed BSB crop).
""".replace("@COMPOSER@", _EDITION.composer).replace("@TITLE@", _EDITION.title).replace("@SOURCE@", _EDITION.source_label)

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


def infer_stage3b_mode(
    stage3_dir: Path,
    findings_paths: list[Path] | None = None,
    explicit_mode: str | None = None,
    root: Path = REPO_ROOT,
) -> str:
    """Resolve Stage 3b mode from the caller, findings documents, or a verified Stage 3a receipt."""
    if explicit_mode in {"anchored", "blind_comparison"}:
        return explicit_mode
    if explicit_mode == "blind":
        return "blind_comparison"
    for path in findings_paths or []:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            mode = raw.get("mode")
            if mode in {"blind_comparison", "blind"}:
                return "blind_comparison"
            if mode == "anchored":
                return "anchored"
    receipt_path = Path(stage3_dir) / "stage3a_audit_receipt.json"
    if receipt_path.is_file():
        try:
            receipt = verify_stage3a_receipt(receipt_path, root=root)
        except ReceiptVerificationError:
            receipt = None
        if isinstance(receipt, dict) and receipt.get("mode") == "blind":
            return "blind_comparison"
    return "anchored"


def select_stage3_findings_json(
    stage3_dir: Path,
    *,
    mode: str | None = None,
    findings_json: str | None = None,
    root: Path = REPO_ROOT,
) -> str:
    """Choose the Stage 3b findings file from explicit mode and a verified Stage 3a receipt."""
    if findings_json is not None:
        return str(findings_json)

    receipt_path = stage3_dir / "stage3a_audit_receipt.json"
    receipt = None
    if receipt_path.is_file():
        try:
            receipt = verify_stage3a_receipt(receipt_path, root=root)
        except ReceiptVerificationError as exc:
            raise ValueError(f"Stage 3a receipt failed verification: {exc}") from exc

    comparison = stage3_dir / "stage3_comparison_findings.json"
    readings = stage3_dir / "stage3_blind_readings.json"
    anchored = stage3_dir / "stage3_audit_findings.json"

    def _receipt_findings_name() -> str | None:
        artifacts = (receipt or {}).get("artifacts") or {}
        findings_art = artifacts.get("findings")
        if isinstance(findings_art, dict) and findings_art.get("path"):
            return Path(str(findings_art["path"])).name
        return None

    def _fail_if_stale_blind_comparison() -> None:
        if not receipt or receipt.get("mode") != "blind":
            return
        artifacts = receipt.get("artifacts") or {}
        if not comparison.is_file():
            if "findings" not in artifacts:
                raise ValueError(
                    "Verified blind Stage 3a receipt has readings but no comparison findings; "
                    "refusing to adjudicate a stale or missing comparison file"
                )
            return
        if readings.is_file() and comparison.stat().st_mtime_ns < readings.stat().st_mtime_ns:
            raise ValueError(
                "stage3_comparison_findings.json is older than stage3_blind_readings.json; "
                "refusing to adjudicate a stale comparison file"
            )

    if mode == "anchored":
        return "stage3_audit_findings.json"
    if mode == "blind_comparison":
        _fail_if_stale_blind_comparison()
        return "stage3_comparison_findings.json"

    if receipt is not None:
        receipt_mode = receipt.get("mode")
        if receipt_mode == "blind":
            _fail_if_stale_blind_comparison()
            return _receipt_findings_name() or "stage3_comparison_findings.json"
        if receipt_mode == "anchored":
            return _receipt_findings_name() or "stage3_audit_findings.json"

    if comparison.is_file():
        return "stage3_comparison_findings.json"
    return "stage3_audit_findings.json"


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
    *,
    allow_packet_fallback: bool = False,
) -> dict[str, dict[str, Any]]:
    """Index final Stage 2 bundles by stem -> measure maps.

    Regex parsing of Stage 3 audit packets is disabled unless ``allow_packet_fallback=True``.
    """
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

            mei_candidates = []
            final_mei = rep.get("final_mei")
            if final_mei:
                mei_candidates.append(Path(final_mei))
                mei_candidates.append(stage2_dir / Path(str(final_mei)).name)
            mei_candidates.append(stage2_dir / f"{stem}_stage2.mei")
            mei_path = next((p for p in mei_candidates if p.is_file()), None)
            if mei_path is not None:
                try:
                    from compare_readings import index_page_non_dsl_controls
                    import xml.etree.ElementTree as ET
                    controls_by_mid = index_page_non_dsl_controls(ET.parse(mei_path).getroot())
                except (OSError, ValueError):
                    controls_by_mid = {}
                for rec in ordered:
                    ctrls = list(controls_by_mid.get(rec["measure_id"]) or [])
                    rec["stage2_non_dsl_controls"] = ctrls
                    rec["stage2_has_non_dsl_controls"] = bool(ctrls)

            entry = {"by_mid": by_mid, "by_mn": by_mn, "ordered": ordered, "stage2_mei": str(mei_path) if mei_path else rep.get("final_mei")}
            index[stem] = entry
            if rep.get("bsb_stem") and rep["bsb_stem"] not in index:
                index[rep["bsb_stem"]] = entry

    if allow_packet_fallback and stage3_dir is not None and stage3_dir.is_dir():
        cfg = load_edition_config(edition_root_for(stage3_dir))
        for pkt in sorted(stage3_dir.glob("stage3_audit_packet_*.md")):
            suffix = pkt.stem.removeprefix("stage3_audit_packet_")
            stem = cfg.page_stem(int(suffix)) if suffix.isdigit() else suffix
            if stem not in index:
                index[stem] = _parse_audit_packet_fallback(pkt)

    return index


def _meter_quarters(meter: dict[str, Any] | None) -> Fraction | None:
    if not meter:
        return None
    try:
        count = sum(int(part) for part in str(meter.get("count") or "").split("+") if part)
        unit = int(meter.get("unit") or 0)
    except (TypeError, ValueError):
        return None
    if count <= 0 or unit <= 0:
        return None
    if meter.get("sym") == "cut" and (count, unit) == (2, 2):
        count = 4
    return Fraction(4 * count, unit)


def _findings_are_blind(audit_slices: list[dict[str, Any]], mode: str | None) -> bool:
    if mode == "blind_comparison":
        return True
    if mode == "anchored":
        return False
    for sl in audit_slices:
        for finding in sl.get("findings") or []:
            if finding.get("stage2_reading") is not None or finding.get("stage3a_reading") is not None:
                return True
    return False


def _blind_ab_key(seed: str, stem: str, measure_id: str) -> dict[str, str]:
    bit = hashlib.sha256(f"{seed}:{stem}:{measure_id}".encode("utf-8")).digest()[0] & 1
    if bit == 0:
        return {"A": "stage2", "B": "stage3a"}
    return {"A": "stage3a", "B": "stage2"}


def _resolve_bundle_meta(
    bundle_index: dict[str, dict[str, Any]],
    stem: str,
    mid: str,
    mn: str,
    *,
    strict_bundles: bool,
) -> dict[str, Any]:
    if stem not in bundle_index:
        if strict_bundles:
            raise KeyError(f"Stage 2 bundle index has no stem {stem!r}")
        return {}
    stem_idx = bundle_index.get(stem) or {}
    mid_s = str(mid or "")
    if mid_s:
        meta = (stem_idx.get("by_mid") or {}).get(mid_s) or {}
    else:
        meta = (stem_idx.get("by_mn") or {}).get(mn) or {}
    if strict_bundles and not meta:
        raise KeyError(f"Stage 2 bundle index cannot resolve {stem!r} measure {mid_s or mn!r}")
    if strict_bundles and not (isinstance(meta.get("facs_measure_png"), str) and meta.get("facs_measure_png")):
        raise ValueError(f"Stage 2 bundle for {stem!r} measure {mid_s or mn!r} is missing facs_measure_png")
    return meta


def build_adjudication_batches(
    audit_slices: list[dict[str, Any]],
    bundle_index: dict[str, dict[str, Any]],
    *,
    batch_size: int = 8,
    include_minor: bool = True,
    seed: str = "stage3b-default",
    mode: str | None = None,
    strict_bundles: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Group Stage 3a findings by (stem, measure_id), enrich with crops/DSL, and chunk into batches.

    Returns ``(batches, total_input_findings)``.
    """
    blind = _findings_are_blind(audit_slices, mode)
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
            meta = _resolve_bundle_meta(bundle_index, stem, mid, mn, strict_bundles=strict_bundles)
            if gkey not in grouped[stem]:
                incoming = meta.get("incoming_state") or {}
                item = {
                    "stem": stem,
                    "printed_page": printed_page,
                    "system": int(f.get("system") or meta.get("system") or 0),
                    "measure_id": mid or meta.get("measure_id", ""),
                    "measure_n": mn or meta.get("measure_n", ""),
                    "facs_system_png": meta.get("facs_system_png"),
                    "verovio_system_png": None if blind else meta.get("verovio_system_png"),
                    "facs_measure_png": meta.get("facs_measure_png"),
                    "verovio_measure_png": None if blind else meta.get("verovio_measure_png"),
                    "dsl_with_ids": {} if blind else (meta.get("dsl_with_ids") or {}),
                    "incoming_state": (
                        {k: incoming[k] for k in ("clefs", "key_sig", "meter") if k in incoming}
                        if blind else incoming
                    ),
                    "meter": meta.get("meter") or incoming.get("meter") or {},
                    "clefs_entering": meta.get("clefs_entering") or incoming.get("clefs") or {},
                    "key_sig": incoming.get("key_sig"),
                    "right_barline": meta.get("right_barline"),
                    "kritische_bemerkungen": meta.get("kritische_bemerkungen") or [],
                    "neighbor_crops": [],
                    "findings": [],
                    "stage2_reading": f.get("stage2_reading"),
                    "stage3a_reading": f.get("stage3a_reading"),
                    "stage2_executable_reading": f.get("stage2_executable_reading"),
                    "stage3a_executable_reading": f.get("stage3a_executable_reading"),
                    "dispute_categories": list(f.get("dispute_categories") or []),
                    "stage2_has_non_dsl_controls": bool(
                        f.get("stage2_has_non_dsl_controls") or meta.get("stage2_has_non_dsl_controls")
                    ),
                    "stage2_non_dsl_controls": list(
                        f.get("stage2_non_dsl_controls") or meta.get("stage2_non_dsl_controls") or []
                    ),
                    "mode": "blind_comparison" if blind else "anchored",
                }
                if blind:
                    item["blind_key"] = _blind_ab_key(seed, stem, item["measure_id"])
                    key = item["blind_key"]
                    item["reading_A"] = f.get("stage2_reading") if key["A"] == "stage2" else f.get("stage3a_reading")
                    item["reading_B"] = f.get("stage2_reading") if key["B"] == "stage2" else f.get("stage3a_reading")
                grouped[stem][gkey] = item
            grouped[stem][gkey]["findings"].append(f)
            if f.get("dispute_categories"):
                grouped[stem][gkey]["dispute_categories"] = sorted(set(
                    list(grouped[stem][gkey].get("dispute_categories") or []) + list(f.get("dispute_categories") or [])
                ))
            if f.get("stage2_has_non_dsl_controls") or meta.get("stage2_has_non_dsl_controls"):
                grouped[stem][gkey]["stage2_has_non_dsl_controls"] = True
                grouped[stem][gkey]["stage2_non_dsl_controls"] = list(
                    f.get("stage2_non_dsl_controls") or meta.get("stage2_non_dsl_controls") or []
                )

    for stem in stem_order:
        stem_idx = bundle_index.get(stem) or {}
        ordered = stem_idx.get("ordered") or []
        pos_by_mid = {rec["measure_id"]: idx for idx, rec in enumerate(ordered)}
        for item in grouped[stem].values():
            cats = {f.get("category") for f in item["findings"]}
            cats.update(item.get("dispute_categories") or [])
            if "tie" in cats:
                pos = pos_by_mid.get(item["measure_id"])
                if pos is not None:
                    neighbors = []
                    for rel_label, npos in (("prev", pos - 1), ("next", pos + 1)):
                        if 0 <= npos < len(ordered):
                            nb = ordered[npos]
                            rec = {
                                "relation": rel_label,
                                "measure_n": nb["measure_n"],
                                "measure_id": nb["measure_id"],
                                "facs_measure_png": nb.get("facs_measure_png"),
                            }
                            if not blind:
                                rec["verovio_measure_png"] = nb.get("verovio_measure_png")
                            neighbors.append(rec)
                    item["neighbor_crops"] = neighbors
            if not blind:
                ordered_ids = [rec.get("measure_id") for rec in ordered]
                is_first = bool(ordered_ids) and item.get("measure_id") == ordered_ids[0]
                is_last = bool(ordered_ids) and item.get("measure_id") == ordered_ids[-1]
                if is_first or is_last:
                    edges = []
                    if is_first:
                        prev_edge = _adjacent_page_edge(
                            stem, bundle_index, edge="last", direction="prev",
                        )
                        if prev_edge:
                            edges.append(prev_edge)
                    if is_last:
                        next_edge = _adjacent_page_edge(
                            stem, bundle_index, edge="first", direction="next",
                        )
                        if next_edge:
                            edges.append(next_edge)
                    if edges:
                        if blind:
                            for edge_rec in edges:
                                edge_rec.pop("verovio_measure_png", None)
                        item["adjacent_page_edge"] = edges if len(edges) > 1 or (is_first and is_last) else edges[0]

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
                "mode": "blind_comparison" if blind else "anchored",
                "measures": chunk,
            })

    return batches, total_findings


def build_adjudication_prompt(batch: dict[str, Any], work_context: str) -> str:
    """Format one isolated adjudication batch prompt with all zoomed crop paths and DSL digests."""
    blind = batch.get("mode") == "blind_comparison" or any(
        m.get("mode") == "blind_comparison" or m.get("reading_A") is not None for m in batch.get("measures") or []
    )
    if blind:
        lines = [
            f"WORK CONTEXT: {work_context}",
            f"Adjudicate batch `{batch['batch_id']}` ({batch['stem']}, printed p. {batch.get('printed_page')}, "
            f"{len(batch['measures'])} measure(s)).",
            "",
            "Inspect EVERY zoomed BSB facsimile PNG listed below via read_file. "
            "Compare unlabelled Reading A vs Reading B against the 1892 BSB print, "
            "and return strict JSON via finish.",
            "",
        ]
        for item in batch["measures"]:
            cats = item.get("dispute_categories") or sorted({
                str(f.get("category") or "") for f in item.get("findings") or [] if f.get("category")
            })
            lines.append(
                f"## m.{item['measure_n']} (`{item['measure_id']}`, System {item['system']}, "
                f"dispute: {', '.join(cats) or 'unspecified'})"
            )
            lines.append(f"- Zoomed BSB PNG: `{item.get('facs_measure_png')}`")
            lines.append(f"- BSB System PNG: `{item.get('facs_system_png')}`")
            if item.get("neighbor_crops"):
                lines.append(f"- Neighbor facsimile crops: `{json.dumps(item['neighbor_crops'], ensure_ascii=False)}`")
            lines.append(
                f"- Meter: `{json.dumps(item.get('meter', {}), ensure_ascii=False)}` | "
                f"Clefs entering: `{json.dumps(item.get('clefs_entering', {}), ensure_ascii=False)}` | "
                f"Key signature: `{item.get('key_sig')}`"
            )
            if item.get("kritische_bemerkungen"):
                lines.append(f"- Kritische Bemerkungen: `{json.dumps(item['kritische_bemerkungen'], ensure_ascii=False)}`")
            lines.append(f"- Reading A: `{json.dumps(item.get('reading_A'), ensure_ascii=False)}`")
            lines.append(f"- Reading B: `{json.dumps(item.get('reading_B'), ensure_ascii=False)}`")
            lines.append("")
        prompt = "\n".join(lines)
        if "blind_key" in prompt or "stage2_reading" in prompt or "stage3a_reading" in prompt:
            raise RuntimeError("Blind adjudication prompt leaked source labels")
        return prompt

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
        if item.get("adjacent_page_edge"):
            lines.append(f"- Adjacent page edge: `{json.dumps(item['adjacent_page_edge'], ensure_ascii=False)}`")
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


def _pitch_dispute(meta: dict[str, Any], dec: dict[str, Any]) -> bool:
    cats = set(meta.get("dispute_categories") or [])
    for finding in meta.get("findings") or []:
        if finding.get("category"):
            cats.add(finding["category"])
        cats.update(finding.get("dispute_categories") or [])
    return bool(cats & {"pitch", "octave", "accidental"})


def _validate_staff_dsl_replacement(
    staff_dsl: Any,
    *,
    measure_id: str,
    measure_n: str,
    meter: dict[str, Any] | None,
    right: Any = None,
    left: Any = None,
    metcon: Any = None,
) -> bool:
    if not isinstance(staff_dsl, dict) or not staff_dsl:
        return False
    if right not in VALID_BARLINES or left not in VALID_BARLINES:
        return False
    if metcon not in VALID_METCON:
        return False
    for layers in staff_dsl.values():
        if isinstance(layers, list) and not layers:
            return False
        if isinstance(layers, list) and any(not isinstance(item, str) or not item.strip() for item in layers):
            return False
        if not isinstance(layers, (str, list)):
            return False
    try:
        compiled = compile_measure_dsl(
            staff_dsl,
            measure_id=measure_id or "m_custom",
            measure_n=str(measure_n or "0"),
            right=right if right else None,
            left=left if left else None,
            meter_quarters=_meter_quarters(meter),
        )
    except (DSLSyntaxError, ValueError, TypeError, KeyError):
        return False
    if str(metcon or "").lower() != "false":
        meter_q = _meter_quarters(meter)
        if meter_q is not None:
            for dur in compiled.layer_durations.values():
                if dur is not None and dur != meter_q:
                    return False
    return True


def _compile_staff_dsl(staff_dsl: Any, *, measure_id: str, measure_n: str, meter: dict[str, Any] | None,
                       right: str | None = None, left: str | None = None, metcon: str | None = None) -> bool:
    return _validate_staff_dsl_replacement(
        staff_dsl, measure_id=measure_id, measure_n=measure_n, meter=meter,
        right=right, left=left, metcon=metcon,
    )


_STEM_PAGE_RE = re.compile(r"^(.*_)(\d+)$")


def _stem_page_number(stem: str) -> int | None:
    match = _STEM_PAGE_RE.fullmatch(stem)
    return int(match.group(2)) if match else None


def _adjacent_stem(stem: str, delta: int) -> str | None:
    match = _STEM_PAGE_RE.fullmatch(stem)
    if match is None:
        return None
    width = len(match.group(2))
    page = int(match.group(2)) + delta
    if page < 0:
        return None
    return f"{match.group(1)}{page:0{width}d}"


def _discover_work_page_stems(stem: str, bundle_index: dict[str, dict[str, Any]]) -> list[str]:
    stems = {stem, *[str(key) for key in bundle_index]}
    current = bundle_index.get(stem) or {}
    roots: list[Path] = []
    for key in ("stage2_mei", "stage3_mei"):
        raw = current.get(key)
        if raw:
            roots.append(Path(str(raw)).parent)
    for root in roots:
        cfg = load_edition_config(edition_root_for(root))
        for folder in (root, root.parent / "stage2", root.parent / "stage3"):
            if not folder.is_dir():
                continue
            for path in folder.glob("*.mei"):
                page = cfg.parse_page_number(path.name)
                if page is not None:
                    stems.add(cfg.page_stem(page))
    ranked = []
    for candidate in stems:
        page = _stem_page_number(candidate)
        if page is not None:
            ranked.append((page, candidate))
    ranked.sort()
    return [candidate for _page, candidate in ranked]


def _edge_measure_notes(mei_path: Path, *, edge: str) -> dict[str, Any] | None:
    if not mei_path.is_file():
        return None
    try:
        import xml.etree.ElementTree as ET
        root = ET.parse(mei_path).getroot()
    except (OSError, ValueError):
        return None
    mei = "{http://www.music-encoding.org/ns/mei}"
    xml_id = "{http://www.w3.org/XML/1998/namespace}id"
    measures = list(root.iter(f"{mei}measure"))
    if not measures:
        return None
    measure = measures[-1] if edge == "last" else measures[0]
    from edition_pipeline.cross_page_ties import _flatten_layer_events

    notes = []
    for staff in measure.findall(f"{mei}staff"):
        staff_n = staff.get("n") or ""
        events = []
        for layer in staff.findall(f"{mei}layer"):
            timed = _flatten_layer_events(layer)
            if not timed:
                continue
            events.append(timed[-1] if edge == "last" else timed[0])
        for el in events:
            tag = el.tag.rsplit("}", 1)[-1]
            if tag in {"rest", "space", "mRest", "mSpace"}:
                continue
            if tag == "note":
                notes.append({
                    "xml_id": el.get(xml_id, ""),
                    "pname": el.get("pname") or "",
                    "oct": el.get("oct") or "",
                    "staff": el.get("staff") or staff_n,
                    "tag": "note",
                })
            elif tag == "chord":
                notes.append({
                    "xml_id": el.get(xml_id, ""),
                    "staff": el.get("staff") or staff_n,
                    "tag": "chord",
                    "notes": [
                        {
                            "xml_id": note.get(xml_id, ""),
                            "pname": note.get("pname") or "",
                            "oct": note.get("oct") or "",
                            "staff": note.get("staff") or el.get("staff") or staff_n,
                        }
                        for note in el.findall(f"{mei}note")
                    ],
                })
    return {
        "measure_id": measure.get(xml_id, ""),
        "measure_n": measure.get("n", ""),
        "notes": notes,
    }


def _adjacent_page_edge(
    stem: str,
    bundle_index: dict[str, dict[str, Any]],
    *,
    edge: str,
    direction: str,
) -> dict[str, Any] | None:
    ordered_stems = _discover_work_page_stems(stem, bundle_index)
    adj = None
    if stem in ordered_stems:
        idx = ordered_stems.index(stem)
        nidx = idx - 1 if direction == "prev" else idx + 1
        if 0 <= nidx < len(ordered_stems):
            adj = ordered_stems[nidx]
    if not adj:
        adj = _adjacent_stem(stem, -1 if direction == "prev" else 1)
    if not adj:
        return None
    adj_entry = bundle_index.get(adj) or {}
    ordered = adj_entry.get("ordered") or []
    mei_raw = adj_entry.get("stage2_mei")
    current = bundle_index.get(stem) or {}
    if not mei_raw and current.get("stage2_mei"):
        parent = Path(str(current["stage2_mei"])).parent
        for cand in (parent / f"{adj}_stage2.mei", parent / f"{adj}.mei"):
            if cand.is_file():
                mei_raw = str(cand)
                break
        if not adj_entry:
            stage3_guess = parent.parent / "stage3" / f"{adj}_stage3.mei"
            if not mei_raw and stage3_guess.is_file():
                mei_raw = str(stage3_guess)
    payload = _edge_measure_notes(Path(str(mei_raw)), edge=edge) if mei_raw else None
    if payload is None and ordered:
        rec = ordered[-1] if edge == "last" else ordered[0]
        payload = {
            "measure_id": rec.get("measure_id"),
            "measure_n": rec.get("measure_n"),
            "notes": [],
        }
        crop = rec.get("facs_measure_png")
        vrv_crop = rec.get("verovio_measure_png")
    else:
        rec = None
        if ordered:
            rec = ordered[-1] if edge == "last" else ordered[0]
        crop = rec.get("facs_measure_png") if rec else None
        vrv_crop = rec.get("verovio_measure_png") if rec else None
    if payload is None:
        return None
    page = _stem_page_number(adj)
    payload_out = {
        "adjacent_stem": adj,
        "bsb_page": page,
        "relation": direction,
        "edge_measure_id": payload.get("measure_id"),
        "edge_measure_n": payload.get("measure_n"),
        "edge_notes": payload.get("notes") or [],
        "facs_measure_png": crop,
    }
    if vrv_crop:
        payload_out["verovio_measure_png"] = vrv_crop
    return payload_out


def _cross_page_record(op: dict[str, Any]) -> dict[str, Any]:
    rec = {key: value for key, value in op.items() if key != "op" and value is not None}
    rec["startid"] = str(rec.get("startid") or "").removeprefix("#")
    rec["endid"] = str(rec.get("endid") or "").removeprefix("#")
    rec["from_page"] = int(rec["from_page"])
    rec["to_page"] = int(rec["to_page"])
    return rec


def _cross_page_key(rec: dict[str, Any]) -> tuple[int, str, int, str]:
    return (int(rec["from_page"]), str(rec["startid"]), int(rec["to_page"]), str(rec["endid"]))


def _cross_page_attrs(rec: dict[str, Any]) -> tuple[Any, ...]:
    return (rec.get("curvedir"), rec.get("staff"), rec.get("id"), rec.get("from_measure_local"),
            rec.get("to_measure_local"), rec.get("note"))


def _partition_cross_page_ops(ops: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    page_ops: list[dict[str, Any]] = []
    cross_ops: list[dict[str, Any]] = []
    for op in ops:
        if op.get("op") == "add_cross_page_tie":
            cross_ops.append(_cross_page_record(op))
        else:
            page_ops.append(op)
    return page_ops, cross_ops


def _dedupe_cross_page_ties(
    records: list[dict[str, Any]],
    *,
    keep_conflicts: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_key: dict[tuple[int, str, int, str], dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    for rec in records:
        key = _cross_page_key(rec)
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = rec
        elif _cross_page_attrs(prev) != _cross_page_attrs(rec):
            conflicts.append(prev)
            conflicts.append(rec)
        declared = rec.get("id")
        if declared:
            prev_id = by_id.get(str(declared))
            if prev_id is None:
                by_id[str(declared)] = rec
            elif _cross_page_key(prev_id) != key:
                conflicts.append(prev_id)
                conflicts.append(rec)
    conflict_keys = {_cross_page_key(c) for c in conflicts}
    conflict_ids = {str(c.get("id")) for c in conflicts if c.get("id")}
    if keep_conflicts:
        kept = list(records)
    else:
        kept = [
            rec for rec in by_key.values()
            if _cross_page_key(rec) not in conflict_keys and str(rec.get("id") or "") not in conflict_ids
        ]
    kept.sort(key=_cross_page_key)
    return kept, conflicts


def _validate_anchored_ops(
    ops: list[dict[str, Any]],
    *,
    measure_id: str,
    measure_n: str,
    meter: dict[str, Any] | None,
) -> str | None:
    try:
        validate_ops(ops, stage="stage3b")
    except OpValidationError:
        return "unknown_or_invalid_op"
    for op in ops:
        name = op.get("op")
        if name not in KNOWN_PATCH_OPS:
            return "unknown_or_invalid_op"
        if name == "add_cross_page_tie":
            continue
        if "measure_id" in op and op.get("measure_id") not in (None, "") and str(op.get("measure_id")) != str(measure_id):
            return "op_measure_id_mismatch"
        if name == "replace_measure_dsl":
            if not _validate_staff_dsl_replacement(
                op.get("staff_dsl"),
                measure_id=measure_id,
                measure_n=measure_n,
                meter=meter,
                right=op.get("right"),
                left=op.get("left"),
                metcon=op.get("metcon"),
            ):
                return "invalid_replace_measure_dsl"
        elif name == "replace_layer_dsl":
            dsl_text = op.get("dsl")
            if not isinstance(dsl_text, str) or not dsl_text.strip():
                return "invalid_replace_layer_dsl"
            try:
                _layer, _ctrls, _out, _in, dur_q = compile_layer_dsl(
                    dsl_text,
                    measure_id=measure_id or "m_custom",
                    staff_n=str(op.get("staff_n") or "1"),
                    layer_n=str(op.get("layer_n") or "1"),
                    meter_quarters=_meter_quarters(meter),
                )
            except (DSLSyntaxError, ValueError, TypeError, KeyError):
                return "invalid_replace_layer_dsl"
            meter_q = _meter_quarters(meter)
            if meter_q is not None and dur_q is not None and dur_q != meter_q:
                return "invalid_replace_layer_dsl"
        elif name == "set_barline":
            if op.get("right") not in VALID_BARLINES or op.get("left", None) not in VALID_BARLINES:
                if "right" in op and op.get("right") not in VALID_BARLINES:
                    return "invalid_barline"
                if "left" in op and op.get("left") not in VALID_BARLINES:
                    return "invalid_barline"
    return None


def _reading_staff_dsl(reading: Any) -> dict[str, Any] | None:
    if isinstance(reading, dict) and isinstance(reading.get("staff_dsl"), dict):
        return reading["staff_dsl"]
    if isinstance(reading, dict) and reading and all(isinstance(k, str) for k in reading):
        # already a staff_dsl map
        if any(k.isdigit() for k in reading):
            return reading
    return None


def _stage2_attr(meta: dict[str, Any], key: str, fallback_key: str | None = None) -> Any:
    reading = meta.get("stage2_reading") if isinstance(meta.get("stage2_reading"), dict) else {}
    if key in reading:
        return reading.get(key)
    if fallback_key and fallback_key in meta:
        return meta.get(fallback_key)
    return meta.get(key)


def _emit_attr(op: dict[str, Any], key: str, selected: Any, current: Any) -> None:
    if selected != current:
        op[key] = selected
    elif selected not in (None, ""):
        op[key] = selected


def _replace_op(
    measure_id: str,
    staff_dsl: dict[str, Any],
    reading: dict[str, Any] | None,
    dec: dict[str, Any],
    *,
    chosen: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    op: dict[str, Any] = {"op": "replace_measure_dsl", "measure_id": measure_id, "staff_dsl": staff_dsl}
    src = reading or {}
    meta = meta or {}
    if chosen == "custom" or (chosen is None and any(k in dec for k in ("custom_right_barline", "custom_left_barline", "custom_metcon", "custom_staff_dsl"))):
        right = dec["custom_right_barline"] if "custom_right_barline" in dec else src.get("right")
        left = dec["custom_left_barline"] if "custom_left_barline" in dec else src.get("left")
        metcon = dec["custom_metcon"] if "custom_metcon" in dec else src.get("metcon")
    else:
        right = src.get("right")
        left = src.get("left")
        metcon = src.get("metcon")
    _emit_attr(op, "right", right, _stage2_attr(meta, "right", "right_barline"))
    _emit_attr(op, "left", left, _stage2_attr(meta, "left", "left_barline"))
    _emit_attr(op, "metcon", metcon, _stage2_attr(meta, "metcon"))
    return op


def _discover_work_pages(stage3_dir: Path, work_pages: list[int] | None) -> list[int]:
    if work_pages is not None:
        return [int(p) for p in work_pages]
    cfg = load_edition_config(edition_root_for(stage3_dir))
    manifest_path = stage3_dir.parent / "stage0" / "stage0_manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            manifest = None
        if isinstance(manifest, dict) and isinstance(manifest.get("pages"), list):
            ordered: list[int] = []
            for entry in manifest["pages"]:
                if isinstance(entry, int):
                    ordered.append(entry)
                elif isinstance(entry, dict):
                    if isinstance(entry.get("bsb_image_number"), int):
                        ordered.append(int(entry["bsb_image_number"]))
                    elif isinstance(entry.get("page"), int):
                        ordered.append(int(entry["page"]))
                    else:
                        page = cfg.parse_page_number(str(entry.get("bsb_stem") or entry.get("stem") or ""))
                        if page is not None:
                            ordered.append(page)
            if len(ordered) >= 2:
                return ordered
    stage2_dir = stage3_dir.parent / "stage2"
    if stage2_dir.is_dir():
        found: set[int] = set()
        for path in stage2_dir.glob("*_stage2.mei"):
            page = cfg.parse_page_number(path.name)
            if page is not None:
                found.add(page)
        if len(found) >= 2:
            return sorted(found)
    return []


def _replacement_would_drop_controls(ops: list[dict[str, Any]], meta: dict[str, Any]) -> bool:
    rep_ops = [op for op in ops if isinstance(op, dict) and op.get("op") in ("replace_measure_dsl", "replace_layer_dsl")]
    if not rep_ops:
        return False
    controls = meta.get("stage2_non_dsl_controls")
    if isinstance(controls, list) and controls:
        for op in rep_ops:
            name = op.get("op")
            if name == "replace_measure_dsl":
                rebuilt = {str(k) for k in (op.get("staff_dsl") or {})} if isinstance(op.get("staff_dsl"), dict) else set()
                for ctrl in controls:
                    if not isinstance(ctrl, dict):
                        return True
                    if ctrl.get("auto_preserved"):
                        staffs = [s for s in str(ctrl.get("staff") or "").split() if s]
                        if staffs and rebuilt and any(s not in rebuilt for s in staffs):
                            return True
                        continue
                    return True
            elif name == "replace_layer_dsl":
                target_staff = str(op.get("staff_n") or "1")
                target_layer = str(op.get("layer_n") or "1")
                target_key = f"{target_staff}.{target_layer}"
                for ctrl in controls:
                    if not isinstance(ctrl, dict):
                        return True
                    if ctrl.get("auto_preserved"):
                        continue
                    ctrl_layers = ctrl.get("layers")
                    if isinstance(ctrl_layers, list) and ctrl_layers:
                        if target_key in {str(x) for x in ctrl_layers}:
                            return True
                        continue
                    staffs = [s for s in str(ctrl.get("staff") or "").split() if s]
                    if staffs and target_staff not in staffs:
                        continue
                    return True
        return False
    return bool(meta.get("stage2_has_non_dsl_controls"))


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
    audited_stems: list[str] | set[str] | None = None,
    work_pages: list[int] | None = None,
    telemetry_path: Path | None = None,
    finalize_telemetry: Callable[[float], Path] | None = None,
    mode: str | None = None,
    expected_findings_hashes: dict[str, str] | None = None,
    expected_image_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Persist full adjudications + ready-to-apply patch plan and return a compact coordinator summary."""
    import time as _time
    agg_t0 = _time.monotonic()
    receipt_path = stage3_dir / "stage3b_adjudication_receipt.json"
    receipt_path.unlink(missing_ok=True)
    meta_lookup: dict[tuple[str, str], dict[str, Any]] = {}
    requested: list[tuple[str, str]] = []
    scoped_stems: set[str] = set()
    blind_mode = mode == "blind_comparison"
    for b in batches:
        scoped_stems.add(str(b["stem"]))
        if b.get("mode") == "blind_comparison":
            blind_mode = True
        for m in b["measures"]:
            key = (str(b["stem"]), str(m["measure_id"]))
            meta_lookup[key] = m
            requested.append(key)
            if m.get("mode") == "blind_comparison" or m.get("blind_key"):
                blind_mode = True

    seen: dict[tuple[str, str], int] = {}
    for res in batch_results:
        stem = str(res["stem"])
        for dec in res.get("decisions", []):
            key = (stem, str(dec.get("measure_id") or ""))
            seen[key] = seen.get(key, 0) + 1
    requested_set = set(requested)
    missing = [k for k in requested if seen.get(k, 0) == 0]
    duplicate = [k for k, n in seen.items() if n != 1]
    unexpected = [k for k in seen if k not in requested_set]
    if missing or duplicate or unexpected:
        raise ValueError(
            "Stage 3b adjudications failed 1-to-1 reconciliation: "
            f"missing={missing} duplicate={duplicate} unexpected={unexpected}"
        )

    counts_by_verdict = {
        "confirmed": 0,
        "false_positive": 0,
        "editorial_note": 0,
        "needs_coordinator_review": 0,
    }
    counts_by_tier = {"accepted": 0, "proposed": 0, "rejected": 0}
    ops_by_unit: dict[str, list[dict[str, Any]]] = {}
    accepted_cross_page_ties: list[dict[str, Any]] = []
    proposed_cross_page_ties: list[dict[str, Any]] = []
    proposed_ops_by_unit: dict[str, list[dict[str, Any]]] = {}
    rejected_decisions: list[dict[str, Any]] = []
    compact_decisions: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    persisted_batches: list[dict[str, Any]] = []

    for res in batch_results:
        stem = str(res["stem"])
        persisted_decisions: list[dict[str, Any]] = []
        for dec in res.get("decisions", []):
            meta = meta_lookup.get((stem, str(dec.get("measure_id") or "")), {})
            confidence = dec.get("confidence") or "low"
            evidence = dec.get("evidence") or ""
            raw_ops = dec.get("ops", [])
            ops = raw_ops if isinstance(raw_ops, list) else raw_ops
            verdict = dec.get("verdict")
            policy_violation = None
            escalation_reason = None
            chosen = dec.get("chosen_reading")
            resolved_source = None

            if chosen:
                blind_key = meta.get("blind_key") or {}
                if chosen in ("A", "B"):
                    mapped = blind_key.get(chosen)
                    resolved_source = mapped
                    if mapped == "stage2":
                        verdict = "false_positive"
                        ops = []
                    elif mapped == "stage3a":
                        reading = meta.get("stage3a_executable_reading") or meta.get("stage3a_reading")
                        staff_dsl = _reading_staff_dsl(reading)
                        if staff_dsl and _compile_staff_dsl(
                            staff_dsl, measure_id=str(dec.get("measure_id")),
                            measure_n=str(dec.get("measure_n")), meter=meta.get("meter"),
                            right=(reading or {}).get("right") if isinstance(reading, dict) else None,
                            left=(reading or {}).get("left") if isinstance(reading, dict) else None,
                            metcon=(reading or {}).get("metcon") if isinstance(reading, dict) else None,
                        ):
                            verdict = "confirmed"
                            ops = [_replace_op(
                                str(dec.get("measure_id")), staff_dsl,
                                reading if isinstance(reading, dict) else None, dec,
                                chosen=chosen, meta=meta,
                            )]
                        else:
                            verdict = "needs_coordinator_review"
                            ops = []
                            escalation_reason = "stage3a_reading_uncompilable"
                    else:
                        verdict = "needs_coordinator_review"
                        ops = []
                        escalation_reason = "blind_key_unmapped"
                elif chosen == "custom":
                    resolved_source = "custom"
                    staff_dsl = dec.get("custom_staff_dsl")
                    if _compile_staff_dsl(
                        staff_dsl, measure_id=str(dec.get("measure_id")),
                        measure_n=str(dec.get("measure_n")), meter=meta.get("meter"),
                        right=dec.get("custom_right_barline"), left=dec.get("custom_left_barline"),
                        metcon=dec.get("custom_metcon"),
                    ):
                        verdict = "confirmed"
                        ops = [_replace_op(
                            str(dec.get("measure_id")), staff_dsl, None, dec,
                            chosen="custom", meta=meta,
                        )]
                    else:
                        verdict = "needs_coordinator_review"
                        ops = []
                        escalation_reason = "custom_staff_dsl_invalid"
                elif chosen == "editorial_note":
                    resolved_source = "editorial_note"
                    verdict = "editorial_note"
                    ops = []
                elif chosen == "needs_coordinator_review":
                    resolved_source = "needs_coordinator_review"
                    verdict = "needs_coordinator_review"
                    ops = []
                else:
                    verdict = "needs_coordinator_review"
                    ops = []

            if not chosen and verdict in ("confirmed", "editorial_note"):
                if not isinstance(ops, list):
                    invalid = "unknown_or_invalid_op"
                else:
                    invalid = _validate_anchored_ops(
                        ops,
                        measure_id=str(dec.get("measure_id") or ""),
                        measure_n=str(dec.get("measure_n") or ""),
                        meter=meta.get("meter"),
                    )
                if invalid:
                    verdict = "needs_coordinator_review"
                    ops = []
                    escalation_reason = invalid
            if not isinstance(ops, list):
                ops = []

            if verdict not in counts_by_verdict:
                verdict = "needs_coordinator_review"
                ops = []

            if verdict == "editorial_note" and _pitch_dispute(meta, dec):
                verdict = "needs_coordinator_review"
                policy_violation = "editorial_note_forbidden_for_pitch_dispute"
                ops = []

            if verdict == "confirmed" and _replacement_would_drop_controls(ops, meta):
                escalation_reason = "replace_measure_dsl_would_drop_non_dsl_controls"

            page_ops: list[dict[str, Any]] = []
            cross_ops: list[dict[str, Any]] = []
            raw_proposed_ops: list[dict[str, Any]] = []
            if verdict == "confirmed" and ops and confidence in ("high", "medium") and not escalation_reason:
                tier = "accepted"
                page_ops, cross_ops = _partition_cross_page_ops(ops)
                ops = page_ops
            elif verdict == "confirmed" and (confidence == "low" or escalation_reason):
                tier = "proposed"
                if ops:
                    raw_proposed_ops = list(ops)
                    page_ops, cross_ops = _partition_cross_page_ops(ops)
                    ops = page_ops
            elif verdict == "editorial_note":
                tier = "proposed"
                if ops:
                    raw_proposed_ops = list(ops)
                    page_ops, cross_ops = _partition_cross_page_ops(ops)
                    ops = page_ops
            elif verdict in ("false_positive", "needs_coordinator_review"):
                tier = "rejected"
                ops = []
            else:
                tier = "rejected"
                ops = []

            compact = {
                "stem": stem,
                "system": dec.get("system"),
                "measure_n": dec.get("measure_n"),
                "measure_id": dec.get("measure_id"),
                "verdict": verdict,
                "confidence": confidence,
                "decision_tier": tier,
                "op_count": (len(page_ops) + len(cross_ops)) if tier == "accepted" else 0,
                "evidence": evidence,
            }
            if policy_violation:
                compact["policy_violation"] = policy_violation
            if escalation_reason:
                compact["escalation_reason"] = escalation_reason
            if resolved_source:
                compact["resolved_source"] = resolved_source
            compact["_page_ops"] = list(page_ops) if tier == "accepted" else []
            compact["_cross_ops"] = list(cross_ops)
            compact["_proposed_page_ops"] = list(page_ops) if tier == "proposed" else []
            compact_decisions.append(compact)
            persisted_decisions.append({
                **{k: v for k, v in compact.items() if not str(k).startswith("_")},
                "accepted_ops": list(ops) if tier == "accepted" else [],
                "proposed_ops": list(raw_proposed_ops) if tier == "proposed" else [],
                "accepted_cross_page_ties": list(cross_ops) if tier == "accepted" else [],
                "raw_decision": dict(dec),
            })

            if tier == "rejected":
                rejected_decisions.append(compact)
            escalate = (
                verdict == "needs_coordinator_review"
                or (verdict == "confirmed" and confidence == "low")
                or verdict == "editorial_note"
                or bool(escalation_reason)
                or bool(policy_violation)
            )
            if escalate:
                escalations.append({
                    "stem": stem,
                    "system": dec.get("system"),
                    "measure_n": dec.get("measure_n"),
                    "measure_id": dec.get("measure_id"),
                    "verdict": verdict,
                    "confidence": confidence,
                    "decision_tier": tier,
                    "evidence": evidence,
                    "facs_measure_png": meta.get("facs_measure_png"),
                    "verovio_measure_png": None if blind_mode else meta.get("verovio_measure_png"),
                    **({"policy_violation": policy_violation} if policy_violation else {}),
                    **({"escalation_reason": escalation_reason} if escalation_reason else {}),
                })
        persisted_batches.append({
            "batch_id": res.get("batch_id"),
            "stem": stem,
            "batch_notes": res.get("batch_notes"),
            "raw_batch_notes": res.get("batch_notes"),
            "decisions": persisted_decisions,
        })

    ordered_work_pages = _discover_work_pages(stage3_dir, work_pages)
    if ordered_work_pages and (work_pages is not None or len(ordered_work_pages) >= 2):
        for compact in compact_decisions:
            if compact.get("decision_tier") != "accepted" or not compact.get("_cross_ops"):
                continue
            bad_msg: str | None = None
            for rec in compact.get("_cross_ops") or []:
                try:
                    validate_cross_page_ties([rec], pages=ordered_work_pages)
                except ValueError as exc:
                    bad_msg = str(exc)
                    break
            if bad_msg is not None:
                compact["verdict"] = "needs_coordinator_review"
                compact["decision_tier"] = "rejected"
                compact["op_count"] = 0
                compact["escalation_reason"] = "invalid_cross_page_tie_seam"
                compact["_retained_proposed"] = list(compact.get("_cross_ops") or [])
                compact["_page_ops"] = []
                compact["_cross_ops"] = []
                for batch in persisted_batches:
                    for persisted in batch["decisions"]:
                        if persisted.get("stem") == compact.get("stem") and persisted.get("measure_id") == compact.get("measure_id"):
                            persisted["verdict"] = "needs_coordinator_review"
                            persisted["decision_tier"] = "rejected"
                            persisted["op_count"] = 0
                            persisted["accepted_ops"] = []
                            persisted["accepted_cross_page_ties"] = []
                            persisted["escalation_reason"] = "invalid_cross_page_tie_seam"
                escalations.append({
                    "stem": compact.get("stem"),
                    "system": compact.get("system"),
                    "measure_n": compact.get("measure_n"),
                    "measure_id": compact.get("measure_id"),
                    "verdict": "needs_coordinator_review",
                    "confidence": compact.get("confidence"),
                    "decision_tier": "rejected",
                    "evidence": bad_msg,
                    "escalation_reason": "invalid_cross_page_tie_seam",
                })

    accepted_tagged: list[tuple[dict[str, Any], dict[str, Any]]] = []
    proposed_tagged: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for compact in compact_decisions:
        for rec in compact.get("_cross_ops") or []:
            tagged = dict(rec)
            if compact.get("decision_tier") == "accepted":
                accepted_tagged.append((compact, tagged))
            else:
                proposed_tagged.append((compact, tagged))
    _kept_accepted, accepted_conflicts = _dedupe_cross_page_ties([rec for _src, rec in accepted_tagged])
    conflict_sources = []
    if accepted_conflicts:
        conflict_keys = {_cross_page_key(rec) for rec in accepted_conflicts}
        conflict_ids = {str(rec.get("id")) for rec in accepted_conflicts if rec.get("id")}
        for compact, rec in accepted_tagged:
            if _cross_page_key(rec) in conflict_keys or (rec.get("id") and str(rec.get("id")) in conflict_ids):
                conflict_sources.append((compact, rec))
        seen_sources: set[tuple[str, str]] = set()
        for compact, rec in conflict_sources:
            source_key = (str(compact.get("stem")), str(compact.get("measure_id")))
            if source_key in seen_sources:
                continue
            seen_sources.add(source_key)
            compact["verdict"] = "needs_coordinator_review"
            compact["decision_tier"] = "rejected"
            compact["op_count"] = 0
            compact["escalation_reason"] = "conflicting_cross_page_tie"
            compact["_retained_proposed"] = list(compact.get("_cross_ops") or [])
            compact["_page_ops"] = []
            compact["_cross_ops"] = []
            for batch in persisted_batches:
                for persisted in batch["decisions"]:
                    if persisted.get("stem") == compact.get("stem") and persisted.get("measure_id") == compact.get("measure_id"):
                        persisted["verdict"] = "needs_coordinator_review"
                        persisted["decision_tier"] = "rejected"
                        persisted["op_count"] = 0
                        persisted["accepted_ops"] = []
                        persisted["accepted_cross_page_ties"] = []
                        persisted["escalation_reason"] = "conflicting_cross_page_tie"
            escalations.append({
                "stem": compact.get("stem"),
                "system": compact.get("system"),
                "measure_n": compact.get("measure_n"),
                "measure_id": compact.get("measure_id"),
                "verdict": "needs_coordinator_review",
                "confidence": compact.get("confidence"),
                "decision_tier": "rejected",
                "evidence": f"conflicting add_cross_page_tie attributes for {_cross_page_key(rec)}",
                "escalation_reason": "conflicting_cross_page_tie",
            })

    counts_by_verdict = {
        "confirmed": 0,
        "false_positive": 0,
        "editorial_note": 0,
        "needs_coordinator_review": 0,
    }
    counts_by_tier = {"accepted": 0, "proposed": 0, "rejected": 0}
    ops_by_unit = {}
    proposed_ops_by_unit = {}
    rejected_decisions = []
    accepted_cross_page_ties = []
    proposed_cross_page_ties = []
    for compact in compact_decisions:
        verdict = compact.get("verdict")
        if verdict not in counts_by_verdict:
            verdict = "needs_coordinator_review"
            compact["verdict"] = verdict
        counts_by_verdict[verdict] = counts_by_verdict.get(verdict, 0) + 1
        tier = compact.get("decision_tier") or "rejected"
        counts_by_tier[tier] = counts_by_tier.get(tier, 0) + 1
        stem = str(compact.get("stem"))
        if tier == "accepted":
            page_ops = list(compact.get("_page_ops") or [])
            cross_ops = list(compact.get("_cross_ops") or [])
            if page_ops:
                ops_by_unit.setdefault(stem, []).extend(page_ops)
            accepted_cross_page_ties.extend(cross_ops)
        elif tier == "proposed":
            page_ops = list(compact.get("_proposed_page_ops") or [])
            if page_ops:
                proposed_ops_by_unit.setdefault(stem, []).extend(page_ops)
            proposed_cross_page_ties.extend(compact.get("_cross_ops") or [])
        if compact.get("_retained_proposed"):
            proposed_cross_page_ties.extend(compact.get("_retained_proposed") or [])
        if tier == "rejected":
            rejected_decisions.append({k: v for k, v in compact.items() if not str(k).startswith("_")})
        compact.pop("_page_ops", None)
        compact.pop("_cross_ops", None)
        compact.pop("_proposed_page_ops", None)
        compact.pop("_retained_proposed", None)

    stage3_dir.mkdir(parents=True, exist_ok=True)
    adjudications_path = stage3_dir / out_filename
    atomic_write_json(adjudications_path, persisted_batches)

    per_unit_ops_files: dict[str, str] = {}
    for stem, ops in sorted(ops_by_unit.items()):
        unit_ops_path = stage3_dir / f"stage3_ops_{stem}.json"
        atomic_write_json(unit_ops_path, {"stem": stem, "ops": ops})
        per_unit_ops_files[stem] = str(unit_ops_path)
    cleanup_stems = set(scoped_stems)
    for stem in audited_stems or []:
        if str(stem):
            cleanup_stems.add(str(stem))
    for stem in sorted(cleanup_stems):
        if stem not in ops_by_unit:
            stale = stage3_dir / f"stage3_ops_{stem}.json"
            stale.unlink(missing_ok=True)

    audited_pages: set[int] = set()
    cfg = load_edition_config(edition_root_for(stage3_dir))
    for cleanup_stem in cleanup_stems:
        page = cfg.parse_page_number(str(cleanup_stem))
        if page is not None:
            audited_pages.add(page)
    preserved_cross_page_ties: list[dict[str, Any]] = []
    existing_ties_path = stage3_dir / "cross_page_ties.json"
    if existing_ties_path.is_file():
        try:
            existing_records = json.loads(existing_ties_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            existing_records = []
        if isinstance(existing_records, list):
            for rec in existing_records:
                if not isinstance(rec, dict):
                    continue
                try:
                    from_page = int(rec["from_page"])
                    to_page = int(rec["to_page"])
                except (KeyError, TypeError, ValueError):
                    continue
                if audited_pages and from_page not in audited_pages and to_page not in audited_pages:
                    preserved_cross_page_ties.append(rec)
    cross_page_ties, _cross_conflicts = _dedupe_cross_page_ties(
        [*preserved_cross_page_ties, *accepted_cross_page_ties],
    )
    proposed_cross_page_ties, proposed_conflicts = _dedupe_cross_page_ties(
        proposed_cross_page_ties, keep_conflicts=True,
    )
    if proposed_conflicts:
        for rec in proposed_conflicts:
            escalations.append({
                "stem": None,
                "system": None,
                "measure_n": None,
                "measure_id": None,
                "verdict": "needs_coordinator_review",
                "confidence": "low",
                "decision_tier": "proposed",
                "evidence": f"conflicting proposed add_cross_page_tie for {_cross_page_key(rec)}",
                "escalation_reason": "conflicting_cross_page_tie",
            })
    cross_page_ties_path = stage3_dir / "cross_page_ties.json"
    if cross_page_ties:
        atomic_write_json(cross_page_ties_path, cross_page_ties)
    else:
        cross_page_ties_path.unlink(missing_ok=True)

    schema = BLIND_ADJUDICATION_SCHEMA if blind_mode else ADJUDICATION_SCHEMA
    patch_plan = {
        "adjudications_json": str(adjudications_path),
        "total_input_findings": total_input_findings,
        "measure_groups_adjudicated": len(compact_decisions),
        "counts_by_verdict": counts_by_verdict,
        "counts_by_tier": counts_by_tier,
        "ops_by_unit": ops_by_unit,
        "proposed_ops_by_unit": proposed_ops_by_unit,
        "rejected_decisions": rejected_decisions,
        "per_unit_ops_files": per_unit_ops_files,
        "escalations": escalations,
        "cross_page_ties": cross_page_ties,
        "proposed_cross_page_ties": proposed_cross_page_ties,
    }
    patch_plan_path = stage3_dir / "stage3_patch_plan.json"
    atomic_write_json(patch_plan_path, patch_plan)
    receipt_artifacts = {
        "adjudications": adjudications_path, "patch_plan": patch_plan_path,
        **{f"ops_{stem}": Path(path) for stem, path in per_unit_ops_files.items()},
        **{f"findings_{i}": path for i, path in enumerate(findings_paths or [], start=1)},
    }
    if cross_page_ties:
        receipt_artifacts["cross_page_ties"] = cross_page_ties_path
    elapsed = _time.monotonic() - agg_t0
    if finalize_telemetry is not None:
        finalized = finalize_telemetry(elapsed)
        if finalized is not None:
            telemetry_path = Path(finalized)
    if expected_findings_hashes:
        for raw_path, digest in expected_findings_hashes.items():
            path = Path(raw_path)
            if not path.is_file():
                path = Path(root) / raw_path
            if sha256_file(path) != digest:
                raise RuntimeError("Stage 3a findings changed during adjudication")
    elif findings_paths:
        # Caller may pass live hashes via expected_findings_hashes; otherwise leave verification to the workflow.
        pass
    if expected_image_hashes:
        for raw_path, digest in expected_image_hashes.items():
            path = Path(raw_path)
            if not path.is_file():
                path = Path(root) / raw_path
            if isinstance(digest, dict):
                if path.is_file():
                    raise RuntimeError(f"Stage 3b image hashes changed during adjudication for {raw_path}")
                continue
            if (not path.is_file()) or sha256_file(path) != digest:
                raise RuntimeError(f"Stage 3b image hashes changed during adjudication for {raw_path}")
    if telemetry_path is not None:
        receipt_artifacts["telemetry"] = Path(telemetry_path)
    receipt = build_stage3b_receipt(
        root=root,
        artifacts=receipt_artifacts,
        context={"model": model, "prompt_sha256": prompt_sha256,
                 "schema_sha256": sha256_json(schema),
                 "ops_sha256": sha256_json(ops_by_unit),
                 "cross_page_ties_sha256": sha256_json(cross_page_ties)},
    )
    if expected_findings_hashes:
        artifacts = receipt.get("artifacts") or {}
        recorded = {}
        for key, art in artifacts.items():
            if str(key).startswith("findings_") and isinstance(art, dict) and art.get("sha256"):
                recorded[str(art.get("path") or "")] = art.get("sha256")
                recorded[Path(str(art.get("path") or "")).name] = art.get("sha256")
        for raw_path, digest in expected_findings_hashes.items():
            path = Path(raw_path)
            got = recorded.get(str(path)) or recorded.get(path.name)
            if got is None:
                # receipts store repo-normalized paths
                for rec_path, rec_digest in recorded.items():
                    if rec_path.endswith(path.name) and rec_digest == digest:
                        got = rec_digest
                        break
            if got != digest:
                raise RuntimeError(f"Stage 3b receipt findings hash mismatch for {path.name}")
    write_receipt(receipt_path, receipt)

    return {
        "adjudications_json": str(adjudications_path),
        "patch_plan_json": str(patch_plan_path),
        "total_input_findings": total_input_findings,
        "measure_groups_adjudicated": len(compact_decisions),
        "counts_by_verdict": counts_by_verdict,
        "counts_by_tier": counts_by_tier,
        "confirmed_ops_by_unit": {k: len(v) for k, v in sorted(ops_by_unit.items())},
        "ops_by_unit": ops_by_unit,
        "proposed_ops_by_unit": proposed_ops_by_unit,
        "rejected_decisions": rejected_decisions,
        "per_unit_ops_files": per_unit_ops_files,
        "escalations": escalations,
        "decisions": compact_decisions,
        "cross_page_ties": cross_page_ties,
        "proposed_cross_page_ties": proposed_cross_page_ties,
    }
