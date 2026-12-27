"""Stage 3 parallel adversarial half-page visual audit workflow for Scheidt Tabulatura Nova.

Run via Antigravity `run_workflow` with Args:
  {
    "stage3_dir": "validation/runs/part1_10_ach_du_feiner_reiter/stage3",
    "pages": [79, 80, 81, 82, 83, 84],
    "work_context": "Part I No. 10: Cantio Belgica: Ach du feiner Reiter (SSWV 111)...",
    "mode": "blind",
    "out_filename": "stage3_blind_readings.json",
    "model": "inherit"
  }

Optional `slices` arg overrides automatic balanced half-page splitting:
  [{"page": 79, "systems": [1, 2, 3]}, {"page": 79, "systems": [4, 5, 6, 7]}, ...]

Default ``mode="blind"`` asks the auditor to transcribe every bar independently from
the BSB facsimile. ``mode="anchored"`` preserves the legacy Stage-2-aware findings audit.
"""
import asyncio
import inspect
import json
import math
import re
import sys
import time
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from build_stage3_audit_packet import validate_blind_audit_packet
from edition_pipeline.checkpoints import (
    assert_unique_checkpoint_keys,
    checkpoint_path_for,
    load_valid_stage_checkpoint,
    slice_checkpoint_key,
    write_stage_checkpoint,
)
from edition_pipeline.edition_config import load_edition_config
from edition_pipeline.fingerprints import normalize_repo_path, sha256_file, sha256_json, sha256_text
from edition_pipeline.receipts import atomic_write_json, build_stage3a_receipt, write_receipt
from edition_pipeline.telemetry import (
    aggregate_telemetry_records,
    build_child_call_record,
    compact_telemetry_summary,
    count_prompt_images,
    extract_markdown_png_paths,
    extract_packet_image_map,
    read_agent_tokens,
    utc_now,
)

EDITION_CONFIG = load_edition_config(ROOT)

STAGE3_DIR = ROOT / args["stage3_dir"]
PAGES = [int(p) for p in args.get("pages", [])]
UNITS = list(args.get("units", []))
WORK_CONTEXT = str(args.get("work_context", EDITION_CONFIG.edition.display_name))
MODE = str(args.get("mode", "blind"))
if MODE not in ("blind", "anchored"):
    raise RuntimeError(f"Unsupported Stage 3a mode: {MODE!r}")
_DEFAULT_OUT = "stage3_blind_readings.json" if MODE == "blind" else "stage3_audit_findings.json"
OUT_FILENAME = str(args.get("out_filename", _DEFAULT_OUT))
MODEL = str(args.get("model", "inherit"))
MODEL_REVISION = args.get("model_revision")
EXPLICIT_SLICES = args.get("slices")
STAGE2_DIR = (ROOT / args["stage2_dir"]) if args.get("stage2_dir") else None
RESUME = bool(args.get("resume", True))
MAX_PARALLEL_SLICES = int(args.get("max_parallel_slices", 0))
TELEMETRY_FILENAME = str(args.get("telemetry_filename", "stage3a_telemetry.json"))
try:
    TOKENS_USED_FN = tokens_used
except NameError:
    TOKENS_USED_FN = None
try:
    PARENT_CONVERSATION_ID = CONVERSATION_ID
except NameError:
    PARENT_CONVERSATION_ID = None
try:
    PARENT_STEP_INDEX = STEP_INDEX
except NameError:
    PARENT_STEP_INDEX = None
try:
    BudgetExceeded
except NameError:
    class BudgetExceeded(Exception):
        pass

AUDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "bsb_stem": {"type": "string"},
        "page": {"type": "integer"},
        "systems_audited": {"type": "array", "items": {"type": "integer"}},
        "bars_checked": {"type": "integer"},
        "page_edge_ties": {
            "type": "object",
            "properties": {
                "m1_incoming": {"type": "array", "items": {"type": "string"}},
                "last_bar_outgoing": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["m1_incoming", "last_bar_outgoing"],
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "system": {"type": "integer"},
                    "measure_n": {"type": "string"},
                    "measure_id": {"type": "string"},
                    "staff": {"type": "string"},
                    "layer": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                    "category": {
                        "type": "string",
                        "enum": [
                            "pitch",
                            "octave",
                            "accidental",
                            "rhythm",
                            "tuplet",
                            "rest",
                            "tie",
                            "slur",
                            "beam",
                            "voice_layer",
                            "clef",
                            "barline",
                            "cross_staff",
                            "heading_or_dir",
                            "fingering",
                            "other",
                        ],
                    },
                    "description": {"type": "string"},
                    "suggested_dsl_or_fix": {"type": "string"},
                },
                "required": [
                    "system",
                    "measure_n",
                    "measure_id",
                    "staff",
                    "layer",
                    "severity",
                    "category",
                    "description",
                    "suggested_dsl_or_fix",
                ],
            },
        },
        "summary": {"type": "string"},
    },
    "required": [
        "bsb_stem",
        "page",
        "systems_audited",
        "bars_checked",
        "page_edge_ties",
        "findings",
        "summary",
    ],
}

