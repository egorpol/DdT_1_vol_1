#!/usr/bin/env python3
"""Attach diplomatic lyrics, segni, editorial musica ficta, footnotes, and KBs to Part I No. 14 canons.

Runs deterministically after Stage 2 DSL convergence so that:
  - Cantus-firmus <verse n="1"><syl> underlay is attached on Canons 1, 2, 6, 7, 8, 9, 10, 11, 12.
  - Per-staff <repeatMark func="segno"/> is attached on perpetual Canons 1, 2, 3, 10.
  - Parenthesized editorial musica ficta <accid accid="f" func="edit" enclose="paren" place="above"/>
    is attached on Canon 7 mm. 11–13 Staff 1.
  - Seiffert Kritische Bemerkungen kb_22 & kb_23 (Canon 4), p. 79 rubric + `*` markers/footnote
    (Canon 5), p. 82 `*)` footnote (Canon 10), and diplomatic final-longa encoding notes
    (Canons 4, 7, 9, 11, 12) are attached cleanly.
  - Every canon is re-gated under LC_NUMERIC=C, fresh Verovio PNG crops and updated bundles are
    emitted, and Stage 3 visual audit packets are built.
"""
from __future__ import annotations

import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import build_stage3_audit_packet  # noqa: E402
import regenerate_accid_ges  # noqa: E402
from ai_editorial_loop.context_bundle import build_page_system_bundles, load_kritische_bemerkungen  # noqa: E402
from ai_editorial_loop.dsl import MEI, MEI_NS, XML_ID  # noqa: E402
from ai_editorial_loop.gate import run_deterministic_gate  # noqa: E402
from ai_editorial_loop.locale_guard import ensure_c_locale  # noqa: E402
from ai_editorial_loop.patch_ops import serialize_mei_with_pis  # noqa: E402

STAGE0_DIR = ROOT / "validation/runs/part1_14_canones_aliquot/stage0"
STAGE2_DIR = ROOT / "validation/runs/part1_14_canones_aliquot/stage2"
STAGE3_DIR = ROOT / "validation/runs/part1_14_canones_aliquot/stage3"

