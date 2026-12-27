"""Pure-stdlib shared helpers for Stage 2 vision repair workflows (single-page and whole-work).

Kept strictly standard-library-only so Antigravity `run_workflow` scripts (which execute under
system `python3`) and `.venv/bin/python` pytest suites can both import this module directly.
"""
from __future__ import annotations

import inspect
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from edition_pipeline.edition_config import load_edition_config
from edition_pipeline.exceptions import ReceiptVerificationError
from edition_pipeline.fingerprints import sha256_file, sha256_json, sha256_text
from edition_pipeline.receipts import (
    REPO_ROOT, atomic_write_bytes, atomic_write_json, build_stage2_receipt,
    inspect_legacy_stage2_unit, verify_stage2_receipt, verify_stage2_round_receipt, write_receipt,
)
from edition_pipeline.telemetry import compact_telemetry_summary
from ai_editorial_loop.op_registry import build_ops_workflow_schema, render_ops_prompt_reference

STAGE2_WORKFLOW_VERSION = "1"

SYSTEM_REPAIR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "system": {"type": "integer"},
        "measures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "measure_id": {"type": "string"},
                    "measure_n": {"type": "string"},
                    "edit_mode": {"type": "string", "enum": ["none", "ops", "dsl"]},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "issues_found": {"type": "array", "items": {"type": "string"}},
                    "doubts": {"type": "array", "items": {"type": "string"}},
                    "ops": build_ops_workflow_schema(stage="stage2"),
                },
                "required": ["measure_id", "measure_n", "edit_mode", "confidence", "issues_found", "doubts", "ops"],
            },
        },
        "system_notes": {"type": "string"},
    },
    "required": ["system", "measures", "system_notes"],
}

_EDITION = load_edition_config().edition