BLIND_AUDIT_SCHEMA = {
    "type": "object",
    "properties": {
        "bsb_stem": {"type": "string"},
        "page": {"type": "integer"},
        "systems_audited": {"type": "array", "items": {"type": "integer"}},
        "bars_checked": {"type": "integer"},
        "page_edge_ties": {
            "type": "object",
            "properties": {
                "m1_incoming": {"type": "array", "items": {"type": "string"}},
                "last_bar_outgoing": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["m1_incoming", "last_bar_outgoing"],
        },
        "measures": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "system": {"type": "integer"},
                    "measure_n": {"type": "string"},
                    "measure_id": {"type": "string"},
                    "staff_dsl": {"type": "object"},
                    "right_barline": {"type": ["string", "null"]},
                    "left_barline": {"type": ["string", "null"]},
                    "metcon": {"type": ["string", "null"]},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "doubts": {"type": "array", "items": {"type": "string"}},
                    "non_dsl_notes": {"type": "array", "items": {"type": "string"}},
                },
                "required": [
                    "system",
                    "measure_n",
                    "measure_id",
                    "staff_dsl",
                    "right_barline",
                    "left_barline",
                    "metcon",
                    "confidence",
                    "doubts",
                    "non_dsl_notes",
                ],
            },
        },
        "summary": {"type": "string"},
    },
    "required": [
        "bsb_stem",
        "page",
        "systems_audited",
        "bars_checked",
        "page_edge_ties",
        "measures",
        "summary",
    ],
}

AUDITOR_PROTOCOL = """You are an independent, adversarial Stage 3 musicological visual auditor for a scholarly MEI 5.1 edition of {composer}'s {edition_title} ({source_label}).

WORK CONTEXT:
{work_context}

STRICT AUDIT PROTOCOL:
1. You are READ-ONLY. Never modify files or run shell commands. Use `read_file` to inspect PNG crops, then return strict JSON via `finish`.
2. Inspect EVERY system in your assigned slice:
   - Read BOTH the BSB Facsimile System PNG AND the Stage-2 Verovio System PNG side by side.
   - Read EVERY individual Zoomed BSB PNG in your slice at full native resolution (and the Zoomed Stage-2 Verovio PNG whenever comparing dense passages, accidentals, ledger lines, chords, or polyphony).
3. Audit EVERY SINGLE MEASURE, even when `stage2_edit_mode="none"`. Do NOT trust Stage 2!
4. Check systematically:
   - **Pitch & Octave**: Verify every notehead against the active clef (`G2`, `F4`, `C3`, `C4`), especially ledger lines, chords, voice crossings, mid-bar clef changes, and cross-staff notes (`@s1` / `@s2`).
   - **Accidentals**: Verify every printed `#`, `b`, `n` in the 1892 BSB print is present in the DSL and no unprinted accidental was hallucinated.
   - **Rhythm, Dots & Tuplets**: Verify every duration, augmentation dot, beam/flag count (8th vs 16th vs 32nd), and tuplet subdivision.
   - **Rests & Voices**: Verify active voice count matches the print (no dropped voices, no phantom voices, `<mRest/>` for full-bar silence, stacked `["mRest", "mRest"]` when two whole-bar rests are printed on one silent staff, no unprinted visible rests vs diplomatic `<space/>`).
   - **Ties & Slurs**: Verify intra-bar, cross-bar, cross-system, and page-edge ties. If your slice includes `m.1` of the page, record any incoming tie from the previous page in `page_edge_ties.m1_incoming`; if it includes the last bar of the page, record any outgoing tie to the next page in `page_edge_ties.last_bar_outgoing` (otherwise `[]`).
   - **Beams, Stems, Cross-Staff, Fermatas & Barlines**: Verify printed beam groupings, fermatas, double barlines (`dbl`), repeat barlines (`rptend`, `rptstart`, `rptboth`), final barline (`end`), and invisible split-bar barlines (`right="invis"`).
   - **Ignore**: Purely cosmetic Verovio vertical/horizontal rest placement overlaps (fixed deterministically after Stage 3 by `scripts/fix_rest_placements.py`), cautionary meter signatures before mid-page `<scoreDef>`, and top-of-variation headings that `assemble_work_mei.py` injects (though DO report missing slurs, fermatas, repeat barlines, mid-bar clefs, or genuine non-heading directions like `Applicatio:` / `etc.` as `minor` notes if absent).
5. For every REAL discrepancy, verify against the zoomed BSB PNG first (no false positives!), cite exact beat/staff/layer/pitch, and provide an exact verified replacement DSL or surgical fix in `suggested_dsl_or_fix` (confirming layer duration sums match the active meter). If the slice matches the 1892 BSB print faithfully, return `findings: []`.
"""

