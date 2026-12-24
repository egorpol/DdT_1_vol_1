#!/usr/bin/env python3
"""Assemble the static web viewer for GitHub Pages.

Copies site/ (viewer + keyboard/organ MIDI player) and the assembled MEI files
listed in validation/editorial-works.json into OUT, and writes OUT/works.json.
Facsimile pages stay on the BSB IIIF server. OUT is emptied first.

Standard library only.

Usage: python scripts/build_site.py [OUT]    (default: _site)
Preview: python -m http.server -d _site, then open http://localhost:8000/
"""
from __future__ import annotations

import json
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MEI = "{http://www.music-encoding.org/ns/mei}"
SITE_FILES = [
    "index.html",
    "viewer.css",
    "viewer.js",
    "player.js",
    "sound-choice.js",
    "tempo-map.js",
]
WORK_LIST = "validation/editorial-works.json"
PINNED_GM_PROGRAMS = {0, 6, 19}
ROLE_LABELS = {
    "organ_upper": "Upper staff (R.H.)",
    "organ_lower": "Lower staff (L.H.)",
    "organ_pedal": "Pedal",
    "keyboard_upper": "Upper staff (R.H.)",
    "keyboard_lower": "Lower staff (L.H.)",
    "cantus": "Cantus",
    "cantus_1": "Cantus I",
    "cantus_2": "Cantus II",
    "altus": "Altus",
    "altus_1": "Altus I",
    "altus_2": "Altus II",
    "tenor": "Tenor",
    "tenor_1": "Tenor I",
    "tenor_2": "Tenor II",
    "tenor_3": "Tenor III",
    "tenor_4": "Tenor IV",
    "bassus": "Bassus",
}
DEFAULT_KEYBOARD_PARTS = [
    {"role": "organ_upper", "label": "Upper staff (R.H.)", "channel": 0, "program": 19},
    {"role": "organ_lower", "label": "Lower staff (L.H.)", "channel": 1, "program": 19},
]


def _open_score_parts(roles: list[str]) -> list[dict]:
    return [
        {"role": role, "label": ROLE_LABELS[role], "channel": ch, "program": 19}
        for ch, role in enumerate(roles)
    ]


def extract_work_parts(mei_path: Path, staff_roles: dict[str, str] | None = None) -> list[dict]:
    """Derive viewer MIDI parts directly from opening <scoreDef> <instrDef> elements.

    Guarantees works.json channel/program declarations match Verovio's renderToMIDI()
    so site/player.js never rejects a work with 'MIDI program differs on channel N'.
    """
    root = ET.parse(mei_path).getroot()
    opening = root.find(f".//{MEI}music//{MEI}scoreDef")
    if opening is None:
        return [dict(p) for p in DEFAULT_KEYBOARD_PARTS]
    parents = {child: parent for parent in opening.iter() for child in parent}
    roles = staff_roles or {"1": "organ_upper", "2": "organ_lower"}

    parts_by_channel: dict[int, dict] = {}
    for sdef in opening.iter(f"{MEI}staffDef"):
        sn = sdef.get("n") or ""
        instr = sdef.find(f"{MEI}instrDef")
        if instr is None:
            parent = parents.get(sdef)
            if parent is not None:
                instr = parent.find(f"{MEI}instrDef")
        channel = int(instr.get("midi.channel", "0")) if instr is not None else 0
        program = int(instr.get("midi.instrnum", "0")) if instr is not None else 0
        if program not in PINNED_GM_PROGRAMS:
            raise SystemExit(
                f"{mei_path.name}, staff {sn}: midi.instrnum={program} is not in pinned viewer samples {sorted(PINNED_GM_PROGRAMS)}"
            )
        role = roles.get(sn, f"staff_{sn}")
        label_el = sdef.find(f"{MEI}label")
        label_text = " ".join("".join(label_el.itertext()).split()).removesuffix(".") if label_el is not None else ""
        if channel not in parts_by_channel:
            parts_by_channel[channel] = {
                "role": role,
                "label": label_text or ROLE_LABELS.get(role, f"Staff {sn}"),
                "channel": channel,
                "program": program,
            }
        else:
            if parts_by_channel[channel]["program"] != program:
                raise SystemExit(
                    f"{mei_path.name}, staff {sn}: conflicting midi.instrnum={program} on channel {channel}"
                )
            # Multiple staves share one MIDI channel (e.g., default channel 0 without per-staff <instrDef>).
            parts_by_channel[channel]["label"] = "Organ / Keyboard"
    return [parts_by_channel[ch] for ch in sorted(parts_by_channel)] or [dict(p) for p in DEFAULT_KEYBOARD_PARTS]