STANDING_INSTRUCTIONS = """You are a musicological MEI 5.1 engraver & OMR proofreader for a scholarly digital edition of {composer}'s {title} ({source_label}).

CRITICAL RULES:
1. You are READ-ONLY. Never modify any file on disk and never run shell commands. Only use `read_file` to inspect the provided PNG images, then call `finish` with your strict JSON patch proposal.
2. You MUST inspect EVERY provided image via `read_file`:
   - First read `facs_system_png` (BSB 1892 print) and `verovio_system_png` (current MEI render) side by side.
   - Then read EVERY individual zoomed `facs_measure_png` in your system at full native scan resolution before finalizing pitches, accidentals, dots, beams, rests, and ties!
3. Check EVERY measure in your system, EVEN if Stage 0 reports `findings: []`! Raw OMR frequently drops breve rests, drops whole voices, substitutes `<mSpace>` for `<mRest/>`, shifts pitches by a diatonic step, swaps voices, misses ties/accidentals, or hallucinates stray `>` accents (`<artic>`).

4. For is_placeholder=true, transcribe the whole printed bar from its own facsimile crop with replace_measure_dsl. The placeholder rests are scaffolding. omr_dropped marks a bar absent from the raw OMR.
5. omr_merged_source and omr_merged_continuation identify the two printed bars captured as one raw OMR measure. Use paired_measure_id to find the other bar. When repairing a merged pair, rewrite BOTH bars from their respective crops in the same round, checking their durations and ties across the new barline.

CLEF & STAFF LANDMARKS (double-check every single notehead against the ACTIVE clef!):
- `G2` (treble clef):
  lines bottom-to-top = e4, g4, b4, d5, f5; spaces = f4, a4, c5, e5.
  Below staff: space = d4, 1st ledger line = c4, space below 1st ledger = b3, 2nd ledger line = a3, space below 2nd ledger = g3.
  Above staff: space = g5, 1st ledger line = a5.
- `F4` (bass clef):
  lines bottom-to-top = g2, b2, d3, f3, a3; spaces = a2, c3, e3, g3.
  Above staff: space = b3, 1st ledger line = c4, space above 1st ledger = d4, 2nd ledger line = e4.
  Below staff: space = f2, 1st ledger line = e2, space below 1st ledger = d2, 2nd ledger line = c2.
- `C1` (soprano clef — bottom line 1 = c4! Standard on upper voice(s) of Part I No. 14 *Canones aliquot*):
  lines bottom-to-top = c4, e4, g4, b4, d5; spaces = d4, f4, a4, c5.
  Above staff: space = e5, 1st ledger line = f5, space above 1st ledger = g5.
  Below staff: space = b3, 1st ledger line = a3, space below 1st ledger = g3.
- `C2` (mezzo-soprano clef — 2nd line = c4):
  lines bottom-to-top = a3, c4, e4, g4, b4; spaces = b3, d4, f4, a4.
- `C3` (alto clef — middle line = c4! Very common on Staff 2 in Scheidt's Fantasias/Fugues and Canons):
  lines bottom-to-top = f3, a3, c4, e4, g4; spaces = g3, b3, d4, f4.
  Above staff: space = a4, 1st ledger line = b4, space above 1st ledger = c5.
  Below staff: space = e3, 1st ledger line = d3, space below 1st ledger = c3, 2nd ledger line = b2, space below 2nd ledger = a2.
- `C4` (tenor clef — 4th line = c4! Standard on Tenor/Cantus-firmus staves in Canons):
  lines bottom-to-top = d3, f3, a3, c4, e4; spaces = e3, g3, b3, d4.
  Above staff: space = f4, 1st ledger line = g4. Below staff: space = c3, 1st ledger line = b2, space below 1st ledger = a2.

METER & VOICE-LEADING CONVENTIONS (DdT 1892 faithful edition):
- In cut time `¢` (`4/2`), EVERY active layer MUST sum to EXACTLY 8.0 quarter-notes:
  `breve`=8, `1`=4, `2.`=3, `2`=2, `4.`=1.5, `4`=1, `8.`=0.75, `8`=0.5, `16`=0.25, `32`=0.125.
- In common time `C` (`4/4`), EVERY active layer MUST sum to EXACTLY 4.0 quarter-notes (watch 16th/32nd-note subdivisions carefully: four 16ths = 1 quarter, eight 32nds = 1 quarter, `8.` + `16` = 1 quarter, `4.` + `8` = 2 quarters).
- In triple proportion `¢3` (`6/4`, e.g., *Passamezzo* 12. Variatio), EVERY active layer MUST sum to EXACTLY 6.0 quarter-notes (`1.`=6, `1`=4, `2.`=3, `2`=2, `4.`=1.5, `4`=1, `8`=0.5; typically two compound dotted-half beats of 3 quarters each).
- In triple proportion `¢3` (`6/1`, e.g., *Fuga Contraria* p. 92), EVERY active layer in a full bar MUST sum to EXACTLY 24.0 quarter-notes = 6 whole notes = 3 breves (`breve.`=12, `breve`=8, `1.`=6, `1`=4, `2.`=3, `2`=2). When a printed bar splits mid-bar at a meter change (`4/2` -> `6/1` or `6/1` -> `4/2`), BOTH split halves MUST carry `"metcon": "false"` and the left half MUST carry `"right": "invis"` (no visible barline at the mid-bar meter change).
- In triple proportion `C3` (`3/4`, e.g., *Couranten* SSWV 109–110), EVERY active layer in a full bar MUST sum to EXACTLY 3.0 quarter-notes (`2.`=3, `2`=2, `4.`=1.5, `4`=1, `8`=0.5, `16`=0.25). Incomplete anacrusis or cadence bars at section/repeat boundaries (e.g., 1.0 quarter pickup after `||:` or 2.0 quarter closing bar before `:||` / `||`) MUST preserve their exact printed duration (do NOT pad them to 3.0 quarters), carry `"metcon": "false"`, and preserve their printed barlines (`"left": "rptstart"`, `"right": "rptend"` / `"dbl"`).
- Split-across-system-break bars MUST carry `"metcon": "false"` on BOTH halves (plus `"right": "invis"` on the first half); final `dur="long"` bars exceeding the meter MUST also carry `"metcon": "false"`.
- Full-measure silence: ALWAYS encode `"mRest"` (NOT `"r:breve"`, NOT `"mSpace"`, and NEVER `"r:1"` for a full `4/2` bar!) — both for whole-staff silence AND for a single silent polyphonic voice whose sibling voice plays on the same staff. If the facsimile prints TWO stacked whole-bar rests on one silent staff (e.g., Tenor and Bass both explicitly resting), encode `["mRest", "mRest"]`!
- Half-bar whole rests in `4/2` (covering beats 1–4 or beats 5–8): encode semantically as `"r:1"` (4 quarters).
- Voice count matches the facsimile in each passage/Versus (NEVER invent phantom silent voices that are not printed!): e.g., 4-voice fugues/Versus have Staff 1 L1=Soprano stems UP, L2=Alto stems DOWN; Staff 2 L1=Tenor stems UP, L2=Bass stems DOWN; 2-voice bicinia use 1 layer per staff; 3-voice passages use 1+2 or 2+1 layers matching the print. Do NOT use `<space>` or `<mSpace>` elements anywhere! If an active voice enters mid-bar, pad its opening with explicit printed rests (`r:2`, `r:4`, etc.) matching the facsimile.
- Open-score 3- and 4-staff canons (e.g., *Canones aliquot*): include ALL active staves (`"1"`, `"2"`, `"3"` or `"1"`, `"2"`, `"3"`, `"4"`) in `replace_measure_dsl`'s `staff_dsl` dict, typically 1 monophonic layer per staff! Notice raw OMR misread `C1` clefs as `G2`, so EVERY note on a `C1` staff is likely shifted in raw OMR — read every single pitch directly from the zoomed BSB measure crop against the `C1` landmarks above! Ignore printed lyrics, segno marks (`𝄋`), and parenthesized editorial `(♭)` above the staff during Stage 2 (they are attached deterministically in a dedicated post-Stage-2 pass); focus 100% on exact pitches, written accidentals, rhythms, dots, rests, beams, ties, fermatas, and barlines (`rptend`, `dbl`, `end`).
- Barlines: check the right barline at every section/Versus/variation/work ending and include `"right"` in `replace_measure_dsl` whenever Stage 0 missed or misread a double/repeat/final barline! Internal section, Versus, or variation endings MUST use `"right": "dbl"` (or `"rptend"` / `"rptboth"` for printed repeats). `"right": "end"` is ONLY for the final measure of a work, or a movement that closes with a fermata, a meter or key change, or an opening tempo on the next measure. Never place `"right": "end"` on an internal section bar.
- Cross-staff engraving (diplomatic fidelity): When a low Alto passage (Staff 1 Layer 2) is printed on the lower/bass staff, keep it in Staff 1 Layer 2 for 4-voice continuity and tag those notes with `@s2:up` (and any cross-staff rest with `@s2`), e.g. `[g3:8@s2:up f3:8@s2:up] g3:4@s2:up` — and if Tenor simultaneously shares that beat on Staff 2 Layer 1, tag those Tenor notes `:down` to prevent stem collisions! Similarly, if high Tenor (Staff 2 Layer 1) is printed on the upper/treble staff, tag it `@s1:down`.
- Mid-measure clef changes (e.g., Staff 2 switching `F4` ↔ `C3` or `F4` ↔ `G2`): preserve and verify every printed mid-measure clef using `clef(C3)` / `clef(F4)` / `clef(G2)` / `clef(C4)` inside Layer 1 of that staff at the exact beat where the clef appears (do NOT duplicate it into Layer 2), and read all subsequent pitches on BOTH layers of that staff in the NEW clef! Check `incoming_state.clefs` carefully at the start of every system.
- Kritische Bemerkungen: ALWAYS encode Max Seiffert's printed 1892 DdT score faithfully; NEVER silently alter pitches/rhythms to the 1624 variant mentioned in a *Kritische Bemerkung*!
- Accidentals & Key Signature: Check `incoming_state.key_sig` carefully (e.g. `1f` = B-flat in the key signature). Include `#`, `b`, or `n` in DSL ONLY when an accidental glyph is visibly printed right before that notehead in the facsimile! Under `1f`, an ordinary un-accidentalized B-flat is written `b4` (NOT `bb4`), a printed natural is `bn4`, a printed cautionary flat on B is `bb4`, and a printed E-flat is `eb4`. Unprinted key-signature and bar-carried accidentals are computed automatically into `@accid.ges` by the gate.
- Beams: Beam notes with `[ ... ]` matching the printed beam groupings in the facsimile (e.g., `[b3:8 a3:8]`, `[d4:8 c4:8 bb3:8]`). Unbeamed flagged eighths stay outside brackets (e.g., `r:8 f3:8 [g3:8 a3:8]` or `e3:8 d3:8`).
- Ties:
  * Intra-bar tie: `g4:2~ g4:8` or `g4:2~ [g4:8 f4:8 e4:8 d4:8]`
  * Outgoing cross-bar tie across right barline (including last bar of your system!): trailing `~` (e.g., `a3:1~`, `c4:4~`).
  * Incoming cross-bar tie across left barline (including first bar of your system!): leading `~` (e.g., `~a3:4`, `~c4:4`).
  Our compiler links cross-bar and cross-system ties automatically!
- Chords `(p1 p2):dur`: Use ONLY when one single voice shares a stem/note-column for simultaneous notes; NEVER merge two distinct voices with opposing stems into a chord.
- Stray OMR `<artic>` (hallucinated `>` accents): Remove them (either via `replace_measure_dsl`, which outputs clean notation with zero stray artics, or via `delete_event`).

ALLOWED PATCH OPERATIONS (exact JSON schemas):
PREFERRED for any bar with >2 errors, swapped voices, missing voice layers, phantom `<space>`/`<mSpace>`, or stray `<artic>`: `replace_measure_dsl`.
Use a 1-element list like `["mRest"]` when a staff has only 1 layer. Optional `"right": "dbl"|"end"|"rptend"|"rptboth"|"single"|"invis"` and/or `"left": "rptstart"|"single"` only if changing barlines — `"end"` only on the final measure of a work or a movement-closing bar as defined above; optional `"metcon": "false"` on intentional incomplete anacrusis/closing bars, split-across-system-break bars, or final `dur="long"` bars.
Every measure entry MUST include `"doubts": [...]` listing remaining uncertainties that are SEPARATE from `issues_found`: uncertain pitches, clefs, ink smudges, ambiguous accidentals or ties. Use `doubts: []` when the bar is clear. Do not hide unresolved questions only inside `issues_found`.
Use surgical typed ops ONLY when the bar already has clean layers, zero `<space>`, zero stray `<artic>`, and needs <=2 pinpoint fixes.

""".replace("{source_label}", _EDITION.source_label).replace("{title}", _EDITION.title).replace("{composer}", _EDITION.composer) + render_ops_prompt_reference(stage="stage2") + """

DSL TOKEN SYNTAX QUICK REFERENCE:
- Note: `[~]<a-g>[#|b|n|##|bb]<0-8>:<dur>[.|..][~][@s1|@s2][@fermata][:up|:down]`
  Valid `<dur>`: `long`, `breve`, `1`, `2`, `4`, `8`, `16`, `32`, `64`.
- Rest: `r:<dur>[.|..][@s1|@s2][@fermata]` or `mRest[@fermata]`
- Beam: `[c4:8 d4:8 e4:8 f4:8]`; secondary beam break `|` / `|N` between beamed notes; cross-staff beam `[a3:8 b3:8]@s2`

- Tuplet: `[tuplet(3:2)[a4:8 bb4:8 c5:8]]` (beamed triplet = 1 quarter), `[tuplet(6:4)[d5:16 c5:16 d5:16 c5:16 b4:16 c5:16]]` (beamed sextuplet = 1 quarter), or unbeamed sesquialtera/quarter-note triplets where each half-bar (= 2.0 quarters) holds 3 triplet quarters: `tuplet(3:2)[r:4 c4:4 d4:4]`, `tuplet(3:2)[a4:2 d4:4]`, or a single dotted half occupying a triplet half-bar `tuplet(3:2)[d3:2.]` (note: a resting half-bar uses normal `r:2`, while a sounding dotted half against triplets uses `tuplet(3:2)[d3:2.]` so the bar sums to exact 4.0 quarters). When a bar prints `3` on beat 1 and continues in triplets/sextuplets, encode EVERY triplet group with `tuplet(3:2)` or `tuplet(6:4)` so the bar sums to exact 4.0 quarters!
- Chord: `(d4 f#4):2`
- Mid-bar clef: `clef(G2)`, `clef(F4)`, `clef(C3)`, `clef(C4)`

DOUBLE-CHECK ARITHMETIC BEFORE CALLING `finish`:
Before emitting any `replace_measure_dsl` or `replace_layer_dsl`, mentally sum the quarter-note duration of EVERY layer in EVERY measure and confirm each equals 8.0 (in `4/2`), 4.0 (in `4/4`), 6.0 (in `6/4`), or 3.0 (in `3/4`; except explicit `@metcon="false"` incomplete anacrusis/closing bars, split bars, or final `dur="long"` bars)!
"""


