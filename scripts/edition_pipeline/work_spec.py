"""Declarative work_spec.json loading, validation, and cross-page tie checks.

Pure Python standard library. Safe to import under ``python3 -S``.
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

from .fingerprints import sha256_bytes, sha256_file

from .edition_config import EditionConfig, load_edition_config

SPEC_SCHEMA_VERSION = 1
CROSS_PAGE_TIES_FILENAME = "cross_page_ties.json"
WORK_ID_RE = re.compile(r"^[a-z0-9_]+$")
NCNAME_RE = re.compile(r"^[A-Za-z_][\w.\-]*$")
STAFF_RE = re.compile(r"[1-9][0-9]*", re.ASCII)
_DEFAULT_CONFIG = load_edition_config()
DEFAULT_COMPOSER = _DEFAULT_CONFIG.edition.composer
DEFAULT_PAGE_OFFSET = _DEFAULT_CONFIG.source.page_offset
DEFAULT_STAFF_ROLES = dict(_DEFAULT_CONFIG.defaults.staff_roles)
DEFAULT_CANVAS_PREFIX = _DEFAULT_CONFIG.source.iiif_canvas_prefix

REQUIRED_FIELDS = ("work_key", "work_id", "label", "title", "catalogue", "pages")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def load_json_strict(path: Path | str) -> Any:
    data, _digest = load_json_strict_with_digest(path)
    return data


def load_json_strict_with_digest(path: Path | str) -> tuple[Any, str]:
    raw = Path(path).read_bytes()
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    return data, sha256_bytes(raw)


def _as_path(value: Any, root: Path | None) -> Path:
    path = Path(str(value))
    if path.is_absolute() or root is None:
        return path
    return root / path


def _strip_hash(value: str) -> str:
    text = str(value).strip()
    return text[1:] if text.startswith("#") else text


def require_int(value: Any, label: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer, got {value!r}")
    return value


def require_assembly_date(value: Any) -> str:
    text = str(value)
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"assembly_date must be YYYY-MM-DD, got {value!r}") from exc
    if parsed.isoformat() != text:
        raise ValueError(f"assembly_date must be YYYY-MM-DD, got {value!r}")
    return text


def validate_cross_page_ties(ties: Any, *, pages: list[int]) -> list[dict[str, Any]]:
    if not isinstance(ties, list):
        raise ValueError("cross_page_ties must be a list")
    page_list = [require_int(p, "pages entry") for p in pages]
    seen_ids: set[str] = set()
    seen_pairs: set[tuple[int, str, int, str]] = set()
    out: list[dict[str, Any]] = []
    for index, raw in enumerate(ties):
        if not isinstance(raw, dict):
            raise ValueError(f"cross_page_ties[{index}] must be an object")
        if "from_page" not in raw or "to_page" not in raw:
            raise ValueError(f"cross_page_ties[{index}] requires integer from_page and to_page")
        from_page = require_int(raw["from_page"], f"cross_page_ties[{index}].from_page")
        to_page = require_int(raw["to_page"], f"cross_page_ties[{index}].to_page")
        if not isinstance(raw.get("startid"), str) or not isinstance(raw.get("endid"), str):
            raise ValueError(f"cross_page_ties[{index}] startid and endid must be strings")
        startid = _strip_hash(raw.get("startid") or "")
        endid = _strip_hash(raw.get("endid") or "")
        if not startid or not endid:
            raise ValueError(f"cross_page_ties[{index}] requires non-empty startid and endid")
        if from_page not in page_list or to_page not in page_list:
            raise ValueError(
                f"cross_page_ties[{index}] pages {from_page}->{to_page} are not both in work pages {page_list}"
            )
        if page_list.index(to_page) != page_list.index(from_page) + 1:
            raise ValueError(
                f"cross_page_ties[{index}] pages {from_page}->{to_page} are not consecutive in {page_list}"
            )
        record = dict(raw)
        record["from_page"] = from_page
        record["to_page"] = to_page
        record["startid"] = startid
        record["endid"] = endid
        if "id" in raw:
            if not isinstance(raw["id"], str) or not raw["id"]:
                raise ValueError(f"cross_page_ties[{index}] id must be a non-empty string")
            tie_id = raw["id"]
            if not NCNAME_RE.fullmatch(tie_id):
                raise ValueError(f"cross_page_ties[{index}] id {tie_id!r} is not a valid XML NCName")
            if tie_id in seen_ids:
                raise ValueError(f"Duplicate cross-page tie id {tie_id!r}")
            seen_ids.add(tie_id)
            record["id"] = tie_id
        if "staff" in raw:
            staff = raw["staff"]
            if not isinstance(staff, str) or not STAFF_RE.fullmatch(staff):
                raise ValueError(
                    f"cross_page_ties[{index}] staff must be a canonical positive integer string"
                )
            record["staff"] = staff
        if "curvedir" in raw:
            if not isinstance(raw["curvedir"], str):
                raise ValueError(f"cross_page_ties[{index}] curvedir must be a string")
            curvedir = raw["curvedir"]
            if curvedir not in {"above", "below"}:
                raise ValueError(f"cross_page_ties[{index}] curvedir must be 'above' or 'below'")
            record["curvedir"] = curvedir
        if "note" in raw:
            if not isinstance(raw["note"], str):
                raise ValueError(f"cross_page_ties[{index}] note must be a string")
            record["note"] = raw["note"]
        for measure_key in ("from_measure_local", "to_measure_local"):
            if measure_key in raw:
                value = raw[measure_key]
                if type(value) is bool or type(value) not in (str, int) or value == "":
                    raise ValueError(f"cross_page_ties[{index}] {measure_key} must be a non-empty string or integer")
                record[measure_key] = value
        pair = (from_page, startid, to_page, endid)
        if pair in seen_pairs:
            raise ValueError(f"Duplicate cross-page tie endpoints {pair}")
        seen_pairs.add(pair)
        out.append(record)
    return out


def validate_work_level_ops(ops: Any, *, label: str = "work_level_ops") -> list[dict[str, Any]]:
    if not isinstance(ops, list):
        raise ValueError(f"{label} must be a list")
    if not all(isinstance(op, dict) and isinstance(op.get("op"), str) and op.get("op") for op in ops):
        raise ValueError(f"{label}: every work-level op must be an object with a non-empty string 'op' field")
    from ai_editorial_loop.op_registry import OpValidationError, validate_ops

    try:
        validate_ops(ops, scope="work")
    except OpValidationError as exc:
        raise ValueError(f"{label}: {exc}") from exc
    return ops


def _load_ops_file(path: Path) -> tuple[list[dict[str, Any]], str]:
    data, digest = load_json_strict_with_digest(path)
    if isinstance(data, dict) and isinstance(data.get("ops"), list):
        ops = data["ops"]
    elif isinstance(data, list):
        ops = data
    else:
        raise ValueError(f"{path}: work ops file must be a list or an object with 'ops'")
    return validate_work_level_ops(ops, label=str(path)), digest


def validate_work_spec(
    spec: dict[str, Any], *, skip_assemble: bool = False, edition_config: EditionConfig | None = None,
) -> dict[str, Any]:
    cfg = edition_config or _DEFAULT_CONFIG
    if not isinstance(spec, dict):
        raise ValueError("work_spec must be an object")
    schema_version = spec.get("schema_version", SPEC_SCHEMA_VERSION)
    if schema_version != SPEC_SCHEMA_VERSION:
        raise ValueError(f"Unsupported work_spec schema_version {schema_version!r}")
    for req in REQUIRED_FIELDS:
        if not spec.get(req):
            raise ValueError(f"Missing required publish parameter: {req}")
    if not WORK_ID_RE.fullmatch(str(spec["work_id"])):
        raise ValueError(f"Invalid work_id {spec['work_id']!r}: must match ^[a-z0-9_]+$")
    if not isinstance(spec["pages"], list):
        raise ValueError(f"pages must be BSB image numbers, got {spec.get('pages')!r}")
    pages = [require_int(p, "pages entry") for p in spec["pages"]]
    if not pages or any(p <= 0 for p in pages):
        raise ValueError(f"pages must be BSB image numbers > 0, got {pages!r}")
    if pages != sorted(pages) or len(pages) != len(set(pages)):
        raise ValueError(f"pages must be in strictly ascending unique order, got {pages!r}")
    explicit_offset = "page_offset" in spec and spec.get("page_offset") is not None
    if explicit_offset:
        require_int(spec["page_offset"], "page_offset")
    if cfg.source.page_offset == 20 and not explicit_offset and any(p <= 20 for p in pages):
        # Keep publish_work.py compatibility: BSB image numbers must be > 20 unless page_offset is explicit.
        raise ValueError(f"pages must be BSB image numbers > 20, got {pages!r}")
    if not skip_assemble and not spec.get("stage3_dir") and not spec.get("input_meis"):
        raise ValueError("Either stage3_dir or input_meis is required unless --skip-assemble is set")
    if spec.get("assembly_date") not in (None, ""):
        require_assembly_date(spec["assembly_date"])
    if spec.get("cross_page_ties") is not None and spec.get("cross_page_ties_file"):
        raise ValueError("Supply either inline cross_page_ties or cross_page_ties_file, not both")
    if spec.get("work_level_ops") is not None and spec.get("work_ops_file"):
        raise ValueError("Supply either inline work_level_ops or work_ops_file, not both")
    resolved = dict(spec)
    if spec.get("cross_page_ties") is not None:
        resolved["cross_page_ties"] = validate_cross_page_ties(spec["cross_page_ties"], pages=pages)
    if spec.get("work_level_ops") is not None:
        resolved["work_level_ops"] = validate_work_level_ops(spec["work_level_ops"])
    resolved["schema_version"] = SPEC_SCHEMA_VERSION
    resolved["pages"] = pages
    resolved["composer"] = str(spec.get("composer") or cfg.edition.composer)
    resolved["page_offset"] = spec["page_offset"] if explicit_offset else cfg.source.page_offset
    resolved["printed_from"] = str(spec.get("printed_from") or (pages[0] - resolved["page_offset"]))
    resolved["printed_to"] = str(spec.get("printed_to") or (pages[-1] - resolved["page_offset"]))
    resolved["staff_roles"] = {
        str(k): str(v) for k, v in (spec.get("staff_roles") or cfg.defaults.staff_roles).items()
    }
    resolved["consulted_sources"] = list(spec.get("consulted_sources") or [cfg.edition.base_source_id])
    resolved["primary_canvas_prefix"] = str(spec.get("primary_canvas_prefix") or cfg.source.iiif_canvas_prefix)
    resolved.setdefault("resolved_sources", {})
    return resolved


def load_work_spec(
    spec_or_path: dict[str, Any] | Path | str,
    *,
    root: Path | str | None = None,
    overrides: dict[str, Any] | None = None,
    clear_printed_on_pages_override: bool = False,
) -> dict[str, Any]:
    """Load a work spec from a dict or JSON path, applying overrides before resolving companions."""
    root_path = Path(root).resolve() if root is not None else None
    spec_path: Path | None = None
    spec_digest = None
    if isinstance(spec_or_path, dict):
        spec = dict(spec_or_path)
    else:
        spec_path = _as_path(spec_or_path, root_path)
        spec, spec_digest = load_json_strict_with_digest(spec_path)
        if not isinstance(spec, dict):
            raise ValueError(f"{spec_path}: work_spec must be a JSON object")

    if overrides:
        for k, v in overrides.items():
            if v is None:
                continue
            if k == "cross_page_ties_file":
                spec.pop("cross_page_ties", None)
            elif k == "cross_page_ties":
                spec.pop("cross_page_ties_file", None)
            elif k == "work_ops_file":
                spec.pop("work_level_ops", None)
            elif k == "work_level_ops":
                spec.pop("work_ops_file", None)
            spec[k] = v
        if clear_printed_on_pages_override and overrides.get("pages") is not None:
            if overrides.get("printed_from") is None:
                spec.pop("printed_from", None)
            if overrides.get("printed_to") is None:
                spec.pop("printed_to", None)

    resolved_sources: dict[str, Any] = dict(spec.get("resolved_sources") or {})
    if spec_path is not None:
        resolved_sources["work_spec"] = {
            "path": str(spec_path),
            "sha256": spec_digest,
        }
    elif resolved_sources.get("work_spec", {}).get("path"):
        spec_path = Path(str(resolved_sources["work_spec"]["path"]))

    inline_ties = spec.get("cross_page_ties")
    ties_file = spec.get("cross_page_ties_file")
    if inline_ties is not None and ties_file:
        raise ValueError("Supply either inline cross_page_ties or cross_page_ties_file, not both")
    if spec.get("work_level_ops") is not None and spec.get("work_ops_file"):
        raise ValueError("Supply either inline work_level_ops or work_ops_file, not both")

    ties_path: Path | None = None
    if ties_file:
        ties_path = _as_path(ties_file, root_path if spec_path is None else (spec_path.parent if not Path(str(ties_file)).is_absolute() else None))
        if not Path(str(ties_file)).is_absolute() and root_path is not None and not ties_path.is_file():
            candidate = root_path / ties_file
            if candidate.is_file():
                ties_path = candidate
    elif inline_ties is None:
        candidates: list[Path] = []
        if spec_path is not None:
            candidates.append(spec_path.parent / CROSS_PAGE_TIES_FILENAME)
        stage3 = spec.get("stage3_dir")
        if stage3:
            stage3_path = _as_path(stage3, root_path)
            candidates.append(stage3_path / CROSS_PAGE_TIES_FILENAME)
        for candidate in candidates:
            if candidate.is_file():
                ties_path = candidate
                break

    if ties_path is not None:
        loaded, ties_digest = load_json_strict_with_digest(ties_path)
        if isinstance(loaded, dict) and "ties" in loaded:
            loaded = loaded["ties"]
        if not isinstance(loaded, list):
            raise ValueError(f"{ties_path}: cross_page_ties must be a list")
        spec["cross_page_ties"] = loaded
        spec.pop("cross_page_ties_file", None)
        resolved_sources["cross_page_ties"] = {
            "path": str(ties_path),
            "sha256": ties_digest,
        }

    if spec.get("work_ops_file"):
        ops_path = _as_path(spec["work_ops_file"], root_path if spec_path is None else (spec_path.parent if not Path(str(spec["work_ops_file"])).is_absolute() else None))
        if not ops_path.is_file() and root_path is not None and not Path(str(spec["work_ops_file"])).is_absolute():
            alt = root_path / spec["work_ops_file"]
            if alt.is_file():
                ops_path = alt
        ops, ops_digest = _load_ops_file(ops_path)
        spec["work_level_ops"] = ops
        spec.pop("work_ops_file", None)
        resolved_sources["work_ops"] = {"path": str(ops_path), "sha256": ops_digest}
    elif spec.get("work_level_ops") is not None:
        spec["work_level_ops"] = validate_work_level_ops(spec["work_level_ops"])

    spec["resolved_sources"] = resolved_sources
    return validate_work_spec(spec, skip_assemble=True, edition_config=load_edition_config(root_path))
