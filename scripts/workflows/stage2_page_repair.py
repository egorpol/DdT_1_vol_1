"""Stage 2 closed-loop parallel vision repair workflow for a single Scheidt Tabulatura Nova page.

Run via Antigravity `run_workflow` with Args:
  {
    "page": 25,
    "stage0_dir": "validation/runs/pilot_a/stage0",
    "out_dir": "validation/runs/pilot_a/stage2",
    "max_rounds": 3,
    "model": "inherit"
  }

Each zone-system runs in parallel as a read-only multimodal vision agent inspecting
both full-system crops and full-resolution per-measure BSB facsimile crops, returning
strictly schema-validated patch ops / compact Voice DSL. A deterministic Python step
validates, merges, reconciles cross-system ties, gates (RELAX NG, Schematron,
LC_NUMERIC=C Verovio, CAMAT consistency, @accid.ges, Scheidt musical_lint), re-renders
Verovio crops, and automatically retries any system with errors, duration mismatches,
residual <space>/<artic>, or low confidence.
"""
import json
import subprocess
from pathlib import Path

ROOT = Path(WORKSPACES[0])
PYTHON = str(ROOT / ".venv" / "bin" / "python")

PAGE = args.get("page")
UNIT = args.get("unit")
STAGE0_DIR = ROOT / args.get("stage0_dir", "validation/runs/pilot_a/stage0")
OUT_DIR = ROOT / args.get("out_dir", "validation/runs/pilot_a/stage2")
MAX_ROUNDS = int(args.get("max_rounds", 3))
MODEL = args.get("model", "inherit")

manifest = json.loads((STAGE0_DIR / "stage0_manifest.json").read_text(encoding="utf-8"))
if UNIT:
    page_rec = next((p for p in manifest["pages"] if p.get("unit_id") == UNIT or p.get("bsb_stem") == UNIT), None)
    if page_rec is None:
        raise RuntimeError(f"Unit {UNIT!r} not found in {STAGE0_DIR / 'stage0_manifest.json'}")
    PAGE = int(page_rec["bsb_image_number"])
else:
    PAGE = int(PAGE if PAGE is not None else 25)
    page_rec = next((p for p in manifest["pages"] if int(p["bsb_image_number"]) == PAGE), None)
    if page_rec is None:
        raise RuntimeError(f"Page {PAGE} not found in {STAGE0_DIR / 'stage0_manifest.json'}")

if page_rec.get("alignment_needs_review") is True or page_rec.get("stage2_ready") is False:
    review = page_rec.get("alignment_review_json") or "the Stage 0 alignment diagnostics"
    raise RuntimeError(f"Unit {UNIT or PAGE} needs alignment review ({review}). Rerun Stage 0 with --alignment-override.")

OUT_DIR.mkdir(parents=True, exist_ok=True)
BSB_STEM = page_rec["bsb_stem"]
UNIT_STEM = page_rec.get("unit_id") or BSB_STEM
CURRENT_MEI = Path(page_rec["stage0_mei"])
BUNDLES_PATH = Path(page_rec["bundles_json"])

SYSTEM_REPAIR_SCHEMA = {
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
                    "ops": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                },
                "required": ["measure_id", "measure_n", "edit_mode", "confidence", "issues_found", "ops"],
            },
        },
        "system_notes": {"type": "string"},
    },
    "required": ["system", "measures", "system_notes"],
}

