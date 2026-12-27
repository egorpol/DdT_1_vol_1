"""Deterministic generated documentation helpers with strict comment-marker updates.

Pure Python standard library. Safe to import under ``python3 -S``.
Live Band 1 README.md / CHANGELOG.md / HANDOFF.md are never required to contain markers.
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .edition_config import load_edition_config
from .receipts import atomic_write_bytes
from .site_catalog import load_json_strict

ROOT = Path(__file__).resolve().parents[2]
MEI = "{http://www.music-encoding.org/ns/mei}"
XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
MARKER_RE = re.compile(r"<!-- GENERATED:([A-Za-z0-9_]+):(START|END) -->")
README_SUMMARY_BLOCK = "README_SUMMARY"
README_TABLES_BLOCK = "README_TABLES"
CHANGELOG_STUBS_BLOCK = "CHANGELOG_STUBS"
HANDOFF_STATUS_BLOCK = "HANDOFF_STATUS"
HANDOFF_MAX_BYTES = 1000
_BSB_RE = re.compile(r"(?:bsb\d+_)?(\d{5})")


def _marker(block_name: str, edge: str) -> str:
    return f"<!-- GENERATED:{block_name}:{edge} -->"


def replace_marked_block(text: str, block_name: str, rendered_body: str) -> tuple[str, bool]:
    start = _marker(block_name, "START")
    end = _marker(block_name, "END")
    start_count = text.count(start)
    end_count = text.count(end)
    if start_count == 0 and end_count == 0:
        return text, False
    if start_count != 1 or end_count != 1:
        raise ValueError(
            f"Malformed generated markers for {block_name}: START={start_count}, END={end_count}"
        )
    start_idx = text.find(start)
    end_idx = text.find(end)
    if start_idx >= end_idx:
        raise ValueError(f"Generated markers for {block_name} are reversed or overlapping")
    inner = text[start_idx + len(start):end_idx]
    if "<!-- GENERATED:" in inner:
        raise ValueError(f"Nested generated markers inside {block_name}")

    # Require each marker to occupy its own line (allowing only horizontal whitespace around it)
    # and preserve both complete marker lines verbatim (including trailing spaces and CRLF).
    start_line_begin = text.rfind("\n", 0, start_idx) + 1
    start_line_nl = text.find("\n", start_idx)
    start_line_end = len(text) if start_line_nl == -1 else start_line_nl + 1
    start_line = text[start_line_begin:start_line_end]
    start_stripped = start_line.rstrip("\r\n")
    if start_stripped.strip(" \t") != start:
        raise ValueError(f"Generated START marker for {block_name} must stand on its own line")

    end_line_begin = text.rfind("\n", 0, end_idx) + 1
    end_line_nl = text.find("\n", end_idx)
    end_line_end = len(text) if end_line_nl == -1 else end_line_nl + 1
    end_line = text[end_line_begin:end_line_end]
    end_stripped = end_line.rstrip("\r\n")
    if end_stripped.strip(" \t") != end:
        raise ValueError(f"Generated END marker for {block_name} must stand on its own line")
    if start_line_begin == end_line_begin:
        raise ValueError(f"Generated START and END markers for {block_name} cannot share a line")

    if start_line.endswith("\r\n"):
        newline = "\r\n"
    elif start_line.endswith("\n"):
        newline = "\n"
    elif "\r\n" in text:
        newline = "\r\n"
    else:
        newline = "\n"

    prefix = text[:start_line_end]
    if not prefix.endswith(("\r\n", "\n")):
        prefix += newline
    suffix = text[end_line_begin:]
    body = rendered_body.replace("\r\n", "\n").replace("\n", newline)
    if body and not body.endswith(newline):
        body += newline
    updated = prefix + body + suffix
    return updated, True


def _read_text_preserve(path: Path) -> str:
    with Path(path).open("r", encoding="utf-8", newline="") as stream:
        return stream.read()


def _write_text_preserve(path: Path, text: str) -> None:
    atomic_write_bytes(Path(path), text.encode("utf-8"))


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = load_json_strict(path)
    return data if isinstance(data, dict) else {}


def _load_manifests(root: Path) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    cfg = load_edition_config(root)
    editorial = _read_json(root / cfg.paths.editorial_works)
    site = _read_json(root / cfg.paths.site_works)
    review = _read_json(root / "validation" / "review_status.json")
    site_by_key = {w["key"]: w for w in site.get("works", []) if isinstance(w, dict) and w.get("key")}
    review_by_key = {w["key"]: w for w in review.get("works", []) if isinstance(w, dict) and w.get("key")}
    return editorial, list(editorial.get("works") or []), site_by_key, review_by_key | {"__corpus__": review}


def _part_key(work_key: str, site_entry: dict[str, Any] | None) -> str:
    if site_entry and site_entry.get("part_key"):
        return str(site_entry["part_key"])
    match = re.match(r"^(part\d+)", work_key)
    return match.group(1) if match else "other"


def _mei_fallback_stats(root: Path, rel_file: str) -> dict[str, Any]:
    path = root / rel_file
    stats = {"measures": 0, "bsb_from": None, "bsb_to": None, "ties": 0, "annots": 0}
    if not path.is_file():
        return stats
    tree = ET.parse(path)
    root_el = tree.getroot()
    stats["measures"] = len(root_el.findall(f".//{MEI}measure"))
    stats["ties"] = len(root_el.findall(f".//{MEI}tie"))
    stats["annots"] = len(root_el.findall(f".//{MEI}annot"))
    cfg = load_edition_config(root)
    use_legacy_ids = cfg.source.scan_prefix == load_edition_config().source.scan_prefix
    images: list[int] = []
    for surf in root_el.findall(f".//{MEI}surface"):
        graphic = surf.find(f"{MEI}graphic")
        blob = " ".join(
            part for part in (
                graphic.get("target") if graphic is not None else "",
                surf.get("corresp") or "",
                surf.get(XML_ID) or "",
            ) if part
        )
        number = cfg.parse_page_number(blob)
        if number is None and use_legacy_ids:
            match = _BSB_RE.search(blob)
            number = int(match[1]) if match else None
        if number is not None:
            images.append(number)
    if images:
        stats["bsb_from"] = f"{min(images):0{cfg.source.page_digits}d}"
        stats["bsb_to"] = f"{max(images):0{cfg.source.page_digits}d}"
    return stats


def _work_view(root: Path, work: dict[str, Any], site_by_key: dict, review_by_key: dict) -> dict[str, Any]:
    key = str(work.get("key") or "")
    site = site_by_key.get(key) or {}
    review = review_by_key.get(key) or {}
    pages = list(review.get("pages") or [])
    cfg = load_edition_config(root)
    bsb_images = []
    for page in pages:
        stem = str(page.get("bsb_stem") or "")
        if (number := cfg.parse_page_number(stem)) is not None:
            bsb_images.append(number)
    fallback = None
    if not bsb_images or review.get("total_bars") in (None, 0) and not pages:
        fallback = _mei_fallback_stats(root, str(work.get("file") or ""))
        if not bsb_images and fallback["bsb_from"]:
            bsb_images = [int(fallback["bsb_from"]), int(fallback["bsb_to"])]
    measures = review.get("total_bars")
    if measures in (None, 0):
        fallback = fallback or _mei_fallback_stats(root, str(work.get("file") or ""))
        measures = fallback["measures"]
    printed = work.get("printed_page_range") or site.get("pages") or {}
    title = site.get("readme_title") or site.get("title") or key
    if site.get("readme_note"):
        title = f"{title} ({site['readme_note']})"
    bsb_span = ""
    if bsb_images:
        lo, hi = min(bsb_images), max(bsb_images)
        bsb_span = f"{lo:0{cfg.source.page_digits}d}" if lo == hi else f"{lo:0{cfg.source.page_digits}d}–{hi:0{cfg.source.page_digits}d}"
    printed_span = ""
    if printed.get("from") and printed.get("to"):
        printed_span = (
            str(printed["from"]) if str(printed["from"]) == str(printed["to"])
            else f"{printed['from']}–{printed['to']}"
        )
    mei_stem = Path(str(work.get("file") or f"{key}_corr.mei")).stem
    return {
        "key": key,
        "label": site.get("label") or key,
        "title": title,
        "catalogue": work.get("catalogue") or site.get("catalogue") or "",
        "printed": printed_span,
        "bsb": bsb_span,
        "measures": measures or 0,
        "mei_stem": mei_stem,
        "editorial_status": work.get("editorial_status") or review.get("editorial_status") or "",
        "review_tier": review.get("review_tier") or "",
        "part_key": _part_key(key, site),
        "ties": (fallback or {}).get("ties") if fallback else None,
        "annots": (fallback or {}).get("annots") if fallback else None,
        "site": site,
        "work": work,
        "review": review,
    }


def render_readme_summary(root: Path | str = ROOT) -> str:
    root = Path(root)
    editorial, works, _site, review_by_key = _load_manifests(root)
    corpus = review_by_key.get("__corpus__") or {}
    numbered = {
        (m.group(1) if (m := re.match(r"^(part\d+_\d+)(?:_|$)", str(w.get("key", "")))) else str(w.get("key", "")))
        for w in works
    }
    sswv = sum(1 for w in works if re.match(r"^SSWV\s+\d+\b", str(w.get("catalogue", ""))))
    assembled = sum(1 for w in works if (root / str(w.get("file") or "")).is_file())
    tiers = corpus.get("tiers") or {}
    tier_bits = ", ".join(f"{name} {int(tiers.get(name, 0))}" for name in (
        "human-proofread", "human-sampled", "position-checked", "ai-audited"
    ))
    return (
        f"Assembled {assembled} of {len(works)} listed works "
        f"({len(numbered)} numbered / {sswv} SSWV). "
        f"Review tiers: {tier_bits}."
    )


def render_readme_tables(root: Path | str = ROOT) -> str:
    root = Path(root)
    _editorial, works, site_by_key, review_by_key = _load_manifests(root)
    views = [_work_view(root, work, site_by_key, review_by_key) for work in works]
    # Include pending site-only works.
    listed = {w.get("key") for w in works}
    for key, site in site_by_key.items():
        if key not in listed:
            views.append(_work_view(root, {"key": key, "file": "", "catalogue": site.get("catalogue"),
                                           "printed_page_range": site.get("pages"),
                                           "editorial_status": "pending"}, site_by_key, review_by_key))
    groups: dict[str, list[dict[str, Any]]] = {}
    for view in views:
        groups.setdefault(view["part_key"], []).append(view)
    lines: list[str] = []
    for part in sorted(groups):
        heading = {"part1": "Part I", "part2": "Part II", "part3": "Part III"}.get(part, part)
        lines.append(f"### {heading}")
        lines.append("")
        lines.append("| Work | Title | Catalogue | Printed pages | BSB images | Measures | MEI stem | Editorial Status | Review Tier |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for view in groups[part]:
            lines.append(
                f"| {view['label']} | {view['title']} | {view['catalogue']} | {view['printed']} | "
                f"{view['bsb']} | {view['measures']} | `{view['mei_stem']}` | {view['editorial_status']} | "
                f"{view['review_tier']} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_changelog_stub(work_key: str, *, root: Path | str = ROOT, receipt: dict | None = None) -> str:
    root = Path(root)
    _editorial, works, site_by_key, review_by_key = _load_manifests(root)
    work = next((w for w in works if w.get("key") == work_key), {"key": work_key})
    view = _work_view(root, work, site_by_key, review_by_key)
    fallback = _mei_fallback_stats(root, str(work.get("file") or load_edition_config(root).final_mei_rel(work_key)))
    ties = fallback["ties"]
    annots = fallback["annots"]
    measures = view["measures"] or fallback["measures"]
    bsb = view["bsb"] or (
        fallback["bsb_from"] if fallback["bsb_from"] == fallback["bsb_to"]
        else f"{fallback['bsb_from']}–{fallback['bsb_to']}" if fallback["bsb_from"] else ""
    )
    return (
        f"- `{work_key}_corr.mei` — *{view['title']}* ({view['catalogue']}, pp. {view['printed']}, "
        f"`{bsb}`, {measures} measures, {ties} ties, {annots} annots, {view['review_tier'] or view['editorial_status']}). "
        f"<!-- WORK_KEY:{work_key} -->"
    )


def _changelog_line_matches(line: str, work_key: str) -> bool:
    if re.search(rf"<!-- WORK_KEY:{re.escape(work_key)} -->", line):
        return True
    return bool(
        re.search(rf"`{re.escape(work_key)}_corr\.mei`", line)
        or re.search(rf"`{re.escape(work_key)}\.mei`", line)
    )


def upsert_changelog_stub(text: str, work_key: str, stub: str, *, block_name: str = CHANGELOG_STUBS_BLOCK) -> str:
    start = _marker(block_name, "START")
    end = _marker(block_name, "END")
    if start not in text and end not in text:
        return text
    updated, changed = replace_marked_block(text, block_name, "")  # validate markers first
    # Re-read inner body from original after validation.
    start_idx = text.find(start) + len(start)
    end_idx = text.find(end)
    inner = text[start_idx:end_idx]
    stub_line = stub.strip()
    lines = inner.splitlines()
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        if _changelog_line_matches(line, work_key):
            if not replaced:
                new_lines.append(stub_line)
                replaced = True
            continue
        new_lines.append(line)
    if not replaced:
        # Keep a leading newline after START.
        body_lines = [ln for ln in new_lines if ln.strip()]
        body_lines.append(stub_line)
        new_inner = "\n" + "\n".join(body_lines) + "\n"
    else:
        new_inner = "\n".join(new_lines)
        if not new_inner.startswith("\n"):
            new_inner = "\n" + new_inner
        if not new_inner.endswith("\n"):
            new_inner += "\n"
    rebuilt, _ = replace_marked_block(text, block_name, new_inner.lstrip("\n") if new_inner.startswith("\n") else new_inner)
    return rebuilt


def render_handoff_status(root: Path | str = ROOT) -> str:
    root = Path(root)
    editorial, works, _site, review_by_key = _load_manifests(root)
    corpus = review_by_key.get("__corpus__") or {}
    works_manifest = _read_json(root / load_edition_config(root).paths.works_manifest)
    site_path = root / load_edition_config(root).paths.site_works
    site = _read_json(site_path) if site_path.is_file() else {}
    editorial_by_key = {str(w.get("key")): w for w in works if w.get("key")}
    works_by_key = {str(w.get("key")): w for w in (works_manifest.get("works") or []) if isinstance(w, dict) and w.get("key")}
    site_by_key = {str(w.get("key")): w for w in (site.get("works") or []) if isinstance(w, dict) and w.get("key")}
    sync = bool(site_path.is_file()) and set(editorial_by_key) == set(works_by_key)
    if sync:
        for key, work in editorial_by_key.items():
            works_entry = works_by_key.get(key)
            site_entry = site_by_key.get(key)
            if works_entry is None or site_entry is None:
                sync = False
                break
            ed_cat = str(work.get("catalogue") or "")
            if str(works_entry.get("catalogue") or "") != ed_cat or str(site_entry.get("catalogue") or "") != ed_cat:
                sync = False
                break
            printed = work.get("printed_page_range") or {}
            w_printed = works_entry.get("printed_page_range") or {}
            pages = site_entry.get("pages") or {}
            ed_from, ed_to = str(printed.get("from") or ""), str(printed.get("to") or "")
            if (
                str(w_printed.get("from") or "") != ed_from
                or str(w_printed.get("to") or "") != ed_to
                or str(pages.get("from") or "") != ed_from
                or str(pages.get("to") or "") != ed_to
            ):
                sync = False
                break
    tiers = corpus.get("tiers") or {}
    text = (
        f"**Status:** {corpus.get('total_works', len(works))} works / "
        f"{corpus.get('total_pages', 0)} pages / {corpus.get('total_systems', 0)} systems / "
        f"{corpus.get('total_bars', 0)} bars. "
        f"Tiers: human-proofread {int(tiers.get('human-proofread', 0))}, "
        f"human-sampled {int(tiers.get('human-sampled', 0))}, "
        f"position-checked {int(tiers.get('position-checked', 0))}, "
        f"ai-audited {int(tiers.get('ai-audited', 0))}. "
        f"Manifests {'in sync' if sync else 'out of sync'}."
    )
    encoded = text.encode("utf-8")
    if len(encoded) > HANDOFF_MAX_BYTES:
        text = encoded[:HANDOFF_MAX_BYTES].decode("utf-8", errors="ignore")
    return text


def _targets(include_handoff: bool) -> list[tuple[str, str, str]]:
    items = [
        ("README.md", README_SUMMARY_BLOCK, "summary"),
        ("README.md", README_TABLES_BLOCK, "tables"),
        ("CHANGELOG.md", CHANGELOG_STUBS_BLOCK, "changelog"),
    ]
    if include_handoff:
        items.append(("HANDOFF.md", HANDOFF_STATUS_BLOCK, "handoff"))
    return items


def _render_named(kind: str, root: Path) -> str:
    if kind == "summary":
        return render_readme_summary(root)
    if kind == "tables":
        return render_readme_tables(root)
    if kind == "handoff":
        return render_handoff_status(root)
    return ""


def sync_docs(root: Path | str = ROOT, *, dry_run: bool = False, include_handoff: bool = True) -> dict[str, Any]:
    root = Path(root)
    result: dict[str, Any] = {"ok": True, "updated": [], "unmarked": [], "errors": [], "dry_run": dry_run}
    files: dict[str, str] = {}
    for filename, block, kind in _targets(include_handoff):
        path = root / filename
        if not path.is_file():
            if filename == "HANDOFF.md":
                continue
            result["errors"].append(f"missing {filename}")
            result["ok"] = False
            continue
        files.setdefault(filename, _read_text_preserve(path))
        try:
            body = files[filename]
            if kind == "changelog":
                # Leave changelog stubs to explicit upserts; sync only validates markers.
                _updated, changed = replace_marked_block(body, block, _inner_or_empty(body, block))
                if not changed:
                    result["unmarked"].append(f"{filename}:{block}")
                continue
            rendered = _render_named(kind, root)
            new_text, changed = replace_marked_block(body, block, rendered)
            if not changed:
                result["unmarked"].append(f"{filename}:{block}")
            elif new_text != body:
                files[filename] = new_text
                result["updated"].append(f"{filename}:{block}")
        except ValueError as exc:
            result["ok"] = False
            result["errors"].append(str(exc))
    if not dry_run and result["ok"]:
        for filename, text in files.items():
            path = root / filename
            if _read_text_preserve(path) != text:
                _write_text_preserve(path, text)
    return result


def _inner_or_empty(text: str, block_name: str) -> str:
    start = _marker(block_name, "START")
    end = _marker(block_name, "END")
    if start not in text or end not in text:
        return ""
    start_idx = text.find(start) + len(start)
    end_idx = text.find(end)
    return text[start_idx:end_idx].strip("\n")


def check_docs(root: Path | str = ROOT, *, include_handoff: bool = True) -> dict[str, Any]:
    root = Path(root)
    report: dict[str, Any] = {"ok": True, "checked": [], "drifted": [], "unmarked": [], "errors": []}
    for filename, block, kind in _targets(include_handoff):
        path = root / filename
        if not path.is_file():
            if filename == "HANDOFF.md":
                continue
            report["ok"] = False
            report["errors"].append(f"missing {filename}")
            continue
        text = _read_text_preserve(path)
        start = _marker(block, "START")
        end = _marker(block, "END")
        if start not in text and end not in text:
            report["unmarked"].append(f"{filename}:{block}")
            continue
        try:
            if kind == "changelog":
                replace_marked_block(text, block, _inner_or_empty(text, block))
                report["checked"].append(f"{filename}:{block}")
                inner = _inner_or_empty(text, block)
                stale = False
                seen_keys: dict[str, int] = {}
                for raw_line in inner.splitlines():
                    match = re.search(r"<!-- WORK_KEY:([A-Za-z0-9_]+) -->", raw_line)
                    if not match:
                        continue
                    key = match.group(1)
                    seen_keys[key] = seen_keys.get(key, 0) + 1
                    expected = render_changelog_stub(key, root=root).strip()
                    if raw_line.strip() != expected or seen_keys[key] > 1:
                        stale = True
                        break
                if stale:
                    report["drifted"].append(f"{filename}:{block}")
                    report["ok"] = False
                continue
            rendered = _render_named(kind, root)
            new_text, changed = replace_marked_block(text, block, rendered)
            report["checked"].append(f"{filename}:{block}")
            if not changed:
                report["unmarked"].append(f"{filename}:{block}")
            elif new_text != text:
                report["drifted"].append(f"{filename}:{block}")
                report["ok"] = False
        except ValueError as exc:
            report["ok"] = False
            report["errors"].append(str(exc))
    return report
