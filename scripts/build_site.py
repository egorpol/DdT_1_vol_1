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

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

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

SITE_CATALOG = "validation/site-works.json"


def _unique_json_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _fallback_expand_parts(staff_roles=None, parts=None):
    if parts:
        return [dict(p) for p in parts]
    roles_map = {str(k): str(v) for k, v in (staff_roles or {"1": "organ_upper", "2": "organ_lower"}).items()}
    ordered = sorted(roles_map.keys(), key=lambda s: (0, int(s)) if str(s).isdigit() else (1, str(s)))
    roles = [roles_map[k] for k in ordered]
    if roles == ["organ_upper", "organ_lower"]:
        return [dict(p) for p in DEFAULT_KEYBOARD_PARTS]
    if roles and all(role in ROLE_LABELS for role in roles):
        return _open_score_parts(roles)
    return [
        {"role": role, "label": role, "channel": ch, "program": 19}
        for ch, role in enumerate(roles)
    ]


def _fallback_load_site_works(catalog_path: Path) -> list[dict]:
    data = json.loads(Path(catalog_path).read_text(encoding="utf-8"), object_pairs_hook=_unique_json_pairs)
    if not isinstance(data, dict) or data.get("format_version") != 1 or not isinstance(data.get("works"), list):
        raise SystemExit(f"{catalog_path}: invalid site catalog")
    out = []
    seen_keys, seen_ids = set(), set()
    for raw in data["works"]:
        if not isinstance(raw, dict):
            raise SystemExit(f"{catalog_path}: work entry must be an object")
        key = str(raw.get("key") or "").strip()
        work_id = str(raw.get("id") or "").strip()
        pages = raw.get("pages")
        if not key or not work_id or not isinstance(pages, dict) or "from" not in pages or "to" not in pages:
            raise SystemExit(f"{catalog_path}: invalid work entry {key!r}")
        if key in seen_keys or work_id in seen_ids:
            raise SystemExit(f"{catalog_path}: duplicate key or id")
        seen_keys.add(key)
        seen_ids.add(work_id)
        out.append({
            "key": key,
            "id": work_id,
            "label": str(raw.get("label") or ""),
            "composer": str(raw.get("composer") or "Samuel Scheidt"),
            "title": str(raw.get("title") or ""),
            "catalogue": str(raw.get("catalogue") or ""),
            "pages": {"from": str(pages["from"]), "to": str(pages["to"])},
            "parts": _fallback_expand_parts(raw.get("staff_roles"), raw.get("parts")),
        })
    return out


def load_works(root=ROOT, catalog_path=None) -> list[dict]:
    """Load viewer WORKS from validation/site-works.json (or an explicit catalog path)."""
    root = Path(root)
    path = Path(catalog_path) if catalog_path is not None else (root / SITE_CATALOG)
    if not path.is_file():
        return []
    try:
        from edition_pipeline.site_catalog import load_site_works
        return load_site_works(path)
    except ImportError:
        return _fallback_load_site_works(path)


WORKS = load_works() if (ROOT / SITE_CATALOG).is_file() else []
_LOADED_WORKS = WORKS


def copy(source: Path, out: Path, target: str, *, root: Path | None = None) -> None:
    destination = out / target
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    base = Path(root) if root is not None else ROOT
    try:
        rel = source.relative_to(base)
    except ValueError:
        rel = source
    print(f"{rel} -> {target}")


def build(out: Path, *, root=None, catalog_path=None, work_list=None) -> dict:
    global WORKS, _LOADED_WORKS
    root_path = Path(root) if root is not None else ROOT
    catalog = SITE_CATALOG if catalog_path is None else catalog_path
    list_rel = WORK_LIST if work_list is None else work_list
    catalog_file = Path(catalog) if Path(str(catalog)).is_absolute() else (root_path / catalog)
    listed_path = Path(list_rel) if Path(str(list_rel)).is_absolute() else (root_path / list_rel)
    work_list_label = str(list_rel)

    honor_monkeypatch = WORKS is not _LOADED_WORKS and root is None and catalog_path is None
    if honor_monkeypatch:
        current_works = WORKS
    elif catalog_file.is_file():
        current_works = load_works(root=root_path, catalog_path=catalog_file)
        if root is None and catalog_path is None:
            WORKS = current_works
            _LOADED_WORKS = WORKS
    else:
        current_works = WORKS if honor_monkeypatch or WORKS is not _LOADED_WORKS else []

    listed = {
        w["key"]: w
        for w in json.loads(listed_path.read_text(encoding="utf-8"))["works"]
    }

    for name in SITE_FILES:
        copy(root_path / "site" / name, out, name, root=root_path)

    unknown = set(listed) - {w["key"] for w in current_works}
    if unknown:
        raise SystemExit(f"{work_list_label}: {', '.join(sorted(unknown))} not in build_site.WORKS")
    works = []
    for entry in current_works:
        work = {**entry, "status": "pending"}
        if entry["key"] in listed:
            item = listed[entry["key"]]
            if item["printed_page_range"] != entry["pages"]:
                raise SystemExit(
                    f"{work_list_label}: {entry['key']} pages {item['printed_page_range']}, not {entry['pages']}"
                )
            source = root_path / item["file"]
            target = f"mei/{source.name}"
            copy(source, out, target, root=root_path)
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