BLIND_AUDITOR_PROTOCOL = """You are an independent, blind Stage 3a musicological visual auditor for a scholarly MEI 5.1 edition of {composer}'s {edition_title} ({source_label}).

WORK CONTEXT:
{work_context}

STRICT BLIND AUDIT PROTOCOL:
1. You are READ-ONLY. Never modify files or run shell commands. Use `read_file` to inspect PNG crops, then return strict JSON via `finish`.
2. You are given ONLY BSB facsimile crops. Do NOT expect Stage-2 Verovio renders or Stage-2 DSL.
3. For EVERY system, first read printed system-initial clefs directly from `facs_system_png`. Treat `incoming_state` only as a fallback for meter or key signature when those are not reprinted at the system start.
4. Transcribe EVERY measure independently in Voice DSL from its zoomed BSB crop (`facs_measure_png`). Read pitches against the active clef, including mid-bar clef changes.
5. Record non-DSL printed elements (slurs, directions, fermatas, headings, fingerings) in `non_dsl_notes`. Record uncertainties (smudges, ambiguous accidentals/ties/clefs) in `doubts`.
6. If your slice includes the first measure of the page, record incoming ties from the previous page in `page_edge_ties.m1_incoming`; if it includes the last bar, record outgoing ties in `page_edge_ties.last_bar_outgoing` (otherwise `[]`).
7. Return one `measures[]` entry per bar in the slice, with `staff_dsl` mapping staff numbers to layer DSL lists, plus barlines, metcon, confidence, doubts, and non_dsl_notes.

VOICE DSL & ENCODING CONVENTIONS (follow strictly so your reading compiles and compares cleanly):
- Note token: `[~]<a-g>[#|b|n|##|bb]<0-8>:<dur>[.|..][~][@s1|@s2][@fermata]`
- Valid `<dur>` tokens ONLY: `long`, `breve`, `1`, `2`, `4`, `8`, `16`, `32`, `64` (NEVER abbreviate `breve` as `br`!).
- Rests: `r:<dur>[.|..][@s1|@s2][@fermata]`. Full-measure silence MUST be `mRest` (NEVER `r:breve` or `r:br`!).
- Beams, chords, tuplets, mid-bar clefs: `[c4:8 d4:8]`, `(d4 f#4):2`, `tuplet(3:2)[a4:8 bb4:8 c5:8]`, `clef(C3)`.
- Written-only accidentals: include `#`, `b`, or `n` ONLY when an accidental glyph is visibly printed right before that notehead in the facsimile! Do NOT repeat bar-carried accidentals or key-signature accidentals on later notes.
- Ties: intra-bar `g4:2~ g4:8`; outgoing cross-bar tie across right barline = trailing `~` (`d4:2~`); incoming cross-bar tie across left barline = leading `~` (`~d4:2`).
- Barlines & metcon: emit `right_barline: null` for ordinary single barlines (use `"dbl"`, `"end"`, `"rptend"`, `"rptboth"`, or `"invis"` only when non-default); `left_barline: null` unless `"rptstart"`; `metcon: null` for normal metrical bars (`"false"` only for incomplete/split/`long` bars).
- Clef landmarks: `G2` lines `e4 g4 b4 d5 f5`; `F4` lines `g2 b2 d3 f3 a3`; `C1` lines `c4 e4 g4 b4 d5`; `C3` (middle line = `c4`) lines `f3 a3 c4 e4 g4`, spaces `g3 b3 d4 f4`; `C4` lines `d3 f3 a3 c4 e4`.
"""


def parse_system_numbers(packet_text: str) -> list[int]:
    return [int(m.group(1)) for m in re.finditer(r"^## System (\d+)\b", packet_text, flags=re.M)]


def extract_systems_from_packet(packet_text: str, systems: list[int]) -> str:
    parts = re.split(r"(?=^## System \d+\b)", packet_text, flags=re.M)
    header = parts[0].strip()
    wanted = set(systems)
    selected = [header]
    found: set[int] = set()
    for part in parts[1:]:
        m = re.match(r"^## System (\d+)\b", part)
        if m:
            sys_no = int(m.group(1))
            if sys_no in wanted:
                selected.append(part.strip())
                found.add(sys_no)
    missing = sorted(wanted - found)
    if missing:
        raise RuntimeError(f"Requested system(s) {missing} not found in audit packet")
    return "\n\n".join(selected)