def build_round1_prompt(bundle: dict[str, Any]) -> str:
    sys_no = bundle["system"]
    lines = [
        f"Repair System {sys_no} of {bundle['bsb_stem']} (printed p. {bundle['printed_page']}, {bundle['measure_count']} measures).",
        "",
        "IMAGES TO INSPECT VIA read_file (READ ALL OF THEM):",
        f"- Full BSB facsimile system crop: {bundle['crops']['facs_system_png']}",
        f"- Current Stage-0 Verovio system crop: {bundle['crops']['verovio_system_png']}",
    ]
    for m in bundle["measures"]:
        mc = m.get("crops", {})
        lines.append(f"- Zoomed BSB measure m.{m['measure_n']} ({m['measure_id']}): {mc.get('facs_measure_png')}")
    if any(m.get("crops", {}).get("facs_measure_has_ruler") is True for m in bundle["measures"]):
        lines.append(
            "Zoomed measure crops include Stage-0 measured warped blue staff-line rulers "
            "(pitchless blue lines on mixed-clef staves). Verify printed clefs and mid-bar clefs on the scan."
        )
    lines.append("")
    lines.append(f"INCOMING RUNNING STATE: {json.dumps(bundle['incoming_state'])}")
    if bundle.get("kritische_bemerkungen"):
        lines.append(
            f"SEIFFERT KRITISCHE BEMERKUNGEN ON THIS SYSTEM: {json.dumps(bundle['kritische_bemerkungen'], ensure_ascii=False)}"
        )
    lines.append("")
    lines.append("CURRENT STAGE-0 MEASURE DIGESTS:")
    for m in bundle["measures"]:
        digest = {
            "measure_n": m["measure_n"],
            "measure_id": m["measure_id"],
            **{
                field: m.get(field)
                for field in (
                    "is_placeholder",
                    "omr_dropped",
                    "omr_merged_source",
                    "omr_merged_continuation",
                    "paired_measure_id",
                    "alignment_op",
                )
            },
            "meter": m["meter"],
            "clefs_entering": m["clefs_entering"],
            "right_barline": m["right_barline"],
            "dsl_with_ids": m["dsl_with_ids"],
            "layer_fills": m["layer_fills"],
            "stray_artics": m.get("stray_artics", []),
            "findings": m.get("findings", []),
        }
        lines.append(json.dumps(digest, ensure_ascii=False))
    lines.append("")
    lines.append(
        "Return JSON matching the schema with an entry for every measure in this system (in order). "
        "Verify every pitch, octave, accidental, rhythm, rest, beam, tie (including cross-bar ties at system edges!), "
        "and voice layer against the zoomed BSB measure crops."
    )
    return "\n".join(lines)