STANDING_INSTRUCTIONS = """You are a musicological MEI 5.1 engraver & OMR proofreader for a scholarly digital edition of Samuel Scheidt's Tabulatura Nova (DdT Vol. 1, ed. Max Seiffert, 1892, BSB bsb00023110).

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
- In triple proportion `C3` (`3/4`, e.g., *Couranten* SSWV 109–110), EVERY active layer in a full bar MUST sum to EXACTLY 3.0 quarter-notes (`2.`=3, `2`=2, `4.`=1.5, `4`=1, `8`=0.5, `16`=0.25). Incomplete anacrusis or cadence bars at section/repeat boundaries (e.g., 1.0 quarter pickup after `||:` or 2.0 quarter closing bar before `:||` / `||`) MUST preserve their exact printed duration (do NOT pad them to 3.0 quarters) and their printed barlines (`"left": "rptstart"`, `"right": "rptend"` / `"end"`).
- Full-measure silence: ALWAYS encode `"mRest"` (NOT `"r:breve"`, NOT `"mSpace"`, and NEVER `"r:1"` for a full `4/2` bar!) — both for whole-staff silence AND for a single silent polyphonic voice whose sibling voice plays on the same staff. If the facsimile prints TWO stacked whole-bar rests on one silent staff (e.g., Tenor and Bass both explicitly resting), encode `["mRest", "mRest"]`!
- Half-bar whole rests in `4/2` (covering beats 1–4 or beats 5–8): encode semantically as `"r:1"` (4 quarters).
- Voice count matches the facsimile in each passage/Versus (NEVER invent phantom silent voices that are not printed!): e.g., 4-voice fugues/Versus have Staff 1 L1=Soprano stems UP, L2=Alto stems DOWN; Staff 2 L1=Tenor stems UP, L2=Bass stems DOWN; 2-voice bicinia use 1 layer per staff; 3-voice passages use 1+2 or 2+1 layers matching the print. Do NOT use `<space>` or `<mSpace>` elements anywhere! If an active voice enters mid-bar, pad its opening with explicit printed rests (`r:2`, `r:4`, etc.) matching the facsimile.
- Open-score 3- and 4-staff canons (e.g., *Canones aliquot*): include ALL active staves (`"1"`, `"2"`, `"3"` or `"1"`, `"2"`, `"3"`, `"4"`) in `replace_measure_dsl`'s `staff_dsl` dict, typically 1 monophonic layer per staff! Notice raw OMR misread `C1` clefs as `G2`, so EVERY note on a `C1` staff is likely shifted in raw OMR — read every single pitch directly from the zoomed BSB measure crop against the `C1` landmarks above! Ignore printed lyrics, segno marks (`𝄋`), and parenthesized editorial `(♭)` above the staff during Stage 2 (they are attached deterministically in a dedicated post-Stage-2 pass); focus 100% on exact pitches, written accidentals, rhythms, dots, rests, beams, ties, fermatas, and barlines (`rptend`, `dbl`, `end`).
- Barlines: check the right barline at every section/Versus/work ending (e.g. `"right": "dbl"` or `"right": "end"` or `"right": "rptend"`) and include `"right"` in `replace_measure_dsl` whenever Stage 0 missed or misread a double/repeat/final barline!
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
1. PREFERRED for any bar with >2 errors, swapped voices, missing voice layers, phantom `<space>`/`<mSpace>`, or stray `<artic>`:
   `{"op": "replace_measure_dsl", "measure_id": "<mid>", "staff_dsl": {"1": ["<L1 DSL>", "<L2 DSL>"], "2": ["<L1 DSL>", "<L2 DSL>"]}}`
   (Use a 1-element list like `["mRest"]` when a staff has only 1 layer. Optional `"right": "dbl"|"end"|"rptend"|"rptboth"|"single"` and/or `"left": "rptstart"|"single"` only if changing barlines; optional `"metcon": "false"` on intentional incomplete anacrusis/closing bars.)
2. Single-layer rewrite:
   `{"op": "replace_layer_dsl", "measure_id": "<mid>", "staff_n": "1", "layer_n": "2", "dsl": "<DSL>"}`
3. Surgical typed ops (use ONLY when the bar already has clean layers, zero `<space>`, zero stray `<artic>`, and needs <=2 pinpoint fixes):
   - `{"op": "set_pitch", "note_id": "<id>", "pname": "f", "oct": 4}` (optional `"accid": "s"|"f"|"n"|null`)
   - `{"op": "set_dur", "event_id": "<id>", "dur": "2", "dots": 0}`
   - `{"op": "set_accid", "note_id": "<id>", "accid": "s"|"f"|"n"|null}`
   - `{"op": "set_cross_staff", "event_ids": ["<id1>", "<id2>"], "staff_n": "2", "stem_dir": "up"}` (optional `"ploc"`, `"oloc"` for rests)
   - `{"op": "replace_with_mrest", "measure_id": "<mid>", "staff_n": "2"}`
   - `{"op": "add_tie", "startid": "<id1>", "endid": "<id2>"}`
   - `{"op": "remove_tie", "startid": "<id1>", "endid": "<id2>"}`
   - `{"op": "delete_event", "event_id": "<id>"}`
   - `{"op": "add_slur", "startid": "<id1>", "endid": "<id2>", "staff_n": "1", "curvedir": "above"|"below"}`
   - `{"op": "remove_slur", "slur_id": "<id>"}`
   - `{"op": "add_dir", "measure_id": "<mid>", "staff_n": "1", "tstamp": "1", "place": "above"|"below", "text": "Imitatio Violistica."}`
   - `{"op": "add_fermata", "measure_id": "<mid>", "staff_n": "1", "startid": "<id>"}`

DSL TOKEN SYNTAX QUICK REFERENCE:
- Note: `[~]<a-g>[#|b|n|##|bb]<0-8>:<dur>[.|..][~][@s1|@s2][@fermata][:up|:down]`
  Valid `<dur>`: `long`, `breve`, `1`, `2`, `4`, `8`, `16`, `32`, `64`.
- Rest: `r:<dur>[.|..][@s1|@s2][@fermata]` or `mRest[@fermata]`
- Beam: `[c4:8 d4:8 e4:8 f4:8]`
- Tuplet: `[tuplet(3:2)[a4:8 bb4:8 c5:8]]` (beamed triplet = 1 quarter), `[tuplet(6:4)[d5:16 c5:16 d5:16 c5:16 b4:16 c5:16]]` (beamed sextuplet = 1 quarter), or unbeamed sesquialtera/quarter-note triplets where each half-bar (= 2.0 quarters) holds 3 triplet quarters: `tuplet(3:2)[r:4 c4:4 d4:4]`, `tuplet(3:2)[a4:2 d4:4]`, or a single dotted half occupying a triplet half-bar `tuplet(3:2)[d3:2.]` (note: a resting half-bar uses normal `r:2`, while a sounding dotted half against triplets uses `tuplet(3:2)[d3:2.]` so the bar sums to exact 4.0 quarters). When a bar prints `3` on beat 1 and continues in triplets/sextuplets, encode EVERY triplet group with `tuplet(3:2)` or `tuplet(6:4)` so the bar sums to exact 4.0 quarters!
- Chord: `(d4 f#4):2`
- Mid-bar clef: `clef(G2)`, `clef(F4)`, `clef(C3)`, `clef(C4)`

DOUBLE-CHECK ARITHMETIC BEFORE CALLING `finish`:
Before emitting any `replace_measure_dsl` or `replace_layer_dsl`, mentally sum the quarter-note duration of EVERY layer in EVERY measure and confirm each equals 8.0 (in `4/2`), 4.0 (in `4/4`), 6.0 (in `6/4`), or 3.0 (in `3/4`; except explicit incomplete anacrusis/closing bars at section/repeat boundaries)!
"""


