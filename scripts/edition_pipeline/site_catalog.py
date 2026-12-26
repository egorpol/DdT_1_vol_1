"""Data-driven viewer catalog for Band 1 works.

Pure Python standard library. Safe to import under ``python3 -S``.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

SITE_CATALOG_REL = Path("validation/site-works.json")
WORK_ID_RE = re.compile(r"^[a-z0-9_]+$")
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
PUBLIC_WORK_FIELDS = ("key", "id", "label", "composer", "title", "catalogue", "pages", "parts")
DOC_ONLY_FIELDS = ("readme_note", "readme_title", "part_key", "staff_roles")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def load_json_strict(path: Path | str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)


def _ordered_staff_keys(staff_roles: dict[str, str]) -> list[str]:
    return sorted(staff_roles.keys(), key=lambda s: (0, int(s)) if str(s).isdigit() else (1, str(s)))


def expand_site_parts(staff_roles: dict[str, str] | None = None, parts: list[dict] | None = None) -> list[dict]:
    """Expand staff_roles (or explicit parts) into viewer MIDI part declarations."""
    if parts:
        return [dict(p) for p in parts]
    roles_map = {str(k): str(v) for k, v in (staff_roles or {"1": "organ_upper", "2": "organ_lower"}).items()}
    ordered = _ordered_staff_keys(roles_map)
    roles = [roles_map[k] for k in ordered]
    if roles == ["organ_upper", "organ_lower"]:
        return [dict(p) for p in DEFAULT_KEYBOARD_PARTS]
    if roles and all(role in ROLE_LABELS for role in roles):
        return [
            {"role": role, "label": ROLE_LABELS[role], "channel": ch, "program": 19}
            for ch, role in enumerate(roles)
        ]
    return [
        {"role": role, "label": role, "channel": ch, "program": 19}
        for ch, role in enumerate(roles)
    ]


def normalize_site_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a catalog entry with expanded parts and preserved optional metadata."""
    if not isinstance(entry, dict):
        raise ValueError("Site catalog work entry must be an object")
    key = str(entry.get("key") or "").strip()
    work_id = str(entry.get("id") or "").strip()
    if not key:
        raise ValueError("Site catalog work entry is missing a non-empty key")
    if not WORK_ID_RE.fullmatch(work_id):
        raise ValueError(f"Invalid site work id {work_id!r}: must match ^[a-z0-9_]+$")
    pages = entry.get("pages")
    if not isinstance(pages, dict) or "from" not in pages or "to" not in pages:
        raise ValueError(f"Site catalog work {key!r} has invalid pages mapping")
    staff_roles = entry.get("staff_roles")
    parts = entry.get("parts")
    if staff_roles is not None and not isinstance(staff_roles, dict):
        raise ValueError(f"Site catalog work {key!r} has invalid staff_roles")
    if parts is not None and not isinstance(parts, list):
        raise ValueError(f"Site catalog work {key!r} has invalid parts")
    if not staff_roles and not parts:
        staff_roles = {"1": "organ_upper", "2": "organ_lower"}
    normalized = dict(entry)
    normalized["key"] = key
    normalized["id"] = work_id
    normalized["label"] = str(entry.get("label") or "")
    normalized["composer"] = str(entry.get("composer") or "Samuel Scheidt")
    normalized["title"] = str(entry.get("title") or "")
    normalized["catalogue"] = str(entry.get("catalogue") or "")
    normalized["pages"] = {"from": str(pages["from"]), "to": str(pages["to"])}
    if staff_roles is not None:
        normalized["staff_roles"] = {str(k): str(v) for k, v in staff_roles.items()}
    normalized["parts"] = expand_site_parts(normalized.get("staff_roles"), parts if parts else None)
    return normalized