def build_retry_prompt(bundle: dict[str, Any], reasons: list[str], round_num: int) -> str:
    sys_no = bundle["system"]
    lines = [
        f"RETRY ROUND {round_num} for System {sys_no} of {bundle['bsb_stem']}.",
        "Your previous patch batch still has deterministic gate / residual issues or low-confidence bars:",
    ]
    for r in reasons:
        lines.append(f"  - {r}")
    lines.append("")
    lines.append("INSPECT THE NEWLY RENDERED VEROVIO CROP SIDE BY SIDE WITH THE BSB FACSIMILE VIA read_file:")
    lines.append(f"- BSB facsimile system crop: {bundle['crops']['facs_system_png']}")
    lines.append(f"- NEWLY RENDERED Verovio system crop: {bundle['crops']['verovio_system_png']}")
    for m in bundle["measures"]:
        mc = m.get("crops", {})
        if mc.get("verovio_measure_png"):
            lines.append(
                f"- m.{m['measure_n']} ({m['measure_id']}): facs={mc.get('facs_measure_png')} | verovio={mc.get('verovio_measure_png')}"
            )
    lines.append("")
    lines.append("UPDATED MEASURE DIGESTS AFTER PREVIOUS ROUND:")
    for m in bundle["measures"]:
        digest = {
            "measure_n": m["measure_n"],
            "measure_id": m["measure_id"],
            **{
                field: m.get(field)
                for field in (
                    "is_placeholder",
                    "omr_dropped",
                    "omr_merged_source",
                    "omr_merged_continuation",
                    "paired_measure_id",
                    "alignment_op",
                )
            },
            "dsl_with_ids": m["dsl_with_ids"],
            "layer_fills": m["layer_fills"],
            "stray_artics": m.get("stray_artics", []),
            "findings": m.get("findings", []),
        }
        lines.append(json.dumps(digest, ensure_ascii=False))
    lines.append("")
    lines.append(
        "Fix every remaining diagnostic AND fix any visual mismatch you spot between the new Verovio render and the BSB facsimile. "
        "Rewrite both bars of any merged pair you repair in this round. For other bars, emit ops only when "
        "changes are needed (use edit_mode='none' and ops=[] for bars that are visually and rhythmically exact). "
        "Remember: verify every layer sums to 8.0 quarters in 4/2, 4.0 in 4/4, 6.0 in 6/4, or 3.0 in 3/4 (except intentional @metcon='false' bars), zero <space>/<mSpace>, zero stray <artic>."
    )
    return "\n".join(lines)