def build_round1_prompt(bundle: dict) -> str:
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
    lines.append("")
    lines.append(f"INCOMING RUNNING STATE: {json.dumps(bundle['incoming_state'])}")
    if bundle.get("kritische_bemerkungen"):
        lines.append(f"SEIFFERT KRITISCHE BEMERKUNGEN ON THIS SYSTEM: {json.dumps(bundle['kritische_bemerkungen'], ensure_ascii=False)}")
    lines.append("")
    lines.append("CURRENT STAGE-0 MEASURE DIGESTS:")
    for m in bundle["measures"]:
        digest = {
            "measure_n": m["measure_n"],
            "measure_id": m["measure_id"],
            **{field: m.get(field) for field in (
                "is_placeholder", "omr_dropped", "omr_merged_source", "omr_merged_continuation",
                "paired_measure_id", "alignment_op",
            )},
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


def build_retry_prompt(bundle: dict, reasons: list[str], round_num: int) -> str:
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
            **{field: m.get(field) for field in (
                "is_placeholder", "omr_dropped", "omr_merged_source", "omr_merged_continuation",
                "paired_measure_id", "alignment_op",
            )},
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
        "Remember: verify every layer sums to 8.0 quarters in 4/2, 4.0 in 4/4, 6.0 in 6/4, or 3.0 in 3/4 (except intentional incomplete anacrusis/closing bars), zero <space>/<mSpace>, zero stray <artic>."
    )
    return "\n".join(lines)


