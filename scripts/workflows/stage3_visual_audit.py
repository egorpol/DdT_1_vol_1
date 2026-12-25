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
import json
import math
import re
import sys
from pathlib import Path

ROOT = Path(WORKSPACES[0])
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from build_stage3_audit_packet import validate_blind_audit_packet
from edition_pipeline.fingerprints import sha256_file, sha256_json, sha256_text
from edition_pipeline.receipts import atomic_write_json, build_stage3a_receipt, write_receipt

STAGE3_DIR = ROOT / args["stage3_dir"]
PAGES = [int(p) for p in args.get("pages", [])]
UNITS = list(args.get("units", []))
WORK_CONTEXT = str(args.get("work_context", "Samuel Scheidt, Tabulatura Nova (DdT 1, Vol. 1)"))
MODE = str(args.get("mode", "blind"))
if MODE not in ("blind", "anchored"):
    raise RuntimeError(f"Unsupported Stage 3a mode: {MODE!r}")
_DEFAULT_OUT = "stage3_blind_readings.json" if MODE == "blind" else "stage3_audit_findings.json"
OUT_FILENAME = str(args.get("out_filename", _DEFAULT_OUT))
MODEL = str(args.get("model", "inherit"))
EXPLICIT_SLICES = args.get("slices")
STAGE2_DIR = (ROOT / args["stage2_dir"]) if args.get("stage2_dir") else None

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

AUDITOR_PROTOCOL = """You are an independent, adversarial Stage 3 musicological visual auditor for a scholarly MEI 5.1 edition of Samuel Scheidt's Tabulatura Nova (DdT Vol. 1, ed. Max Seiffert, 1892, BSB bsb00023110).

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

BLIND_AUDITOR_PROTOCOL = """You are an independent, blind Stage 3a musicological visual auditor for a scholarly MEI 5.1 edition of Samuel Scheidt's Tabulatura Nova (DdT Vol. 1, ed. Max Seiffert, 1892, BSB bsb00023110).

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
            sys_list = [int(s) for s in sl["systems"]]
            u = sl.get("unit")
            out.append({
                "page": p,
                "unit": u,
                "printed_page": p - 20,
                "systems": sys_list,
                "label": f"{u or f'p.{p - 20}'} Sys {sys_list[0]}-{sys_list[-1]}",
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
                m_p = re.search(r"\(p\.\s*(\d+),", pkt_text)
                p = (int(m_p.group(1)) + 20) if m_p else 0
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
                    "printed_page": p - 20,
                    "systems": grp,
                    "label": f"{u} Sys {grp[0]}-{grp[-1]}",
                })
        return out

    if not PAGES:
        raise RuntimeError("Either `pages`, `units`, or `slices` must be provided in args")

    out = []
    for p in PAGES:
        pkt_path = STAGE3_DIR / f"stage3_audit_packet_{p:05d}.md"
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
        for grp in groups:
            out.append({
                "page": p,
                "printed_page": p - 20,
                "systems": grp,
                "label": f"p.{p - 20} Sys {grp[0]}-{grp[-1]}",
            })
    return out


SLICES = build_slices()
ACTIVE_SCHEMA = BLIND_AUDIT_SCHEMA if MODE == "blind" else AUDIT_SCHEMA
PROTOCOL = BLIND_AUDITOR_PROTOCOL if MODE == "blind" else AUDITOR_PROTOCOL
SYSTEM_INSTRUCTIONS = PROTOCOL.format(work_context=WORK_CONTEXT)

phase(f"Stage 3 Parallel Visual Audit ({MODE}, {len(SLICES)} slice(s))")
log("Slices: " + ", ".join(sl["label"] for sl in SLICES))


def packet_for(sl: dict) -> Path:
    unit = sl.get("unit")
    return STAGE3_DIR / (f"stage3_audit_packet_{unit}.md" if unit else f"stage3_audit_packet_{sl['page']:05d}.md")


def audit_prompt(sl: dict) -> str:
    page = sl["page"]
    unit = sl.get("unit")
    stem = unit or f"bsb00023110_{page:05d}"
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
packet_paths = sorted({packet_for(sl) for sl in SLICES})
if MODE == "blind":
    for path in packet_paths:
        validate_blind_audit_packet(path.read_text(encoding="utf-8"))
packet_hashes = {path: sha256_file(path) for path in packet_paths}
prompts = [audit_prompt(sl) for sl in SLICES]


async def audit_slice(index: int) -> dict:
    sl = SLICES[index]
    return await agent(
        prompts[index],
        schema=ACTIVE_SCHEMA,
        role=f"Stage 3 Auditor ({sl['label']})",
        model=MODEL,
    )


results = await parallel(list(range(len(SLICES))), audit_slice)

out_path = STAGE3_DIR / OUT_FILENAME
atomic_write_json(out_path, results)
if any(sha256_file(path) != digest for path, digest in packet_hashes.items()):
    raise RuntimeError("Stage 3a audit packets changed during review")

artifacts = {path.stem: path for path in packet_paths}
findings_path = None
if MODE == "blind":
    artifacts = {"readings": out_path, **artifacts}
    if STAGE2_DIR is not None:
        from compare_readings import compare_readings_files
        findings_path = STAGE3_DIR / "stage3_comparison_findings.json"
        compare_readings_files(
            stage2_dir=STAGE2_DIR,
            stage3_dir=STAGE3_DIR,
            readings_path=out_path,
            out_path=findings_path,
        )
        artifacts["findings"] = findings_path
else:
    artifacts = {"findings": out_path, **artifacts}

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
        "slices": summary_rows,
    }, indent=2))