def build_slices() -> list[dict]:
    if EXPLICIT_SLICES:
        out = []
        for sl in EXPLICIT_SLICES:
            p = int(sl["page"])
            printed = EDITION_CONFIG.printed_page(p)
            sys_list = [int(s) for s in sl["systems"]]
            u = sl.get("unit")
            out.append({
                "page": p,
                "unit": u,
                "printed_page": printed,
                "systems": sys_list,
                "label": f"{u or f'p.{printed}'} Sys {sys_list[0]}-{sys_list[-1]}",
            })
        return out

    if UNITS:
        out = []
        for u_spec in UNITS:
            u = u_spec["unit"] if isinstance(u_spec, dict) else str(u_spec)
            p = int(u_spec["page"]) if isinstance(u_spec, dict) else 0
            pkt_path = STAGE3_DIR / f"stage3_audit_packet_{u}.md"
            if not pkt_path.is_file():
                raise FileNotFoundError(f"Missing Stage 3 audit packet: {pkt_path}")
            pkt_text = pkt_path.read_text(encoding="utf-8")
            if p == 0:
                m_p = re.search(r"\(p\.\s*(-?\d+),", pkt_text)
                p = EDITION_CONFIG.image_number_from_printed(int(m_p.group(1))) if m_p else 0
            sys_nums = parse_system_numbers(pkt_text)
            if not sys_nums:
                raise RuntimeError(f"No systems found in {pkt_path}")
            if len(sys_nums) <= 4:
                groups = [sys_nums]
            else:
                mid = math.ceil(len(sys_nums) / 2)
                groups = [sys_nums[:mid], sys_nums[mid:]]
            for grp in groups:
                out.append({
                    "page": p,
                    "unit": u,
                    "printed_page": EDITION_CONFIG.printed_page(p),
                    "systems": grp,
                    "label": f"{u} Sys {grp[0]}-{grp[-1]}",
                })
        return out

    if not PAGES:
        raise RuntimeError("Either `pages`, `units`, or `slices` must be provided in args")

    out = []
    for p in PAGES:
        pkt_path = STAGE3_DIR / f"stage3_audit_packet_{p:0{EDITION_CONFIG.source.page_digits}d}.md"
        if not pkt_path.is_file():
            raise FileNotFoundError(f"Missing Stage 3 audit packet: {pkt_path}")
        sys_nums = parse_system_numbers(pkt_path.read_text(encoding="utf-8"))
        if not sys_nums:
            raise RuntimeError(f"No systems found in {pkt_path}")
        if len(sys_nums) <= 4:
            groups = [sys_nums]
        else:
            mid = math.ceil(len(sys_nums) / 2)
            groups = [sys_nums[:mid], sys_nums[mid:]]
        printed = EDITION_CONFIG.printed_page(p)
        for grp in groups:
            out.append({
                "page": p,
                "printed_page": printed,
                "systems": grp,
                "label": f"p.{printed} Sys {grp[0]}-{grp[-1]}",
            })
    return out


SLICES = build_slices()
ACTIVE_SCHEMA = BLIND_AUDIT_SCHEMA if MODE == "blind" else AUDIT_SCHEMA
PROTOCOL = BLIND_AUDITOR_PROTOCOL if MODE == "blind" else AUDITOR_PROTOCOL
SYSTEM_INSTRUCTIONS = PROTOCOL.format(
    work_context=WORK_CONTEXT, composer=EDITION_CONFIG.edition.composer,
    edition_title=EDITION_CONFIG.edition.title, source_label=EDITION_CONFIG.edition.source_label,
)

phase(f"Stage 3 Parallel Visual Audit ({MODE}, {len(SLICES)} slice(s))")
log("Slices: " + ", ".join(sl["label"] for sl in SLICES))


def packet_for(sl: dict) -> Path:
    unit = sl.get("unit")
    return STAGE3_DIR / (f"stage3_audit_packet_{unit}.md" if unit else f"stage3_audit_packet_{sl['page']:0{EDITION_CONFIG.source.page_digits}d}.md")