def public_site_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Project a catalog entry onto the viewer WORKS shape, stripping doc-only fields."""
    normalized = normalize_site_entry(entry) if "parts" not in entry or "staff_roles" in entry else dict(entry)
    if "parts" not in normalized:
        normalized = normalize_site_entry(entry)
    public = {field: normalized[field] for field in PUBLIC_WORK_FIELDS if field in normalized}
    public["parts"] = [dict(p) for p in normalized.get("parts") or []]
    public["pages"] = {"from": str(normalized["pages"]["from"]), "to": str(normalized["pages"]["to"])}
    return public


def load_site_works(catalog_path: Path | str) -> list[dict[str, Any]]:
    """Load, validate, and return normalized viewer work dicts (with expanded parts)."""
    path = Path(catalog_path)
    data = load_json_strict(path)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: site catalog must be a JSON object")
    if data.get("format_version") != 1:
        raise ValueError(f"{path}: unsupported format_version {data.get('format_version')!r}")
    works = data.get("works")
    if not isinstance(works, list):
        raise ValueError(f"{path}: site catalog 'works' must be a list")
    seen_keys: set[str] = set()
    seen_ids: set[str] = set()
    out: list[dict[str, Any]] = []
    for raw in works:
        entry = normalize_site_entry(raw)
        if entry["key"] in seen_keys:
            raise ValueError(f"{path}: duplicate work key {entry['key']!r}")
        if entry["id"] in seen_ids:
            raise ValueError(f"{path}: duplicate work id {entry['id']!r}")
        seen_keys.add(entry["key"])
        seen_ids.add(entry["id"])
        out.append(public_site_entry(entry))
    return out


def _atomic_write_json(path: Path, payload: Any) -> None:
    try:
        from .receipts import atomic_write_json
    except Exception:
        atomic_write_json = None  # type: ignore[assignment]
    if atomic_write_json is not None:
        atomic_write_json(path, payload)
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _read_catalog(catalog_path: Path) -> dict[str, Any]:
    if not catalog_path.is_file():
        return {"format_version": 1, "works": []}
    data = load_json_strict(catalog_path)
    if not isinstance(data, dict):
        raise ValueError(f"{catalog_path}: site catalog must be a JSON object")
    if data.get("format_version") not in (None, 1):
        raise ValueError(f"{catalog_path}: unsupported format_version {data.get('format_version')!r}")
    works = data.setdefault("works", [])
    if not isinstance(works, list):
        raise ValueError(f"{catalog_path}: site catalog 'works' must be a list")
    data["format_version"] = 1
    return data


def upsert_site_work(
    catalog_path: Path | str,
    *,
    work_key: str,
    work_id: str,
    label: str,
    composer: str,
    title: str,
    catalogue: str,
    printed_from: str,
    printed_to: str,
    staff_roles: dict[str, str],
    dry_run: bool = False,
    readme_note: str | None = None,
    readme_title: str | None = None,
    part_key: str | None = None,
    parts: list[dict] | None = None,
) -> str:
    """Idempotently insert or update a site-catalog entry. Returns 'insert' or 'update'."""
    if not WORK_ID_RE.fullmatch(work_id):
        raise ValueError(f"work_id {work_id!r} violates site/viewer.js pattern ^[a-z0-9_]+$")
    path = Path(catalog_path)
    data = _read_catalog(path)
    works = data["works"]
    existing_idx = next((i for i, w in enumerate(works) if isinstance(w, dict) and w.get("key") == work_key), None)
    for i, other in enumerate(works):
        if not isinstance(other, dict):
            continue
        if other.get("id") == work_id and other.get("key") != work_key:
            raise ValueError(f"work_id {work_id!r} is already used by {other.get('key')!r} in {path}")
        if existing_idx is not None and i != existing_idx and other.get("id") == work_id:
            raise ValueError(f"work_id {work_id!r} is already used by {other.get('key')!r} in {path}")

    payload: dict[str, Any] = {
        "key": work_key,
        "id": work_id,
        "label": label,
        "composer": composer,
        "title": title,
        "catalogue": catalogue,
        "pages": {"from": str(printed_from), "to": str(printed_to)},
        "staff_roles": {str(k): str(v) for k, v in staff_roles.items()},
    }
    if parts is not None:
        payload["parts"] = parts

    if existing_idx is not None:
        old = dict(works[existing_idx]) if isinstance(works[existing_idx], dict) else {}
        updated = {**old, **payload}
        if readme_note is not None:
            updated["readme_note"] = readme_note
        elif "readme_note" in old:
            updated["readme_note"] = old["readme_note"]
        if readme_title is not None:
            updated["readme_title"] = readme_title
        elif "readme_title" in old:
            updated["readme_title"] = old["readme_title"]
        if part_key is not None:
            updated["part_key"] = part_key
        elif "part_key" in old:
            updated["part_key"] = old["part_key"]
        works[existing_idx] = updated
        action = "update"
    else:
        if readme_note is not None:
            payload["readme_note"] = readme_note
        if readme_title is not None:
            payload["readme_title"] = readme_title
        if part_key is not None:
            payload["part_key"] = part_key
        works.append(payload)
        action = "insert"

    # Re-validate uniqueness after mutation.
    load_like = {"format_version": 1, "works": works}
    seen_keys: set[str] = set()
    seen_ids: set[str] = set()
    for raw in works:
        entry = normalize_site_entry(raw)
        if entry["key"] in seen_keys or entry["id"] in seen_ids:
            raise ValueError(f"{path}: duplicate key or id after upsert")
        seen_keys.add(entry["key"])
        seen_ids.add(entry["id"])

    if not dry_run:
        _atomic_write_json(path, load_like if "format_version" not in data else {**data, "format_version": 1, "works": works})
    return action