# Lyrics: unit_id -> (staff_n, [(measure_n, note_idx_1based, text, wordpos, con_or_None), ...])
LYRICS: dict[str, tuple[str, list[tuple[int, int, str, str, str | None]]]] = {
    "part1_14_canon_01": (
        "3",
        [
            (1, 1, "(Va", "i", "d"),
            (1, 2, "ter", "t", None),
            (1, 3, "un", "i", "d"),
            (2, 1, "ser", "t", None),
            (2, 2, "im", "s", None),
            (2, 3, "Him", "i", "d"),
            (2, 4, "mel", "m", "d"),
            (3, 1, "reich.)", "t", None),
        ],
    ),
    "part1_14_canon_02": (
        "1",
        [
            (1, 1, "(Gott", "s", None),
            (1, 2, "der", "s", None),
            (1, 3, "Va", "i", "d"),
            (1, 4, "ter", "t", None),
            (2, 1, "wohn'", "s", None),
            (2, 2, "uns", "s", None),
            (2, 3, "bei.)", "s", None),
        ],
    ),
    "part1_14_canon_06": (
        "2",
        [
            (1, 1, "(Es", "s", "u"),
            (2, 2, "spricht", "s", "u"),
            (4, 1, "der", "s", "u"),
            (5, 2, "Un", "i", "d"),
            (7, 1, "wei", "m", "d"),
            (8, 2, "sen", "t", "u"),
            (10, 1, "Mund", "s", "u"),
            (11, 2, "wohl.)", "s", "u"),
        ],
    ),
    "part1_14_canon_07": (
        "2",
        [
            (1, 1, "(Va", "i", "d"),
            (2, 2, "ter", "t", "u"),
            (4, 1, "un", "i", "d"),
            (5, 2, "ser", "t", "u"),
            (7, 1, "im", "s", "u"),
            (8, 2, "Him", "i", "d"),
            (10, 1, "mel", "m", "d"),
            (11, 2, "reich.)", "t", "u"),
        ],
    ),
    "part1_14_canon_08": (
        "3",
        [
            (1, 1, "Et", "s", None),
            (1, 2, "ex", "i", "d"),
            (2, 1, "ul", "m", "d"),
            (2, 2, "ta", "m", "d"),
            (3, 1, "vit", "t", None),
            (3, 2, "spi", "i", "d"),
            (4, 1, "ri", "m", "d"),
            (4, 2, "tus", "t", None),
            (5, 1, "me", "i", "d"),
            (6, 1, "us", "t", None),
            (6, 2, "in", "s", None),
            (7, 1, "De", "i", "d"),
            (7, 2, "o", "t", "u"),
            (9, 1, "sa", "i", "d"),
            (9, 2, "lu", "m", "d"),
            (10, 1, "ta", "m", "d"),
            (10, 2, "ri", "t", None),
            (11, 1, "me", "i", "d"),
            (11, 2, "o.", "t", "u"),
        ],
    ),
    "part1_14_canon_09": (
        "3",
        [
            (1, 1, "Et", "s", None),
            (1, 2, "ex", "i", "d"),
            (2, 1, "ul", "m", "d"),
            (2, 2, "ta", "m", "d"),
            (3, 1, "vit", "t", None),
            (3, 2, "spi", "i", "d"),
            (4, 1, "ri", "m", "d"),
            (4, 2, "tus", "t", None),
            (5, 1, "me", "i", "d"),
            (6, 2, "us", "t", None),
            (7, 1, "in", "s", None),
            (8, 1, "De", "i", "d"),
            (8, 2, "o", "t", None),
            (9, 1, "sa", "i", "d"),
            (9, 2, "lu", "m", "d"),
            (10, 1, "ta", "m", "d"),
            (10, 2, "ri", "t", None),
            (11, 1, "me", "i", "d"),
            (11, 2, "o.", "t", "u"),
        ],
    ),
    "part1_14_canon_10": (
        "3",
        [
            (1, 1, "In", "s", None),
            (1, 2, "te", "s", None),
            (1, 3, "Do", "i", "d"),
            (1, 4, "mi", "m", "d"),
            (2, 1, "ne", "t", None),
            (2, 2, "spe", "i", "d"),
            (2, 3, "ra", "m", "d"),
            (2, 4, "vi,", "t", None),
            (3, 1, "in", "s", None),
            (3, 2, "te", "s", None),
            (3, 3, "Do", "i", "d"),
            (3, 4, "mi", "m", "d"),
            (3, 5, "ne", "t", "u"),
            (4, 2, "spe", "i", "d"),
            (4, 3, "ra", "m", "d"),
            (4, 4, "vi,", "t", None),
            (5, 1, "non", "s", None),
            (5, 2, "con", "i", "d"),
            (5, 3, "fun", "m", "d"),
            (5, 4, "dar", "t", None),
            (6, 1, "in", "s", None),
            (6, 2, "ae", "i", "d"),
            (6, 3, "ter", "m", "d"),
            (6, 4, "num.", "t", None),
        ],
    ),
    "part1_14_canon_11": (
        "3",
        [
            (2, 1, "O", "s", None),
            (3, 1, "Lux", "s", "u"),
            (5, 1, "(be", "i", "d"),
            (5, 2, "a", "m", "d"),
            (6, 1, "ta", "t", None),
            (6, 2, "tri", "i", "d"),
            (7, 2, "ni", "m", "d"),
            (8, 1, "tas,", "t", None),
            (8, 2, "jam", "s", None),
            (9, 1, "sol", "s", None),
            (9, 2, "re", "i", "d"),
            (10, 1, "ce", "m", "d"),
            (10, 2, "dit", "t", None),
            (11, 1, "i", "i", "d"),
            (11, 2, "gne", "m", "d"),
            (12, 1, "us,", "t", None),
            (12, 2, "in", "i", "d"),
            (13, 1, "fun", "m", "d"),
            (13, 2, "de", "t", None),
            (14, 1, "lu", "i", "d"),
            (14, 2, "men", "t", None),
            (15, 1, "cor", "i", "d"),
            (16, 1, "di", "m", "d"),
            (16, 2, "bus.)", "t", "u"),
        ],
    ),
    "part1_14_canon_12": (
        "3",
        [
            (1, 1, "(Va", "i", "d"),
            (2, 1, "ter", "t", None),
            (2, 2, "un", "i", "d"),
            (3, 1, "ser", "t", None),
            (3, 2, "im", "s", None),
            (4, 1, "Him", "i", "d"),
            (4, 2, "mel", "m", "d"),
            (5, 1, "reich,", "t", None),
            (5, 2, "der", "s", None),
            (6, 1, "du", "s", None),
            (6, 2, "uns", "s", None),
            (7, 1, "al", "i", "d"),
            (7, 2, "le", "t", None),
            (8, 1, "hei", "i", "d"),
            (8, 2, "ssest", "t", None),
            (9, 1, "gleich", "s", None),
            (9, 2, "Brü", "i", "d"),
            (10, 1, "der", "t", None),
            (10, 2, "sein", "s", None),
            (11, 1, "und", "s", None),
            (11, 2, "dich", "s", None),
            (12, 1, "ru", "i", "d"),
            (12, 2, "fen", "t", None),
            (13, 1, "an", "s", None),
            (13, 2, "und", "s", None),
            (14, 1, "willt", "s", None),
            (14, 2, "das", "s", None),
            (15, 1, "Be", "i", "d"),
            (15, 2, "ten", "t", None),
            (16, 1, "von", "s", None),
            (16, 2, "uns", "s", None),
            (17, 1, "han,", "s", None),
            (17, 2, "gieb,", "s", None),
            (18, 1, "dass", "s", None),
            (18, 2, "nicht", "s", None),
            (19, 1, "bet'", "s", None),
            (19, 2, "al", "i", "d"),
            (20, 1, "lein", "t", None),
            (20, 2, "der", "s", None),
            (21, 1, "Mund,", "s", None),
            (21, 2, "hilf,", "s", None),
            (22, 1, "dass", "s", None),
            (22, 2, "es", "s", None),
            (23, 1, "geh'", "s", None),
            (23, 2, "von", "s", None),
            (24, 1, "Her", "i", "d"),
            (24, 2, "zens", "m", "d"),
            (25, 1, "grund.)", "t", None),
        ],
    ),
}