def select_manifest_units(
    manifest: dict[str, Any],
    *,
    page: int | None = None,
    unit: str | None = None,
    pages: list[int] | None = None,
    units: list[str] | None = None,
    manifest_path: Path | str = "stage0_manifest.json",
) -> list[dict[str, Any]]:
    """Resolve one or more Stage 0 manifest entries and verify every selected entry is stage2_ready.

    Multi-unit pages (e.g. Part I No. 14 canons sharing one BSB image) return all sibling entries
    when selected via ``pages=[...]``; single-page selection via ``page=P`` raises if multiple
    units share that page so callers explicitly pass ``unit`` or use ``stage2_work_repair.py``.
    Duplicate requested pages/units are deduplicated preserving order.
    """
    entries = list(manifest.get("pages", []))
    selected: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()

    def _add(rec: dict[str, Any]) -> None:
        ukey = (str(rec.get("unit_id") or rec.get("bsb_stem") or ""), int(rec.get("bsb_image_number", 0)))
        if ukey not in seen_keys:
            seen_keys.add(ukey)
            selected.append(rec)

    if units:
        for req in units:
            rec = next(
                (p for p in entries if p.get("unit_id") == req or p.get("bsb_stem") == req),
                None,
            )
            if rec is None:
                raise RuntimeError(f"Unit {req!r} not found in {manifest_path}")
            _add(rec)
    elif unit:
        rec = next(
            (p for p in entries if p.get("unit_id") == unit or p.get("bsb_stem") == unit),
            None,
        )
        if rec is None:
            raise RuntimeError(f"Unit {unit!r} not found in {manifest_path}")
        _add(rec)
    elif pages:
        for pno in pages:
            pno_int = int(pno)
            matches = [p for p in entries if int(p["bsb_image_number"]) == pno_int]
            if not matches:
                raise RuntimeError(f"Page {pno_int} not found in {manifest_path}")
            for rec in matches:
                _add(rec)
    elif page is not None:
        pno_int = int(page)
        matches = [p for p in entries if int(p["bsb_image_number"]) == pno_int]
        if not matches:
            raise RuntimeError(f"Page {pno_int} not found in {manifest_path}")
        if len(matches) > 1:
            unit_names = [str(m.get("unit_id") or m.get("bsb_stem")) for m in matches]
            raise RuntimeError(
                f"Page {pno_int} has {len(matches)} units ({', '.join(unit_names)}) in {manifest_path}; "
                "pass explicit `unit` for single-unit repair or use `stage2_work_repair.py`."
            )
        _add(matches[0])
    else:
        for rec in entries:
            _add(rec)

    if not selected:
        raise RuntimeError(f"No Stage 0 entries matched selection in {manifest_path}")

    for rec in selected:
        if rec.get("alignment_needs_review") is True or rec.get("stage2_ready") is False:
            review = rec.get("alignment_review_json") or "the Stage 0 alignment diagnostics"
            label = rec.get("unit_id") or rec.get("bsb_stem") or rec.get("bsb_image_number")
            raise RuntimeError(
                f"Unit {label} needs alignment review ({review}). Rerun Stage 0 with --alignment-override."
            )
    return selected


def compute_next_round_systems(
    summary: dict[str, Any],
    *,
    round_num: int,
    attempted_systems: list[int] | set[int],
    prior_summary: dict[str, Any] | None = None,
) -> tuple[list[int], list[int]]:
    """Compute which systems should run in the next round, applying safe Round>=2 no-op stops.

    A system is no-op-stopped only when ALL of the following hold:
      1. ``round_num >= 2`` (Round 1 has not yet shown post-Round-1 diagnostics to the agent).
      2. The system was attempted in this round and emitted 0 ops.
      3. The system has no blocking error and no patch error.
      4. Every remaining retry reason for the system was ALREADY presented in ``prior_summary``
         (never suppresses newly introduced warnings or newly prompted soft-lint findings).
    Returns ``(next_active_systems, newly_noop_stopped_systems)``.
    """
    candidates = [int(s) for s in summary.get("systems_needing_retry", [])]
    if round_num < 2 or not candidates:
        return candidates, []

    attempted = {int(s) for s in attempted_systems}
    ops_per_sys = summary.get("ops_per_system") or {}
    blocking = {int(s) for s in summary.get("blocking_systems", [])}
    blocking.update(int(k) for k in (summary.get("patch_errors") or {}).keys() if str(k).isdigit())
    cur_reasons_map = summary.get("retry_reasons") or {}
    prior_reasons_map = (prior_summary or {}).get("retry_reasons") or {}

    next_active: list[int] = []
    noop_stopped: list[int] = []
    for sys_no in candidates:
        attempted_ops = int(ops_per_sys.get(str(sys_no), 0))
        cur_reasons = set(cur_reasons_map.get(str(sys_no), ()))
        prior_reasons = set(prior_reasons_map.get(str(sys_no), ()))
        reasons_unchanged = (
            prior_summary is None
            or (bool(cur_reasons) and cur_reasons.issubset(prior_reasons))
        )
        if (
            sys_no in attempted
            and attempted_ops == 0
            and sys_no not in blocking
            and reasons_unchanged
        ):
            noop_stopped.append(sys_no)
        else:
            next_active.append(sys_no)
    return next_active, noop_stopped