def audit_prompt(sl: dict) -> str:
    page = sl["page"]
    unit = sl.get("unit")
    stem = unit or EDITION_CONFIG.page_stem(page)
    packet_path = packet_for(sl)
    slice_md = extract_systems_from_packet(packet_path.read_text(encoding="utf-8"), sl["systems"])
    if MODE == "blind":
        task = (
            f"Perform a thorough BLIND Stage 3a visual transcription of {stem} "
            f"(printed p. {sl['printed_page']}, Systems {sl['systems'][0]}–{sl['systems'][-1]}).\n\n"
            f"Inspect EVERY BSB facsimile system PNG and EVERY zoomed measure BSB PNG listed below via `read_file`, "
            f"transcribe every bar independently in Voice DSL, and return strict JSON via `finish`.\n\n"
        )
    else:
        task = (
            f"Perform a thorough adversarial Stage 3 visual audit of {stem} "
            f"(printed p. {sl['printed_page']}, Systems {sl['systems'][0]}–{sl['systems'][-1]}).\n\n"
            f"Inspect EVERY system PNG pair and EVERY zoomed measure BSB PNG listed below via `read_file`, "
            f"compare against the Stage-2 Verovio renders and DSL, and return strict JSON via `finish`.\n\n"
        )
    return f"{SYSTEM_INSTRUCTIONS}\n\n{task}{slice_md}"


receipt_path = STAGE3_DIR / "stage3a_audit_receipt.json"
receipt_path.unlink(missing_ok=True)
CHECKPOINT_DIR = STAGE3_DIR / str(args.get("checkpoint_dir") or "checkpoints/stage3a")
CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
packet_paths = sorted({packet_for(sl) for sl in SLICES})
if MODE == "blind":
    for path in packet_paths:
        validate_blind_audit_packet(path.read_text(encoding="utf-8"))
packet_hashes = {path: sha256_file(path) for path in packet_paths}
prompts = [audit_prompt(sl) for sl in SLICES]
workflow_t0 = time.monotonic()

SLICE_KEYS = []
for sl in SLICES:
    stem = sl.get("unit") or EDITION_CONFIG.page_stem(int(sl["page"]))
    SLICE_KEYS.append(slice_checkpoint_key(stem, sl["systems"]))
assert_unique_checkpoint_keys(SLICE_KEYS)

REQUIRED_RESULT_KEYS = set(ACTIVE_SCHEMA["required"])
_MEASURE_ID_RE = re.compile(r"^### m\.[^\n]*\(`([^`]+)`", re.M)


def slice_stem(sl: dict) -> str:
    return sl.get("unit") or EDITION_CONFIG.page_stem(int(sl["page"]))


def slice_markdown(sl: dict) -> str:
    return extract_systems_from_packet(packet_for(sl).read_text(encoding="utf-8"), sl["systems"])


def slice_image_paths(sl: dict) -> list[str]:
    image_map = extract_packet_image_map(slice_markdown(sl))
    paths = []
    for values in image_map.values():
        paths.extend(values)
    if not paths:
        paths = extract_markdown_png_paths(slice_markdown(sl))
    return paths


def image_hashes_for(paths: list[str]) -> dict:
    out = {}
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute():
            path = (ROOT / raw)
        norm = normalize_repo_path(path, ROOT)
        if path.is_file():
            out[norm] = sha256_file(path)
        else:
            out[norm] = {"missing": norm}
    return out


def expected_slice_measure_ids(sl: dict) -> list[str]:
    return _MEASURE_ID_RE.findall(slice_markdown(sl))


def validate_stage3a_result(result: dict, sl: dict) -> None:
    if not isinstance(result, dict):
        raise RuntimeError("Stage 3a child result is not an object")
    expected_stem = slice_stem(sl)
    if result.get("bsb_stem") != expected_stem:
        raise RuntimeError(f"Stage 3a result bsb_stem {result.get('bsb_stem')!r} != {expected_stem!r}")
    if sorted(int(s) for s in (result.get("systems_audited") or [])) != sorted(int(s) for s in sl["systems"]):
        raise RuntimeError("Stage 3a result systems_audited does not match the slice")
    if MODE == "blind":
        expected = expected_slice_measure_ids(sl)
        got = [str(m.get("measure_id") or "") for m in (result.get("measures") or []) if isinstance(m, dict)]
        missing = [mid for mid in expected if mid not in got]
        if missing:
            raise RuntimeError(f"Stage 3a blind result missing measure_id(s): {missing}")


async def invoke_child(handle, prompt: str):
    if inspect.isawaitable(handle):
        return await handle
    if callable(handle):
        inner = handle(prompt)
        if inspect.isawaitable(inner):
            return await inner
        return inner
    raise TypeError("child agent handle is neither awaitable nor callable")