def run_apply_and_gate(base_mei: Path, edits_by_sys: dict, round_label: str) -> dict:
    edits_path = OUT_DIR / f"{UNIT_STEM}_{round_label}_edits.json"
    edits_path.write_text(json.dumps(edits_by_sys, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    out_mei = OUT_DIR / f"{UNIT_STEM}_{round_label}.mei"
    cmd = [
        PYTHON,
        str(ROOT / "scripts" / "stage2_apply_and_gate.py"),
        "--page", str(PAGE),
        "--stage0-dir", str(STAGE0_DIR),
        "--base-mei", str(base_mei),
        "--system-edits-json", str(edits_path),
        "--out-mei", str(out_mei),
        "--out-dir", str(OUT_DIR),
        "--round-label", round_label,
    ]
    if UNIT:
        cmd.extend(["--unit", str(UNIT)])
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"stage2_apply_and_gate.py failed ({round_label}, rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    summary_path = OUT_DIR / f"{UNIT_STEM}_{round_label}_summary.json"
    return json.loads(summary_path.read_text(encoding="utf-8"))


# Create persistent per-system agents so retries keep full memory of inspecting the BSB scans.
bundles = json.loads(BUNDLES_PATH.read_text(encoding="utf-8"))
sys_agents = {
    b["system"]: agent(
        STANDING_INSTRUCTIONS,
        schema=SYSTEM_REPAIR_SCHEMA,
        role=f"Sys {b['system']} Vision Editor ({UNIT_STEM})",
        model=MODEL,
    )
    for b in bundles
}

history = []
active_systems = [b["system"] for b in bundles]
current_mei = CURRENT_MEI
current_bundles = {b["system"]: b for b in bundles}
last_summary = None

for round_num in range(1, MAX_ROUNDS + 1):
    round_label = f"iter{round_num}"
    phase(f"Stage 2 Round {round_num} ({len(active_systems)} system(s))")
    log(f"Launching parallel vision repair for systems: {active_systems}")

    if round_num == 1:
        results = await parallel(
            active_systems,
            lambda s: sys_agents[s](build_round1_prompt(current_bundles[s])),
        )
    else:
        reasons_map = last_summary["retry_reasons"]
        results = await parallel(
            active_systems,
            lambda s: sys_agents[s](build_retry_prompt(current_bundles[s], reasons_map.get(str(s), []), round_num)),
        )

    edits_by_sys = {str(s): res for s, res in zip(active_systems, results)}
    summary = run_apply_and_gate(current_mei, edits_by_sys, round_label)
    history.append(summary)
    last_summary = summary

    log(
        f"Round {round_num} gate: passed={summary['gate_passed']} "
        f"blocking={summary['blocking_error_count']} "
        f"camat_warn={summary['camat_warning_count']} "
        f"lint_warn={summary['musical_lint_warning_count']} "
        f"patch_errs={len(summary['patch_errors'])} "
        f"retry_systems={summary['systems_needing_retry']}"
    )

    current_mei = Path(summary["out_mei"])
    updated_bundles = json.loads(Path(summary["bundles_json"]).read_text(encoding="utf-8"))
    current_bundles = {b["system"]: b for b in updated_bundles}
    active_systems = summary["systems_needing_retry"]
    if not active_systems and summary["gate_passed"]:
        log(f"Converged cleanly after Round {round_num}!")
        break

# Copy final Stage 2 MEI to canonical filename.
final_mei = OUT_DIR / f"{UNIT_STEM}_stage2.mei"
final_mei.write_text(current_mei.read_text(encoding="utf-8"), encoding="utf-8")

final_report = {
    "bsb_stem": BSB_STEM,
    "unit_id": UNIT_STEM,
    "page": PAGE,
    "rounds_executed": len(history),
    "converged": (len(active_systems) == 0 and bool(last_summary and last_summary["gate_passed"])),
    "final_mei": str(final_mei),
    "final_summary": last_summary,
    "history": history,
}
(OUT_DIR / f"{UNIT_STEM}_stage2_report.json").write_text(
    json.dumps(final_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
)
print(json.dumps({
    "bsb_stem": BSB_STEM,
    "unit_id": UNIT_STEM,
    "rounds_executed": len(history),
    "converged": final_report["converged"],
    "final_mei": str(final_mei),
    "blocking_errors": last_summary["blocking_error_count"] if last_summary else None,
    "camat_warnings": last_summary["camat_warning_count"] if last_summary else None,
    "lint_warnings": last_summary["musical_lint_warning_count"] if last_summary else None,
    "remaining_retry_systems": last_summary["systems_needing_retry"] if last_summary else None,
}, indent=2))