# Segno marks: unit_id -> [(measure_n, staff_n, tstamp), ...]
SEGNI: dict[str, list[tuple[int, str, str]]] = {
    "part1_14_canon_01": [(1, "3", "1"), (3, "4", "1"), (5, "1", "1"), (7, "2", "1")],
    "part1_14_canon_02": [(1, "1", "1"), (2, "2", "3"), (4, "3", "1"), (5, "4", "3")],
    "part1_14_canon_03": [(1, "2", "1"), (3, "3", "1"), (5, "4", "1"), (7, "1", "1")],
    "part1_14_canon_10": [(1, "3", "1"), (2, "2", "3"), (4, "4", "1"), (5, "1", "3")],
}

# Editorial parenthesized musica ficta (b) above Staff 1 on Canon 07: (measure_n, staff_n, note_idx_1based, accid_val)
EDITORIAL_FICTA: dict[str, list[tuple[int, str, int, str]]] = {
    "part1_14_canon_07": [
        (11, "1", 11, "f"),
        (12, "1", 2, "f"),
        (13, "1", 1, "f"),
        (13, "1", 8, "f"),
    ],
}

# Cantus firmus melisma slurs on Staff 3 (Canons 08, 09, 11): unit_id -> [(m1, n1, m2, n2, curvedir), ...]
CF_SLURS: dict[str, list[tuple[int, int, int, int, str]]] = {
    "part1_14_canon_08": [
        (5, 1, 5, 2, "above"),
        (7, 2, 8, 2, "above"),
    ],
    "part1_14_canon_09": [
        (5, 1, 6, 1, "above"),
    ],
    "part1_14_canon_11": [
        (3, 1, 4, 2, "above"),
        (6, 2, 7, 1, "above"),
        (15, 1, 15, 2, "above"),
    ],
}


def _next_id(prefix: str, used: set[str]) -> str:
    i = 1
    while f"{prefix}_{i}" in used:
        i += 1
    cid = f"{prefix}_{i}"
    used.add(cid)
    return cid


def _get_staff_notes(measure: ET.Element, staff_n: str) -> list[ET.Element]:
    st = measure.find(f"{MEI}staff[@n='{staff_n}']")
    return list(st.iter(f"{MEI}note")) if st is not None else []