def stage2_context_fingerprints(
    stage0_mei: Path, model: str, *, root: Path = REPO_ROOT,
    manifest_path: Path | None = None, bundles_path: Path | None = None,
    soft_lint_max_verify_rounds: int = 0,
    retry_low_confidence: bool = True,
) -> dict[str, str]:
    return {
        "input_sha256": sha256_file(root / stage0_mei),
        "prompt_sha256": sha256_json({
            "instructions": sha256_text(STANDING_INSTRUCTIONS),
            "round1": sha256_text(inspect.getsource(build_round1_prompt)),
            "retry": sha256_text(inspect.getsource(build_retry_prompt)),
        }),
        "schema_sha256": sha256_json(SYSTEM_REPAIR_SCHEMA),
        "model": model,
        "workflow_version": STAGE2_WORKFLOW_VERSION,
        "options_sha256": sha256_json({
            "manifest_sha256": sha256_file(root / manifest_path) if manifest_path else None,
            "bundles_sha256": sha256_file(root / bundles_path) if bundles_path else None,
            "soft_lint_max_verify_rounds": soft_lint_max_verify_rounds,
            "retry_low_confidence": retry_low_confidence,
        }),
    }


def is_unit_already_converged(
    out_dir: Path, unit_stem: str, *, root: Path = REPO_ROOT,
    stage0_mei: Path | None = None, model: str | None = None,
    expected_context: dict[str, str] | None = None, allow_legacy_without_receipt: bool = False,
) -> dict[str, Any] | None:
    """Return a completed report only after checking its live receipt or explicit legacy evidence."""
    out_dir = Path(out_dir).absolute()
    report_path = out_dir / f"{unit_stem}_stage2_report.json"
    receipt_path = out_dir / f"{unit_stem}_stage2_receipt.json"
    try:
        if receipt_path.exists() or receipt_path.is_symlink():
            context = dict(expected_context or {})
            if stage0_mei is not None:
                current_hash = sha256_file(root / stage0_mei)
                if context.setdefault("input_sha256", current_hash) != current_hash:
                    return None
            if model is not None and context.setdefault("model", model) != model:
                return None
            verify_stage2_receipt(
                receipt_path, root=root, unit_id=unit_stem, expected_stage0_mei=stage0_mei,
                **{f"expected_{key}": value for key, value in context.items()},
            )
        elif allow_legacy_without_receipt:
            inspected = inspect_legacy_stage2_unit(out_dir, unit_stem, root=root)
            if not inspected["completed"] or any(
                gap["kind"] != "missing_stage2_receipt" for gap in inspected["legacy_gaps"]
            ):
                return None
        else:
            return None
        report = json.loads(report_path.read_bytes())
        report["final_mei"] = str(out_dir / f"{unit_stem}_stage2.mei")
        return report
    except (OSError, ValueError, ReceiptVerificationError, TypeError):
        return None