# Works catalogued for this edition (Pilot A first; expand as further works enter production).
WORKS = [
    {
        "key": "part1_01_wir_glaeuben_all",
        "id": "part1_01",
        "label": "Part I, No. 1",
        "composer": "Samuel Scheidt",
        "title": "Cantio Sacra: Wir gläuben all' an einen Gott",
        "catalogue": "SSWV 102",
        "pages": {"from": "5", "to": "10"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_02_io_son_ferito",
        "id": "part1_02",
        "label": "Part I, No. 2",
        "composer": "Samuel Scheidt",
        "title": "Fantasia super: Io son ferito lasso (Fuga quadruplici)",
        "catalogue": "SSWV 103",
        "pages": {"from": "11", "to": "15"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_03_vater_unser",
        "id": "part1_03",
        "label": "Part I, No. 3",
        "composer": "Samuel Scheidt",
        "title": "Cantio Sacra: Vater unser im Himmelreich",
        "catalogue": "SSWV 104",
        "pages": {"from": "16", "to": "24"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_04_ut_re_mi_fa_sol_la",
        "id": "part1_04",
        "label": "Part I, No. 4",
        "composer": "Samuel Scheidt",
        "title": "Fantasia super: Ut, Re, Mi, Fa, Sol, La",
        "catalogue": "SSWV 105",
        "pages": {"from": "25", "to": "32"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_05_warum_betruebst_du_dich",
        "id": "part1_05",
        "label": "Part I, No. 5",
        "composer": "Samuel Scheidt",
        "title": "Cantio Sacra: Warum betrübst du dich, mein Herz",
        "catalogue": "SSWV 106",
        "pages": {"from": "33", "to": "39"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_06_passamezzo",
        "id": "part1_06",
        "label": "Part I, No. 6",
        "composer": "Samuel Scheidt",
        "title": "Passamezzo",
        "catalogue": "SSWV 107",
        "pages": {"from": "40", "to": "50"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_07_wehe_windgen_wehe",
        "id": "part1_07",
        "label": "Part I, No. 7",
        "composer": "Samuel Scheidt",
        "title": "Cantio Belgica: Wehe, Windgen, wehe",
        "catalogue": "SSWV 108",
        "pages": {"from": "51", "to": "55"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_08_courante",
        "id": "part1_08",
        "label": "Part I, No. 8",
        "composer": "Samuel Scheidt",
        "title": "Courante",
        "catalogue": "SSWV 109",
        "pages": {"from": "56", "to": "56"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_09_courante",
        "id": "part1_09",
        "label": "Part I, No. 9",
        "composer": "Samuel Scheidt",
        "title": "Courante",
        "catalogue": "SSWV 110",
        "pages": {"from": "57", "to": "58"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_10_ach_du_feiner_reiter",
        "id": "part1_10",
        "label": "Part I, No. 10",
        "composer": "Samuel Scheidt",
        "title": "Cantio Belgica: Ach du feiner Reiter",
        "catalogue": "SSWV 111",
        "pages": {"from": "59", "to": "64"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_11_est_ce_mars",
        "id": "part1_11",
        "label": "Part I, No. 11",
        "composer": "Samuel Scheidt",
        "title": "Cantio Gallica: Est ce Mars",
        "catalogue": "SSWV 112",
        "pages": {"from": "65", "to": "70"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_12_da_jesus_an_dem_kreuze",
        "id": "part1_12",
        "label": "Part I, No. 12",
        "composer": "Samuel Scheidt",
        "title": "Psalmus: Da Jesus an dem Kreuze stund",
        "catalogue": "SSWV 113",
        "pages": {"from": "71", "to": "73"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_13_ich_ruf_zu_dir",
        "id": "part1_13",
        "label": "Part I, No. 13",
        "composer": "Samuel Scheidt",
        "title": "Fantasia super: Ich ruf' zu dir, Herr Jesu Christ",
        "catalogue": "SSWV 114",
        "pages": {"from": "74", "to": "77"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part1_14_canon_01",
        "id": "part1_14_01",
        "label": "Part I, No. 14.1",
        "composer": "Samuel Scheidt",
        "title": "1. Canon contrarius in 5. Cantio sacra (Vater unser im Himmelreich)",
        "catalogue": "SSWV 115",
        "pages": {"from": "78", "to": "78"},
        "parts": _open_score_parts(["cantus", "altus", "tenor", "bassus"]),
    },
    {
        "key": "part1_14_canon_02",
        "id": "part1_14_02",
        "label": "Part I, No. 14.2",
        "composer": "Samuel Scheidt",
        "title": "2. Canon contrarius in unisono. Cantio sacra (Gott der Vater wohn' uns bei)",
        "catalogue": "SSWV 116",
        "pages": {"from": "78", "to": "78"},
        "parts": _open_score_parts(["tenor_1", "tenor_2", "tenor_3", "tenor_4"]),
    },
    {
        "key": "part1_14_canon_03",
        "id": "part1_14_03",
        "label": "Part I, No. 14.3",
        "composer": "Samuel Scheidt",
        "title": "3. Canon contrarius in 5. Cantio sacra",
        "catalogue": "SSWV 117",
        "pages": {"from": "78", "to": "78"},
        "parts": _open_score_parts(["cantus", "altus", "tenor", "bassus"]),
    },
    {
        "key": "part1_14_canon_04",
        "id": "part1_14_04",
        "label": "Part I, No. 14.4",
        "composer": "Samuel Scheidt",
        "title": "4. Canon in 5. Cantio sacra",
        "catalogue": "SSWV 118",
        "pages": {"from": "78", "to": "78"},
        "parts": _open_score_parts(["cantus", "tenor", "bassus"]),
    },
    {
        "key": "part1_14_canon_05",
        "id": "part1_14_05",
        "label": "Part I, No. 14.5",
        "composer": "Samuel Scheidt",
        "title": "5. Canon super ut, re, mi, fa, sol, la",
        "catalogue": "SSWV 119",
        "pages": {"from": "79", "to": "79"},
        "parts": _open_score_parts(["cantus_1", "cantus_2", "tenor"]),
    },
    {
        "key": "part1_14_canon_06",
        "id": "part1_14_06",
        "label": "Part I, No. 14.6",
        "composer": "Samuel Scheidt",
        "title": "6. Canon ad decimam ad Basin sine pausis. Cantio sacra (Es spricht der Unweisen Mund wohl)",
        "catalogue": "SSWV 120",
        "pages": {"from": "80", "to": "80"},
        "parts": _open_score_parts(["cantus", "tenor", "bassus"]),
    },
    {
        "key": "part1_14_canon_07",
        "id": "part1_14_07",
        "label": "Part I, No. 14.7",
        "composer": "Samuel Scheidt",
        "title": "7. Canon modo superiori ad decimam sine pausis. Cantio sacra (Vater unser im Himmelreich)",
        "catalogue": "SSWV 121",
        "pages": {"from": "80", "to": "80"},
        "parts": _open_score_parts(["cantus", "tenor", "bassus"]),
    },
    {
        "key": "part1_14_canon_08",
        "id": "part1_14_08",
        "label": "Part I, No. 14.8",
        "composer": "Samuel Scheidt",
        "title": "8. Canon in unisono. Magnificat 8. Toni",
        "catalogue": "SSWV 122",
        "pages": {"from": "81", "to": "81"},
        "parts": _open_score_parts(["cantus_1", "cantus_2", "tenor"]),
    },
    {
        "key": "part1_14_canon_09",
        "id": "part1_14_09",
        "label": "Part I, No. 14.9",
        "composer": "Samuel Scheidt",
        "title": "9. Canon in 5. Magnificat 8. Toni",
        "catalogue": "SSWV 123",
        "pages": {"from": "81", "to": "81"},
        "parts": _open_score_parts(["cantus", "altus", "tenor"]),
    },
    {
        "key": "part1_14_canon_10",
        "id": "part1_14_10",
        "label": "Part I, No. 14.10",
        "composer": "Samuel Scheidt",
        "title": "10. Canon contrarius in 5 (In te Domine speravi)",
        "catalogue": "SSWV 124",
        "pages": {"from": "82", "to": "82"},
        "parts": _open_score_parts(["cantus", "altus_1", "altus_2", "bassus"]),
    },
    {
        "key": "part1_14_canon_11",
        "id": "part1_14_11",
        "label": "Part I, No. 14.11",
        "composer": "Samuel Scheidt",
        "title": "11. Canon in unisono. Hymnus: O Lux",
        "catalogue": "SSWV 125",
        "pages": {"from": "82", "to": "82"},
        "parts": _open_score_parts(["cantus_1", "cantus_2", "tenor"]),
    },
    {
        "key": "part1_14_canon_12",
        "id": "part1_14_12",
        "label": "Part I, No. 14.12",
        "composer": "Samuel Scheidt",
        "title": "12. Canon in unisono. Cantio sacra (Vater unser im Himmelreich)",
        "catalogue": "SSWV 126",
        "pages": {"from": "83", "to": "83"},
        "parts": _open_score_parts(["cantus_1", "cantus_2", "tenor"]),
    },
    {
        "key": "part2_01_fuga_contraria",
        "id": "part2_01",
        "label": "Part II, No. 1",
        "composer": "Samuel Scheidt",
        "title": "Fuga Contraria",
        "catalogue": "SSWV 127",
        "pages": {"from": "89", "to": "94"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_02_echo_ad_manuale_duplex",
        "id": "part2_02",
        "label": "Part II, No. 2",
        "composer": "Samuel Scheidt",
        "title": "Echo ad manuale duplex, forte et lene",
        "catalogue": "SSWV 128",
        "pages": {"from": "95", "to": "98"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_03_fuga",
        "id": "part2_03",
        "label": "Part II, No. 3",
        "composer": "Samuel Scheidt",
        "title": "Fuga",
        "catalogue": "SSWV 129",
        "pages": {"from": "99", "to": "103"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_04_herzlich_lieb",
        "id": "part2_04",
        "label": "Part II, No. 4",
        "composer": "Samuel Scheidt",
        "title": "Cantio Sacra: Herzlich lieb hab' ich dich, o Herr!",
        "catalogue": "SSWV 130",
        "pages": {"from": "104", "to": "107"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_05_christ_lag_in_todesbanden",
        "id": "part2_05",
        "label": "Part II, No. 5",
        "composer": "Samuel Scheidt",
        "title": "Cantio Sacra: Christ lag in Todesbanden",
        "catalogue": "SSWV 131",
        "pages": {"from": "108", "to": "114"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_06_fantasia",
        "id": "part2_06",
        "label": "Part II, No. 6",
        "composer": "Samuel Scheidt",
        "title": "Fantasia",
        "catalogue": "SSWV 132",
        "pages": {"from": "115", "to": "119"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_07_christe_qui_lux_es_et_dies",
        "id": "part2_07",
        "label": "Part II, No. 7",
        "composer": "Samuel Scheidt",
        "title": "Hymnus: Christe, qui lux es et dies",
        "catalogue": "SSWV 133",
        "pages": {"from": "120", "to": "125"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_08_cantilena_anglica_fortunae",
        "id": "part2_08",
        "label": "Part II, No. 8",
        "composer": "Samuel Scheidt",
        "title": "Cantilena Anglica Fortunae",
        "catalogue": "SSWV 134",
        "pages": {"from": "126", "to": "128"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_09_gelobet_seist_du_jesu_christ",
        "id": "part2_09",
        "label": "Part II, No. 9",
        "composer": "Samuel Scheidt",
        "title": "Psalmus in die Nativitatis Christi: Gelobet seist du, Jesu Christ",
        "catalogue": "SSWV 135",
        "pages": {"from": "129", "to": "134"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_10_allemande_soll_es_sein",
        "id": "part2_10",
        "label": "Part II, No. 10",
        "composer": "Samuel Scheidt",
        "title": "Allemande (Soll es sein)",
        "catalogue": "SSWV 136",
        "pages": {"from": "135", "to": "141"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_11_allemande_also_gehts",
        "id": "part2_11",
        "label": "Part II, No. 11",
        "composer": "Samuel Scheidt",
        "title": "Allemande: Also geht's, also steht's",
        "catalogue": "SSWV 137",
        "pages": {"from": "142", "to": "146"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part2_12_toccata_in_te_domine_speravi",
        "id": "part2_12",
        "label": "Part II, No. 12",
        "composer": "Samuel Scheidt",
        "title": "Toccata super: In te, Domine, speravi",
        "catalogue": "SSWV 138",
        "pages": {"from": "147", "to": "151"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_01_kyrie_dominicale",
        "id": "part3_01",
        "label": "Part III, No. 1",
        "composer": "Samuel Scheidt",
        "title": "Kyrie dominicale 4. Toni",
        "catalogue": "SSWV 139",
        "pages": {"from": "157", "to": "161"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_02_magnificat_1_toni",
        "id": "part3_02",
        "label": "Part III, No. 2",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 1. Toni",
        "catalogue": "SSWV 140",
        "pages": {"from": "162", "to": "164"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_03_magnificat_2_toni",
        "id": "part3_03",
        "label": "Part III, No. 3",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 2. Toni",
        "catalogue": "SSWV 141",
        "pages": {"from": "165", "to": "167"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_04_magnificat_3_toni",
        "id": "part3_04",
        "label": "Part III, No. 4",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 3. Toni",
        "catalogue": "SSWV 142",
        "pages": {"from": "168", "to": "171"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_05_magnificat_4_toni",
        "id": "part3_05",
        "label": "Part III, No. 5",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 4. Toni",
        "catalogue": "SSWV 143",
        "pages": {"from": "172", "to": "174"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_06_magnificat_5_toni",
        "id": "part3_06",
        "label": "Part III, No. 6",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 5. Toni",
        "catalogue": "SSWV 144",
        "pages": {"from": "175", "to": "177"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_07_magnificat_6_toni",
        "id": "part3_07",
        "label": "Part III, No. 7",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 6. Toni",
        "catalogue": "SSWV 145",
        "pages": {"from": "178", "to": "180"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_08_magnificat_7_toni",
        "id": "part3_08",
        "label": "Part III, No. 8",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 7. Toni",
        "catalogue": "SSWV 146",
        "pages": {"from": "181", "to": "183"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_09_magnificat_8_toni",
        "id": "part3_09",
        "label": "Part III, No. 9",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 8. Toni",
        "catalogue": "SSWV 147",
        "pages": {"from": "184", "to": "187"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_10_magnificat_9_toni",
        "id": "part3_10",
        "label": "Part III, No. 10",
        "composer": "Samuel Scheidt",
        "title": "Magnificat 9. Toni",
        "catalogue": "SSWV 148",
        "pages": {"from": "188", "to": "190"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_11_veni_redemptor_gentium",
        "id": "part3_11",
        "label": "Part III, No. 11",
        "composer": "Samuel Scheidt",
        "title": "Hymnus de adventu Domini: Veni redemptor gentium",
        "catalogue": "SSWV 149",
        "pages": {"from": "191", "to": "193"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_12_a_solis_ortus_cardine",
        "id": "part3_12",
        "label": "Part III, No. 12",
        "composer": "Samuel Scheidt",
        "title": "Hymnus de nativitate Christi: A solis ortus cardine",
        "catalogue": "SSWV 150",
        "pages": {"from": "194", "to": "197"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_13_christe_qui_lux_es_et_dies",
        "id": "part3_13",
        "label": "Part III, No. 13",
        "composer": "Samuel Scheidt",
        "title": "Hymnus Tempore Quadragesimali: Christe, qui lux es et dies",
        "catalogue": "SSWV 151",
        "pages": {"from": "198", "to": "201"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_14_vita_sanctorum_decus_angelorum",
        "id": "part3_14",
        "label": "Part III, No. 14",
        "composer": "Samuel Scheidt",
        "title": "Hymnus de resurrectione Christi: Vita Sanctorum, Decus Angelorum",
        "catalogue": "SSWV 152",
        "pages": {"from": "202", "to": "206"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_15_veni_creator_spiritus",
        "id": "part3_15",
        "label": "Part III, No. 15",
        "composer": "Samuel Scheidt",
        "title": "Hymnus de sancto Spiritu: Veni Creator Spiritus",
        "catalogue": "SSWV 153",
        "pages": {"from": "207", "to": "209"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_16_o_lux_beata_trinitas",
        "id": "part3_16",
        "label": "Part III, No. 16",
        "composer": "Samuel Scheidt",
        "title": "Hymnus de sancta Trinitate: O Lux beata Trinitas",
        "catalogue": "SSWV 154",
        "pages": {"from": "210", "to": "214"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_17_credo_in_unum_deum",
        "id": "part3_17",
        "label": "Part III, No. 17",
        "composer": "Samuel Scheidt",
        "title": "Credo in unum Deum",
        "catalogue": "SSWV 155",
        "pages": {"from": "215", "to": "216"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_18_jesus_christus_unser_heiland",
        "id": "part3_18",
        "label": "Part III, No. 18",
        "composer": "Samuel Scheidt",
        "title": "Psalmus sub Communione: Jesus Christus, unser Heiland",
        "catalogue": "SSWV 156",
        "pages": {"from": "217", "to": "221"},
        "parts": DEFAULT_KEYBOARD_PARTS,
    },
    {
        "key": "part3_19_modus_ludendi_pleno_organo_pedaliter",
        "id": "part3_19",
        "label": "Part III, No. 19",
        "composer": "Samuel Scheidt",
        "title": "Modus ludendi pleno Organo pedaliter",
        "catalogue": "SSWV 157",
        "pages": {"from": "222", "to": "222"},
        "parts": _open_score_parts(["organ_upper", "organ_lower", "organ_pedal"]),
    },
    {
        "key": "part3_20_modus_pleno_organo_pedaliter_benedicamus",
        "id": "part3_20",
        "label": "Part III, No. 20",
        "composer": "Samuel Scheidt",
        "title": "Modus pleno Organo pedaliter: Benedicamus",
        "catalogue": "SSWV 158",
        "pages": {"from": "223", "to": "223"},
        "parts": _open_score_parts(["organ_upper", "organ_lower", "organ_pedal"]),
    },
]


def copy(source: Path, out: Path, target: str) -> None:
    destination = out / target
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    print(f"{source.relative_to(ROOT)} -> {target}")


def build(out: Path) -> dict:
    for name in SITE_FILES:
        copy(ROOT / "site" / name, out, name)

    listed = {
        w["key"]: w
        for w in json.loads((ROOT / WORK_LIST).read_text(encoding="utf-8"))["works"]
    }
    unknown = set(listed) - {w["key"] for w in WORKS}
    if unknown:
        raise SystemExit(f"{WORK_LIST}: {', '.join(sorted(unknown))} not in build_site.WORKS")
    works = []
    for entry in WORKS:
        work = {**entry, "status": "pending"}
        if entry["key"] in listed:
            item = listed[entry["key"]]
            if item["printed_page_range"] != entry["pages"]:
                raise SystemExit(
                    f"{WORK_LIST}: {entry['key']} pages {item['printed_page_range']}, not {entry['pages']}"
                )
            source = ROOT / item["file"]
            target = f"mei/{source.name}"
            copy(source, out, target)
            work.update({
                "catalogue": item.get("catalogue", entry.get("catalogue")),
                "status": item["editorial_status"],
                "mei": target,
                "source": item["file"],
                "report": item["file"].removesuffix(".mei") + "_consistency_report.csv",
                "parts": extract_work_parts(source, item.get("staff_roles")),
            })
        works.append(work)

    index = {"works": works}
    (out / "works.json").write_text(json.dumps(index, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"works.json: {len(works)} works, {sum('mei' in w for w in works)} with MEI")
    return index


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "_site").resolve()
    # OUT is emptied: inside the repository only _site may be used.
    if ROOT.is_relative_to(out) or (out.is_relative_to(ROOT) and not out.is_relative_to(ROOT / "_site")):
        print(f"refusing to empty {out}", file=sys.stderr)
        return 1
    if out.exists():
        shutil.rmtree(out)
    build(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