def enrich_canon(unit_id: str, page_rec: dict[str, Any], kb_entries: list[dict[str, Any]]) -> dict[str, Any]:
    ensure_c_locale()
    ET.register_namespace("", MEI_NS)
    mei_path = STAGE2_DIR / f"{unit_id}_stage2.mei"
    root = ET.parse(mei_path).getroot()
    used_ids = {el.get(XML_ID) for el in root.iter() if el.get(XML_ID)}

    measures = {int(m.get("n")): m for m in root.findall(f".//{MEI}measure")}

    # Remove any prior run's injected lyrics, repeatMarks, editorial accids, or annots so script is idempotent
    for m in measures.values():
        for el in list(m):
            tag = el.tag.rsplit("}", 1)[-1]
            if tag in ("repeatMark", "annot") or (tag == "dir" and (el.get(XML_ID) or "").startswith("dir_canon_")):
                m.remove(el)
            elif tag == "slur" and (el.get(XML_ID) or "").startswith("slur_cf_"):
                m.remove(el)
            elif tag == "tie" and (el.get(XML_ID) or "").startswith("tie_wrap_"):
                m.remove(el)
        for note in m.iter(f"{MEI}note"):
            for ch in list(note):
                ct = ch.tag.rsplit("}", 1)[-1]
                if ct == "verse" or (ct == "accid" and ch.get("func") == "edit"):
                    note.remove(ch)

    # 1. Attach cantus-firmus lyrics
    syl_count = 0
    if unit_id in LYRICS:
        staff_n, entries = LYRICS[unit_id]
        for mn, n_idx, txt, wp, con in entries:
            notes = _get_staff_notes(measures[mn], staff_n)
            if n_idx > len(notes):
                raise RuntimeError(f"{unit_id} m.{mn} s{staff_n}: lyric idx {n_idx} > {len(notes)} notes")
            note = notes[n_idx - 1]
            verse = ET.SubElement(note, f"{MEI}verse", {XML_ID: _next_id(f"v_{unit_id}", used_ids), "n": "1"})
            s_attrs = {XML_ID: _next_id(f"syl_{unit_id}", used_ids), "wordpos": wp}
            if con:
                s_attrs["con"] = con
            syl = ET.SubElement(verse, f"{MEI}syl", s_attrs)
            syl.text = txt
            syl_count += 1

    # 2. Attach segni
    segno_count = 0
    for mn, sn, tstamp in SEGNI.get(unit_id, []):
        ET.SubElement(
            measures[mn],
            f"{MEI}repeatMark",
            {
                XML_ID: _next_id(f"segno_{unit_id}", used_ids),
                "staff": sn,
                "tstamp": tstamp,
                "place": "above",
                "func": "segno",
            },
        )
        segno_count += 1

    # 3. Attach editorial parenthesized musica ficta
    ficta_count = 0
    for mn, sn, n_idx, acc_val in EDITORIAL_FICTA.get(unit_id, []):
        notes = _get_staff_notes(measures[mn], sn)
        note = notes[n_idx - 1]
        note.attrib.pop("accid", None)
        note.attrib.pop("accid.ges", None)
        ET.SubElement(
            note,
            f"{MEI}accid",
            {
                XML_ID: _next_id(f"ficta_{unit_id}", used_ids),
                "accid": acc_val,
                "func": "edit",
                "enclose": "paren",
                "place": "above",
            },
        )
        ficta_count += 1

    # 4. Attach cantus-firmus melisma slurs (skip if already present between same note pair)
    existing_slur_pairs = {
        (sl.get("startid"), sl.get("endid")) for sl in root.findall(f".//{MEI}slur")
    }
    for m1, n1, m2, n2, cdir in CF_SLURS.get(unit_id, []):
        start_id = "#" + _get_staff_notes(measures[m1], "3")[n1 - 1].get(XML_ID)
        end_id = "#" + _get_staff_notes(measures[m2], "3")[n2 - 1].get(XML_ID)
        if (start_id, end_id) not in existing_slur_pairs:
            ET.SubElement(
                measures[m1],
                f"{MEI}slur",
                {
                    XML_ID: _next_id("slur_cf", used_ids),
                    "staff": "3",
                    "startid": start_id,
                    "endid": end_id,
                    "curvedir": cdir,
                },
            )

    # 5. Attach Kritische Bemerkungen, Seiffert footnotes, rubric, and diplomatic longa encoding notes
    annot_count = 0

    def add_annot(mn: int, label: str, plist: str, text: str) -> None:
        nonlocal annot_count
        ann = ET.SubElement(
            measures[mn],
            f"{MEI}annot",
            {
                XML_ID: _next_id(f"ann_{unit_id}", used_ids),
                "type": "editorial",
                "label": label,
                "plist": plist,
            },
        )
        ann.text = text
        annot_count += 1

    if unit_id == "part1_14_canon_04":
        kb22 = next(k for k in kb_entries if k["id"] == "kb_22")
        kb23 = next(k for k in kb_entries if k["id"] == "kb_23")
        n_kb22 = _get_staff_notes(measures[4], "1")[1].get(XML_ID)
        n_kb23 = _get_staff_notes(measures[5], "1")[0].get(XML_ID)
        add_annot(4, "source-reading", f"#{n_kb22}", f"Max Seiffert, Kritische Bemerkungen (DdT 1, p. XV): {kb22['text']}")
        add_annot(5, "source-reading", f"#{n_kb23}", f"Max Seiffert, Kritische Bemerkungen (DdT 1, p. XV): {kb23['text']}")
        n_m8_s1 = _get_staff_notes(measures[8], "1")[0].get(XML_ID)
        n_m9_s1 = _get_staff_notes(measures[9], "1")[0].get(XML_ID)
        add_annot(
            9,
            "encoding-note",
            f"#{measures[9].get(XML_ID)} #{n_m8_s1} #{n_m9_s1}",
            "Diplomatic final longa bar (metcon='false'): in DdT 1892 p. 78, Cantus prints a single final longa f4 entering at m. 8 with no Staff 1 barline before m. 9 while Tenor and Bassus reach their final longas in m. 9; encoded here as f4:breve~ tied to f4:long for bar-aligned notation and continuous sounding playback.",
        )

    elif unit_id == "part1_14_canon_05":
        d_sub = ET.SubElement(
            measures[1],
            f"{MEI}dir",
            {XML_ID: _next_id("dir_canon_sub", used_ids), "staff": "1", "place": "above", "tstamp": "1"},
        )
        d_sub.text = "Motu contrario continuo a fronte & fine in singulis lineis. Cancer enim cancritat."
        for mn in (6, 12, 24):
            d_ast = ET.SubElement(
                measures[mn],
                f"{MEI}dir",
                {XML_ID: _next_id("dir_canon_ast", used_ids), "staff": "1", "place": "above", "tstamp": "4.5"},
            )
            d_ast.text = "*"
        add_annot(
            6,
            "source-reading",
            f"#{measures[6].get(XML_ID)} #{measures[12].get(XML_ID)} #{measures[24].get(XML_ID)}",
            "Footnote on DdT 1892 p. 79 (marking the right ends of Systems 1, 2, and 4 — mm. 6, 12, and 24 — where each retrograde crab-canon line concludes): \"* bezeichnet das Ende der Zeile.\"",
        )

    elif unit_id == "part1_14_canon_07":
        add_annot(
            14,
            "encoding-note",
            f"#{measures[14].get(XML_ID)}",
            "Final measure holds a diplomatic longa (dur='long', 16 quarters) in 4/2 cut time (metcon='false'). Editorial parenthesized flats above Staff 1 in mm. 11–13 are encoded as <accid accid='f' func='edit' enclose='paren' place='above'/>.",
        )

    elif unit_id == "part1_14_canon_09":
        add_annot(
            12,
            "encoding-note",
            f"#{measures[12].get(XML_ID)}",
            "Final measure holds a diplomatic longa (dur='long', 16 quarters) in 4/2 cut time (metcon='false'). The 1892 DdT Staff 1 longa punch sits slightly high near Space 4, while harmonic resolution of m. 11 over g3–d4 confirms b4 for the closing G-major triad.",
        )

    elif unit_id == "part1_14_canon_10":
        n1_s4 = _get_staff_notes(measures[1], "4")[0].get(XML_ID)
        n6_s4 = _get_staff_notes(measures[6], "4")[-1].get(XML_ID)
        ET.SubElement(
            measures[1],
            f"{MEI}tie",
            {XML_ID: _next_id("tie_wrap_in", used_ids), "staff": "4", "tstamp": "0", "endid": f"#{n1_s4}", "curvedir": "below"},
        )
        ET.SubElement(
            measures[6],
            f"{MEI}tie",
            {XML_ID: _next_id("tie_wrap_out", used_ids), "staff": "4", "startid": f"#{n6_s4}", "tstamp2": "0m+5", "curvedir": "below"},
        )
        add_annot(
            1,
            "source-reading",
            f"#{measures[1].get(XML_ID)}",
            "Footnote on DdT 1892 p. 82 (attached to title '10. Canon contrarius in 5. *)'): \"*) Vergl. den Kanon auf Scheidts Bildniss.\"",
        )
        add_annot(
            6,
            "encoding-note",
            f"#{measures[6].get(XML_ID)} #{measures[1].get(XML_ID)}",
            "Perpetual canon wrap-around tie: the closing half-note b2 of Bassus (Staff 4, m. 6) carries an outgoing repeat-wrap tie curving back into the incoming tie on the opening half-note b2 of m. 1.",
        )

    elif unit_id == "part1_14_canon_11":
        add_annot(
            17,
            "encoding-note",
            f"#{measures[17].get(XML_ID)}",
            "Final measure holds a diplomatic longa (dur='long', 16 quarters) in 4/2 cut time (metcon='false'). The 1892 DdT longa punches on Staves 1–2 sit slightly misaligned vertically, while strict unison-canon voice leading and the Phrygian final e3 confirm the closing E-minor/open-fifth chord e3–b4–e5.",
        )

    elif unit_id == "part1_14_canon_12":
        add_annot(
            25,
            "encoding-note",
            f"#{measures[25].get(XML_ID)}",
            "Final measure holds four closing quarter notes followed by a diplomatic longa in Staves 1–2 over the final Tenor longa d3 in Staff 3 (metcon='false').",
        )

    # Save enriched Stage 2 MEI and regenerate @accid.ges
    mei_path.write_text(serialize_mei_with_pis(root), encoding="utf-8")
    regenerate_accid_ges.write_work({"key": unit_id, "file": str(mei_path.resolve())})

    # Re-gate & render updated Verovio PNGs with lyrics, segni, ficta, rubric
    render_dir = STAGE2_DIR / "crops_enriched"
    gate = run_deterministic_gate(
        mei_path,
        staff_roles=page_rec["staff_roles"],
        page_mode=True,
        expected_pages=1,
        expected_systems=page_rec["zone_system_count"],
        render_dir=render_dir,
        render_prefix=f"{unit_id}_enriched",
        fix_accid_ges=False,
    )
    gate_path = STAGE2_DIR / f"{unit_id}_enriched_gate.json"
    gate_path.write_text(json.dumps(gate, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    bundles = build_page_system_bundles(
        mei_path,
        printed_page=page_rec["printed_page"],
        bsb_stem=page_rec["bsb_stem"],
        zone_systems=page_rec["zone_systems"],
        facs_crops=page_rec["facs_crops"],
        verovio_crops=gate.get("verovio"),
        gate_report=gate,
        kb_entries=kb_entries,
        system_offset=int(page_rec.get("system_offset", 0)),
    )
    bundles_path = STAGE2_DIR / f"{unit_id}_enriched_bundles.json"
    bundles_path.write_text(json.dumps(bundles, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Build Stage 3 audit packet pointing to the freshly rendered enriched Verovio crops!
    pkt_path = build_stage3_audit_packet.build_audit_packet(
        page_rec["bsb_image_number"],
        STAGE2_DIR,
        STAGE3_DIR,
        unit=unit_id,
        bundles_override=bundles_path,
    )

    non_instr_camat = [
        w for w in gate["warnings"]
        if w["stage"] == "camat_consistency" and w.get("check") != "missing_instrdef"
    ]
    lint_warns = [w for w in gate["warnings"] if w["stage"] == "musical_lint"]
    v_warns = [w for w in gate["warnings"] if w["stage"] == "verovio"]
    return {
        "unit_id": unit_id,
        "syls": syl_count,
        "segni": segno_count,
        "ficta": ficta_count,
        "annots": annot_count,
        "gate_passed": gate["passed"],
        "blocking": gate["blocking_error_count"],
        "camat_other": len(non_instr_camat),
        "lint": len(lint_warns),
        "verovio_warns": len(v_warns),
        "packet": str(pkt_path),
    }


def main() -> int:
    manifest = json.loads((STAGE0_DIR / "stage0_manifest.json").read_text(encoding="utf-8"))
    kb_entries = load_kritische_bemerkungen()
    STAGE3_DIR.mkdir(parents=True, exist_ok=True)
    for page_rec in manifest["pages"]:
        res = enrich_canon(page_rec["unit_id"], page_rec, kb_entries)
        print(
            f"{res['unit_id']}: syls={res['syls']:2d} segni={res['segni']} ficta={res['ficta']} "
            f"annots={res['annots']} | passed={res['gate_passed']} blocking={res['blocking']} "
            f"camat_other={res['camat_other']} lint={res['lint']} v_warns={res['verovio_warns']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