def run_apply_and_gate(
    *,
    root: Path,
    python_bin: str,
    page_num: int,
    unit_stem: str,
    unit_arg: str | None,
    stage0_dir: Path,
    out_dir: Path,
    base_mei: Path,
    edits_by_sys: dict[str, Any],
    round_label: str,
    prior_summary_path: Path | None = None,
    soft_lint_max_verify_rounds: int = 0,
    retry_low_confidence: bool = True,
) -> tuple[dict[str, Any], Path]:
    """Run scripts/stage2_apply_and_gate.py for one round and return (summary_dict, summary_path)."""
    edits_path = out_dir / f"{unit_stem}_{round_label}_edits.json"
    (out_dir / f"{unit_stem}_stage2_receipt.json").unlink(missing_ok=True)
    (out_dir / f"{unit_stem}_{round_label}_receipt.json").unlink(missing_ok=True)
    atomic_write_json(edits_path, edits_by_sys)
    out_mei = out_dir / f"{unit_stem}_{round_label}.mei"
    cmd = [
        python_bin,
        str(root / "scripts" / "stage2_apply_and_gate.py"),
        "--page", str(page_num),
        "--stage0-dir", str(stage0_dir),
        "--base-mei", str(base_mei),
        "--system-edits-json", str(edits_path),
        "--out-mei", str(out_mei),
        "--out-dir", str(out_dir),
        "--round-label", round_label,
        "--soft-lint-max-verify-rounds", str(soft_lint_max_verify_rounds),
    ]
    if not retry_low_confidence:
        cmd.append("--no-retry-low-confidence")
    if unit_arg:
        cmd.extend(["--unit", str(unit_arg)])
    if prior_summary_path is not None and prior_summary_path.is_file():
        cmd.extend(["--prior-summary", str(prior_summary_path)])

    env = dict(os.environ)
    env["LC_NUMERIC"] = "C"
    env.setdefault("MPLCONFIGDIR", str(root / ".venv" / ".mplconfig"))
    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise RuntimeError(
            f"stage2_apply_and_gate.py failed ({unit_stem} {round_label}, rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    summary_path = out_dir / f"{unit_stem}_{round_label}_summary.json"
    return json.loads(summary_path.read_text(encoding="utf-8")), summary_path


def run_post_stage2_position_check(
    *,
    root: Path,
    python_bin: str,
    stage0_dir: Path,
    out_dir: Path,
    bsb_stem: str,
    unit_stem: str,
    mei_path: Path,
    threshold: float = 0.70,
    breve_threshold: float = 0.50,
) -> dict[str, Any] | None:
    """Run advisory CV notehead-position flagging after the final Stage 2 round.

    Strictly advisory: writes ``{unit_stem}_position_flags.json`` and returns a
    compact summary dict; never triggers a Stage 2 retry. Returns ``None`` if
    the BSB scan JPEG is not present locally.
    """
    scan_path = load_edition_config(root).img_path(root, bsb_stem)
    manifest_path = stage0_dir / "stage0_manifest.json"
    if not scan_path.is_file() or not manifest_path.is_file():
        return None

    flags_path = out_dir / f"{unit_stem}_position_flags.json"
    cmd = [
        python_bin,
        "-m", "ai_editorial_loop.notehead_geometry",
        "--scan", str(scan_path),
        "--zones", str(manifest_path),
        "--unit", unit_stem,
        "--mei", str(mei_path),
        "--threshold", str(threshold),
        "--breve-threshold", str(breve_threshold),
        "--json-out", str(flags_path),
    ]
    env = dict(os.environ)
    env["LC_NUMERIC"] = "C"
    env["PYTHONPATH"] = str(root / "scripts") + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
    except OSError as exc:
        return {
            "error": f"Failed to launch notehead_geometry subprocess for {unit_stem}: {exc}",
            "flagged_measure_count": 0,
            "flagged_measure_ids": [],
        }
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        return {
            "error": f"notehead_geometry exited rc={proc.returncode} for {unit_stem}: {' | '.join(err_tail)}",
            "flagged_measure_count": 0,
            "flagged_measure_ids": [],
        }
    try:
        data = json.loads(flags_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "error": f"Failed to read {flags_path}: {exc}",
            "flagged_measure_count": 0,
            "flagged_measure_ids": [],
        }
    return {
        "flags_json": str(flags_path),
        "threshold": data.get("threshold", threshold),
        "breve_threshold": data.get("breve_threshold", breve_threshold),
        "total_measures": int(data.get("total_measures", 0)),
        "flagged_measure_count": int(data.get("flagged_measure_count", 0)),
        "flagged_measure_ids": list(data.get("flagged_measure_ids") or []),
    }


def finalize_page_stage2(
    out_dir: Path,
    *,
    bsb_stem: str,
    unit_stem: str,
    page_num: int,
    current_mei: Path,
    history: list[dict[str, Any]],
    last_summary: dict[str, Any] | None,
    active_systems: list[int],
    noop_stopped_systems: set[int] | list[int],
    stage0_mei: Path,
    model: str,
    root: Path = REPO_ROOT,
    expected_context: dict[str, str] | None = None,
    position_check: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Commit the unit report and mark completed and incomplete MEIs distinctly."""
    out_dir = out_dir.absolute()
    receipt_path = out_dir / f"{unit_stem}_stage2_receipt.json"
    receipt_path.unlink(missing_ok=True)

    gate_passed = bool(last_summary and last_summary.get("gate_passed"))
    remaining_raw = list((last_summary or {}).get("systems_needing_retry") or [])
    noop_list = sorted(int(s) for s in noop_stopped_systems)
    converged = gate_passed and len(active_systems) == 0 and len(remaining_raw) == 0 and len(noop_list) == 0
    completed = gate_passed and len(active_systems) == 0

    if converged:
        stopped_reason = "clean"
    elif completed:
        stopped_reason = "noop_stop"
    elif len(active_systems) == 0 and not gate_passed:
        stopped_reason = "page_blocking_error"
    else:
        stopped_reason = "max_rounds"

    canonical_mei = out_dir / f"{unit_stem}_stage2.mei"
    incomplete_mei = out_dir / f"{unit_stem}_stage2_incomplete.mei"
    final_mei, stale_mei = (canonical_mei, incomplete_mei) if completed else (incomplete_mei, canonical_mei)
    if current_mei.absolute() == stale_mei:
        try:
            data = current_mei.read_bytes()
        finally:
            stale_mei.unlink(missing_ok=True)
    else:
        stale_mei.unlink(missing_ok=True)
        data = current_mei.read_bytes()
    atomic_write_bytes(final_mei, data)

    review_queue_path = out_dir / f"{unit_stem}_review_queue.json"
    review_queue_items: list[Any] = []
    src_queue = None
    if last_summary and last_summary.get("review_queue_json"):
        src_queue = Path(last_summary["review_queue_json"])
    elif history:
        label = f"iter{len(history)}"
        candidate = out_dir / f"{unit_stem}_{label}_review_queue.json"
        if candidate.is_file():
            src_queue = candidate
    if src_queue is not None and src_queue.is_file():
        try:
            loaded = json.loads(src_queue.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                review_queue_items = loaded
            elif isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                review_queue_items = loaded["items"]
        except (OSError, ValueError):
            review_queue_items = []
    atomic_write_json(review_queue_path, review_queue_items)

    final_report = {
        "bsb_stem": bsb_stem,
        "unit_id": unit_stem,
        "page": page_num,
        "rounds_executed": len(history),
        "converged": converged,
        "completed": completed,
        "stopped_reason": stopped_reason,
        "noop_stopped_systems": noop_list,
        "final_mei": str(final_mei),
        "final_summary": last_summary,
        "history": history,
        "review_queue_json": str(review_queue_path),
        "review_queue_count": len(review_queue_items),
    }
    if position_check is not None:
        final_report["position_check"] = position_check
    telemetry_path = None
    if telemetry is not None:
        telemetry_path = out_dir / f"{unit_stem}_stage2_telemetry.json"
        atomic_write_json(telemetry_path, telemetry)
        final_report["telemetry_json"] = str(telemetry_path)
        final_report["telemetry"] = compact_telemetry_summary(telemetry)
    report_path = out_dir / f"{unit_stem}_stage2_report.json"
    atomic_write_json(report_path, final_report)
    context = expected_context if expected_context is not None else stage2_context_fingerprints(stage0_mei, model, root=root)
    if context["input_sha256"] != sha256_file(root / stage0_mei) or context["model"] != model:
        raise ReceiptVerificationError(f"Stage 2 input or model changed during repair: {unit_stem}")
    artifacts = {"input": root / stage0_mei, "output": final_mei, "report": report_path, "review_queue": review_queue_path}
    if last_summary is not None:
        artifacts["gate"] = Path(last_summary["gate_json"])
    if position_check and position_check.get("flags_json"):
        artifacts["position_flags"] = Path(position_check["flags_json"])
    if telemetry_path is not None:
        artifacts["telemetry"] = telemetry_path
    status = {
        "clean": "verified", "noop_stop": "completed_with_review",
        "max_rounds": "incomplete", "page_blocking_error": "failed",
    }[stopped_reason]
    round_paths = []
    previous_hash = context["input_sha256"]
    for index, summary in enumerate(history, start=1):
        label = f"iter{index}"
        round_path = out_dir / f"{unit_stem}_{label}_receipt.json"
        recorded = verify_stage2_round_receipt(round_path, root=root)
        if (recorded["unit_id"] != unit_stem or recorded["round_label"] != label
                or recorded["input_sha256"] != previous_hash
                or json.loads((root / recorded["artifacts"]["summary"]["path"]).read_bytes()) != summary):
            raise ReceiptVerificationError(f"Stage 2 round does not match workflow history: {round_path}")
        round_paths.append(round_path)
        previous_hash = recorded["output_sha256"]
    if previous_hash != sha256_file(final_mei) or (history and last_summary != history[-1]):
        raise ReceiptVerificationError(f"Stage 2 final output or summary differs from round history: {unit_stem}")
    receipt = build_stage2_receipt(
        unit_id=unit_stem, artifacts=artifacts, status=status, root=root, context=context, rounds=round_paths,
    )
    write_receipt(receipt_path, receipt)
    return final_report


def compact_page_outcome(report: dict[str, Any], *, skipped: bool = False) -> dict[str, Any]:
    """Return a concise per-page summary dict for workflow stdout rollups."""
    last_summary = report.get("final_summary") or {}
    pos_chk = report.get("position_check") or {}
    out = {
        "bsb_stem": report["bsb_stem"],
        "unit_id": report.get("unit_id") or report["bsb_stem"],
        "page": report["page"],
        "skipped": skipped,
        "rounds_executed": report["rounds_executed"],
        "converged": report["converged"],
        "completed": report.get("completed", bool(report["converged"])),
        "stopped_reason": report.get("stopped_reason", "clean" if report["converged"] else "max_rounds"),
        "noop_stopped_systems": report.get("noop_stopped_systems", []),
        "final_mei": report["final_mei"],
        "blocking_errors": last_summary.get("blocking_error_count"),
        "camat_warnings": last_summary.get("camat_warning_count"),
        "lint_warnings": last_summary.get("musical_lint_warning_count"),
        "suppressed_retry_warnings": last_summary.get("suppressed_retry_warnings"),
        "remaining_retry_systems": last_summary.get("systems_needing_retry"),
        "review_queue_json": report.get("review_queue_json"),
        "review_queue_count": report.get("review_queue_count", last_summary.get("review_queue_count", 0)),
    }
    if pos_chk:
        out["position_flagged_count"] = pos_chk.get("flagged_measure_count", 0)
        out["position_flagged_ids"] = pos_chk.get("flagged_measure_ids", [])
    if report.get("telemetry") is not None:
        out["telemetry"] = report["telemetry"]
    if report.get("telemetry_json"):
        out["telemetry_json"] = report["telemetry_json"]
    return out