fingerprints = []
slice_image_hash_maps = []
for i, sl in enumerate(SLICES):
    packet_path = packet_for(sl)
    hashes = image_hashes_for(slice_image_paths(sl))
    slice_image_hash_maps.append(hashes)
    fp = {
        "mode": MODE,
        "model": MODEL,
        "work_context": WORK_CONTEXT,
        "slice": {
            "page": sl["page"],
            "unit": sl.get("unit"),
            "printed_page": sl["printed_page"],
            "systems": sl["systems"],
            "label": sl["label"],
        },
        "prompt_sha256": sha256_text(prompts[i]),
        "schema_sha256": sha256_json(ACTIVE_SCHEMA),
        "packet_path": normalize_repo_path(packet_path, ROOT),
        "packet_sha256": packet_hashes[packet_path],
        "image_hashes": hashes,
    }
    if MODEL_REVISION is not None:
        fp["model_revision"] = MODEL_REVISION
    fingerprints.append(fp)

results_by_index: dict[int, dict] = {}
telemetry_by_index: dict[int, dict] = {}
pending_indices: list[int] = []
slices_resumed = 0
if RESUME:
    for i, key in enumerate(SLICE_KEYS):
        ckpt, reason = load_valid_stage_checkpoint(
            checkpoint_path_for(CHECKPOINT_DIR, key),
            stage="stage3a",
            key=key,
            expected_fingerprint=fingerprints[i],
            required_result_keys=REQUIRED_RESULT_KEYS,
        )
        if ckpt is not None:
            try:
                validate_stage3a_result(ckpt["result"], SLICES[i])
            except Exception as exc:
                log(f"Invalidated checkpoint {SLICE_KEYS[i]}: {exc}")
                pending_indices.append(i)
                continue
            results_by_index[i] = ckpt["result"]
            original = ckpt["telemetry"]
            telemetry_by_index[i] = build_child_call_record(
                stage="stage3a",
                unit_id=SLICE_KEYS[i],
                scope_id=SLICE_KEYS[i],
                round_label="slice",
                role=original.get("role") or f"Stage 3 Auditor ({SLICES[i]['label']})",
                model=original.get("model") or MODEL,
                model_revision=original.get("model_revision"),
                conversation_id=original.get("conversation_id"),
                parent_conversation_id=original.get("parent_conversation_id") or PARENT_CONVERSATION_ID,
                parent_step_index=original.get("parent_step_index") if original.get("parent_step_index") is not None else PARENT_STEP_INDEX,
                tokens={"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False},
                image_count=0,
                image_breakdown={},
                wall_seconds=0.0,
                started_utc=original.get("started_utc"),
                finished_utc=original.get("finished_utc"),
                status="resumed",
                resumed_from_checkpoint=True,
                original_telemetry=original,
            )
            slices_resumed += 1
            log(f"Resumed slice {SLICE_KEYS[i]} from checkpoint")
        else:
            if reason and reason != "checkpoint file missing":
                log(f"Invalidated checkpoint {SLICE_KEYS[i]}: {reason}")
            pending_indices.append(i)
else:
    pending_indices = list(range(len(SLICES)))
    log("resume=False; re-running every slice")

slices_executed = 0


async def audit_slice(index: int) -> dict:
    sl = SLICES[index]
    handle = None
    started = utc_now()
    t0 = time.monotonic()
    before = None
    try:
        handle = agent(
            prompts[index],
            schema=ACTIVE_SCHEMA,
            role=f"Stage 3 Auditor ({sl['label']})",
            model=MODEL,
        )
        before = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
        result = await invoke_child(handle, prompts[index])
        validate_stage3a_result(result, sl)
        wall = time.monotonic() - t0
        after = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
        conversation_id = getattr(handle, "conversation_id", None)
        images = count_prompt_images(extract_packet_image_map(slice_markdown(sl)))
        if after is None:
            tokens = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False}
        elif before is None:
            tokens = after
        else:
            tokens = {
                "input_tokens": max(0, int(after.get("input_tokens") or 0) - int(before.get("input_tokens") or 0)),
                "cache_read_tokens": max(0, int(after.get("cache_read_tokens") or 0) - int(before.get("cache_read_tokens") or 0)),
                "output_tokens": max(0, int(after.get("output_tokens") or 0) - int(before.get("output_tokens") or 0)),
                "total_tokens": max(0, int(after.get("total_tokens") or 0) - int(before.get("total_tokens") or 0)),
                "tokens_recorded": bool(after.get("tokens_recorded")),
            }
        record = build_child_call_record(
            stage="stage3a",
            unit_id=SLICE_KEYS[index],
            scope_id=SLICE_KEYS[index],
            round_label="slice",
            role=f"Stage 3 Auditor ({sl['label']})",
            model=MODEL,
            model_revision=MODEL_REVISION,
            conversation_id=conversation_id,
            parent_conversation_id=PARENT_CONVERSATION_ID,
            parent_step_index=PARENT_STEP_INDEX,
            tokens=tokens,
            image_count=images["image_count"],
            image_breakdown=images["image_breakdown"],
            wall_seconds=wall,
            started_utc=started,
            finished_utc=utc_now(),
            status="ok",
            agent_handle=handle,
        )
        write_stage_checkpoint(
            checkpoint_path_for(CHECKPOINT_DIR, SLICE_KEYS[index]),
            stage="stage3a",
            key=SLICE_KEYS[index],
            fingerprint=fingerprints[index],
            result=result,
            telemetry=record,
        )
        telemetry_by_index[index] = record
        return result
    except asyncio.CancelledError:
        raise
    except BudgetExceeded:
        raise
    except Exception as exc:
        wall = time.monotonic() - t0
        after = read_agent_tokens(handle, tokens_used_fn=TOKENS_USED_FN)
        images = count_prompt_images(extract_packet_image_map(slice_markdown(sl)))
        if after is None:
            tokens = {"input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0, "total_tokens": 0, "tokens_recorded": False}
        elif before is None:
            tokens = after
        else:
            tokens = {
                "input_tokens": max(0, int(after.get("input_tokens") or 0) - int(before.get("input_tokens") or 0)),
                "cache_read_tokens": max(0, int(after.get("cache_read_tokens") or 0) - int(before.get("cache_read_tokens") or 0)),
                "output_tokens": max(0, int(after.get("output_tokens") or 0) - int(before.get("output_tokens") or 0)),
                "total_tokens": max(0, int(after.get("total_tokens") or 0) - int(before.get("total_tokens") or 0)),
                "tokens_recorded": bool(after.get("tokens_recorded")),
            }
        record = build_child_call_record(
            stage="stage3a",
            unit_id=SLICE_KEYS[index],
            scope_id=SLICE_KEYS[index],
            round_label="slice",
            role=f"Stage 3 Auditor ({sl['label']})",
            model=MODEL,
            model_revision=MODEL_REVISION,
            conversation_id=getattr(handle, "conversation_id", None),
            parent_conversation_id=PARENT_CONVERSATION_ID,
            parent_step_index=PARENT_STEP_INDEX,
            tokens=tokens,
            image_count=images["image_count"],
            image_breakdown=images["image_breakdown"],
            wall_seconds=wall,
            started_utc=started,
            finished_utc=utc_now(),
            status="error",
            agent_handle=handle,
        )
        telemetry_by_index[index] = record
        return {"_wave_error": str(exc), "_exc": exc, "_index": index}


wave_size = len(pending_indices) if MAX_PARALLEL_SLICES <= 0 else max(1, MAX_PARALLEL_SLICES)
waves = [pending_indices[i:i + wave_size] for i in range(0, len(pending_indices), wave_size)] if pending_indices else []
failed_attempts = []
first_wave_error = None
for wave in waves:
    wave_results = await parallel(wave, audit_slice)
    for index, result in zip(wave, wave_results):
        if isinstance(result, dict) and "_wave_error" in result:
            failed_attempts.append({
                "index": index,
                "key": SLICE_KEYS[index],
                "error": result["_wave_error"],
                "telemetry": telemetry_by_index.get(index),
            })
            if first_wave_error is None:
                first_wave_error = result.get("_exc") or RuntimeError(result["_wave_error"])
        else:
            results_by_index[index] = result
            slices_executed += 1
    if first_wave_error is not None:
        atomic_write_json(STAGE3_DIR / "stage3a_attempts.json", {
            "schema_version": 1,
            "stage": "stage3a",
            "failures": failed_attempts,
        })
        raise first_wave_error

results = [results_by_index[i] for i in range(len(SLICES))]

out_path = STAGE3_DIR / OUT_FILENAME
atomic_write_json(out_path, results)
if any(sha256_file(path) != digest for path, digest in packet_hashes.items()):
    raise RuntimeError("Stage 3a audit packets changed during review")
for i, sl in enumerate(SLICES):
    live_hashes = image_hashes_for(slice_image_paths(sl))
    if live_hashes != slice_image_hash_maps[i]:
        raise RuntimeError(f"Stage 3a image hashes changed during review for {SLICE_KEYS[i]}")

artifacts = {path.stem: path for path in packet_paths}
findings_path = None
local_phases = []
if MODE == "blind":
    artifacts = {"readings": out_path, **artifacts}
    if STAGE2_DIR is not None:
        from compare_readings import compare_readings_files
        findings_path = STAGE3_DIR / "stage3_comparison_findings.json"
        cmp_t0 = time.monotonic()
        compare_readings_files(
            stage2_dir=STAGE2_DIR,
            stage3_dir=STAGE3_DIR,
            readings_path=out_path,
            out_path=findings_path,
        )
        local_phases.append({"name": "compare_readings_files", "wall_seconds": time.monotonic() - cmp_t0})
        artifacts["findings"] = findings_path
else:
    artifacts = {"findings": out_path, **artifacts}

telemetry_doc = aggregate_telemetry_records(
    [telemetry_by_index[i] for i in range(len(SLICES))],
    local_phases=local_phases,
    workflow_wall_seconds=time.monotonic() - workflow_t0,
    stage="stage3a",
    metadata={"mode": MODE, "model": MODEL, "model_revision": MODEL_REVISION},
)
telemetry_path = STAGE3_DIR / TELEMETRY_FILENAME
atomic_write_json(telemetry_path, telemetry_doc)
artifacts["telemetry"] = telemetry_path

if any(sha256_file(path) != digest for path, digest in packet_hashes.items()):
    raise RuntimeError("Stage 3a audit packets changed during review")
for i, sl in enumerate(SLICES):
    live_hashes = image_hashes_for(slice_image_paths(sl))
    if live_hashes != slice_image_hash_maps[i]:
        raise RuntimeError(f"Stage 3a image hashes changed during review for {SLICE_KEYS[i]}")

receipt = build_stage3a_receipt(
    root=ROOT,
    artifacts=artifacts,
    context={
        "mode": MODE,
        "model": MODEL,
        "schema_sha256": sha256_json(ACTIVE_SCHEMA),
        "prompt_sha256": sha256_json([sha256_text(prompt) for prompt in prompts]),
    },
)
for path, digest in packet_hashes.items():
    art = (receipt.get("artifacts") or {}).get(path.stem) or {}
    if art.get("sha256") != digest:
        raise RuntimeError(f"Stage 3a receipt packet hash mismatch for {path.name}")
write_receipt(receipt_path, receipt)

total_bars = 0
summary_rows = []
if MODE == "blind":
    total_measures = 0
    for r in results:
        total_bars += int(r["bars_checked"])
        total_measures += len(r.get("measures") or [])
        summary_rows.append({
            "bsb_stem": r["bsb_stem"],
            "printed_page": r["page"],
            "systems": r["systems_audited"],
            "bars": r["bars_checked"],
            "measures": len(r.get("measures") or []),
            "page_edge_ties": r["page_edge_ties"],
        })
        log(
            f"{r['bsb_stem']} (p.{r['page']}) Sys {r['systems_audited']}: "
            f"{r['bars_checked']} bars, {len(r.get('measures') or [])} readings, "
            f"edge_ties={r['page_edge_ties']}"
        )
    print(json.dumps({
        "out_path": str(out_path),
        "mode": MODE,
        "slices_completed": len(results),
        "total_bars_checked": total_bars,
        "total_measures_read": total_measures,
        "comparison_findings": str(findings_path) if findings_path else None,
        "slices_resumed": slices_resumed,
        "slices_executed": slices_executed,
        "telemetry_json": str(telemetry_path),
        "telemetry": compact_telemetry_summary(telemetry_doc),
        "slices": summary_rows,
    }, indent=2))
else:
    total_findings = 0
    by_sev = {"critical": 0, "major": 0, "minor": 0}
    for r in results:
        f_list = r["findings"]
        total_bars += int(r["bars_checked"])
        total_findings += len(f_list)
        counts = {"critical": 0, "major": 0, "minor": 0}
        for f in f_list:
            sev = f["severity"]
            counts[sev] = counts.get(sev, 0) + 1
            by_sev[sev] = by_sev.get(sev, 0) + 1
        summary_rows.append({
            "bsb_stem": r["bsb_stem"],
            "printed_page": r["page"],
            "systems": r["systems_audited"],
            "bars": r["bars_checked"],
            "findings": len(f_list),
            "by_severity": counts,
            "page_edge_ties": r["page_edge_ties"],
        })
        log(
            f"{r['bsb_stem']} (p.{r['page']}) Sys {r['systems_audited']}: "
            f"{r['bars_checked']} bars, {len(f_list)} findings ({counts}), "
            f"edge_ties={r['page_edge_ties']}"
        )
    print(json.dumps({
        "out_path": str(out_path),
        "mode": MODE,
        "slices_completed": len(results),
        "total_bars_checked": total_bars,
        "total_findings": total_findings,
        "by_severity": by_sev,
        "slices_resumed": slices_resumed,
        "slices_executed": slices_executed,
        "telemetry_json": str(telemetry_path),
        "telemetry": compact_telemetry_summary(telemetry_doc),
        "slices": summary_rows,
    }, indent=2))
