"""Transactional work finalization: stage, validate, promote, and receipt.

Heavy imports (Verovio, rest placement, gate, assemble) stay lazy so this module
is never pulled in by ``edition_pipeline.__init__``.
"""
from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from .exceptions import LedgerError, ReplayMismatchError
from .fingerprints import normalize_repo_path, sha256_bytes, sha256_file, sha256_json
from .ledger import LEDGER_FILENAME, _append_locked, _lock_ledger_directory, ledger_head_sha256, verify_ledger_chain
from .receipts import atomic_write_bytes, atomic_write_json, build_finalization_receipt, write_receipt
from .edition_config import EditionConfig, load_edition_config
from .site_catalog import WORK_ID_RE, load_json_strict, upsert_site_work
from .work_spec import load_work_spec, validate_work_spec

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

_DEFAULT_CONFIG = load_edition_config(ROOT)
DEFAULT_CANVAS_PREFIX = _DEFAULT_CONFIG.source.iiif_canvas_prefix
DEFAULT_STAFF_ROLES = dict(_DEFAULT_CONFIG.defaults.staff_roles)
KNOWN_ROLE_LABELS = {
    "organ_upper", "organ_lower", "organ_pedal",
    "keyboard_upper", "keyboard_lower",
    "cantus", "cantus_1", "cantus_2",
    "altus", "altus_1", "altus_2",
    "tenor", "tenor_1", "tenor_2", "tenor_3", "tenor_4",
    "bassus",
}
REOPEN_STATUSES_BLOCKED = {None, "corrected", "finalized"}

PROMOTION_STEPS = (
    "promote_mei",
    "promote_manifests",
    "refresh_reports",
    "build_site",
    "ledger_commit",
    "write_receipt",
)


def _ensure_scripts() -> None:
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))


def count_exact_svg_rest_collisions(mei_source: Path | bytes) -> list[dict[str, Any]]:
    """Render MEI via Verovio and return any exact SVG bounding-box collisions on rests."""
    _ensure_scripts()
    from ai_editorial_loop.locale_guard import ensure_c_locale
    import fix_rest_placements

    ensure_c_locale()
    mei_bytes = mei_source.read_bytes() if isinstance(mei_source, Path) else mei_source
    rendered = fix_rest_placements._render_and_extract(mei_bytes)
    collisions: list[dict[str, Any]] = []
    for mid, mr in rendered.items():
        for rid, rinfo in mr.rests.items():
            for item in mr.ink:
                if item.owner_id == rid or item.kind == "curve":
                    continue
                if fix_rest_placements._boxes_overlap(rinfo.bbox, item.bbox, pad_x=0.0, pad_y=0.0):
                    collisions.append({
                        "measure_id": mid,
                        "rest_id": rid,
                        "staff_n": rinfo.staff_n,
                        "layer_n": getattr(rinfo, "layer_n", None),
                        "collider_kind": item.kind,
                        "collider_owner": item.owner_id,
                    })
                    break
    return collisions


def _sync_manifest_scope_counts(data: dict[str, Any]) -> None:
    scope = data.get("scope")
    if not isinstance(scope, str) or not scope.strip():
        return
    works = data.get("works") or []
    numbered = {
        (m.group(1) if (m := re.match(r"^(part\d+_\d+)(?:_|$)", str(w.get("key", "")))) else str(w.get("key", "")))
        for w in works
    }
    sswv = sum(1 for w in works if re.match(r"^SSWV\s+\d+\b", str(w.get("catalogue", ""))))
    scope = re.sub(
        r"\b\d+\s+numbered\s+works?\b",
        f"{len(numbered)} numbered {'work' if len(numbered) == 1 else 'works'}",
        scope,
        flags=re.IGNORECASE,
    )
    scope = re.sub(
        r"\b\d+\s+SSWV\s+works?\b",
        f"{sswv} SSWV {'work' if sswv == 1 else 'works'}",
        scope,
        flags=re.IGNORECASE,
    )
    data["scope"] = scope


def _protect_review_binding(old: dict[str, Any], *, explicit_status: str | None, current_mei_sha256: str | None) -> dict[str, Any]:
    review = old.get("review")
    if not isinstance(review, dict) or not current_mei_sha256:
        return {"review": review, "prior_review": old.get("prior_review"), "editorial_status": explicit_status or old.get("editorial_status")}
    recorded = review.get("input_sha256")
    if not recorded or recorded == current_mei_sha256:
        return {"review": review, "prior_review": old.get("prior_review"), "editorial_status": explicit_status or old.get("editorial_status")}
    if explicit_status in REOPEN_STATUSES_BLOCKED:
        raise RuntimeError(
            "MEI bytes changed relative to review.input_sha256; reopen the work with "
            "editorial_status='ai-audited-pending-human-review' or renew the review before finalizing"
        )
    return {
        "review": None,
        "prior_review": review,
        "editorial_status": explicit_status,
    }


def upsert_work_manifest(
    manifest_path: Path,
    *,
    work_key: str,
    rel_file: str,
    catalogue: str,
    printed_from: str,
    printed_to: str,
    staff_roles: dict[str, str],
    consulted_sources: list[str],
    primary_canvas_prefix: str,
    explicit_status: str | None = None,
    dry_run: bool = False,
    rel_final_file: str | None = None,
    current_mei_sha256: str | None = None,
) -> str:
    """Idempotently insert or update a work record in editorial-works.json / works.json."""
    data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    works = data.setdefault("works", [])
    existing_idx = next((i for i, w in enumerate(works) if w.get("key") == work_key), None)

    if existing_idx is not None:
        old = works[existing_idx]
        binding = _protect_review_binding(old, explicit_status=explicit_status, current_mei_sha256=current_mei_sha256)
        updated = {
            **old,
            "key": work_key,
            "file": rel_file,
            "catalogue": catalogue,
            "consulted_sources": list(consulted_sources),
            "printed_page_range": {"from": printed_from, "to": printed_to},
            "primary_canvas_prefix": primary_canvas_prefix,
            "staff_roles": dict(staff_roles),
            "editorial_status": binding["editorial_status"] or "ai-audited-pending-human-review",
            "review": binding["review"],
            "annotation_reviews": old.get("annotation_reviews", {}),
        }
        if binding.get("prior_review") is not None:
            updated["prior_review"] = binding["prior_review"]
        updated.pop("final_file", None)
        works[existing_idx] = updated
        action = "update"
    else:
        works.append({
            "key": work_key,
            "file": rel_file,
            "catalogue": catalogue,
            "consulted_sources": list(consulted_sources),
            "printed_page_range": {"from": printed_from, "to": printed_to},
            "primary_canvas_prefix": primary_canvas_prefix,
            "staff_roles": dict(staff_roles),
            "editorial_status": explicit_status or "ai-audited-pending-human-review",
            "review": None,
            "annotation_reviews": {},
        })
        action = "insert"

    _sync_manifest_scope_counts(data)

    if not dry_run:
        atomic_write_bytes(Path(manifest_path), (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return action


def _upsert_manifest_bytes(
    manifest_path: Path,
    **kwargs: Any,
) -> tuple[str, bytes]:
    original = Path(manifest_path).read_bytes() if Path(manifest_path).is_file() else b""
    with tempfile.TemporaryDirectory(prefix="manifest-plan-") as tmp:
        tmp_path = Path(tmp) / Path(manifest_path).name
        tmp_path.write_bytes(original or b'{"works": []}\n')
        action = upsert_work_manifest(tmp_path, dry_run=False, **kwargs)
        return action, tmp_path.read_bytes()


class _Transaction:
    def __init__(self) -> None:
        self.backups: dict[Path, tuple[bytes, tuple[int, int]] | None] = {}
        self.dir_swaps: list[dict[str, Any]] = []

    def snapshot(self, path: Path) -> None:
        path = Path(path)
        if path in self.backups:
            return
        if path.exists() or path.is_symlink():
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Refusing to snapshot non-regular destination {path}")
            st = path.stat()
            self.backups[path] = (path.read_bytes(), (st.st_atime_ns, st.st_mtime_ns))
        else:
            self.backups[path] = None

    def register_dir_swap(
        self,
        *,
        target: Path,
        staged: Path,
        backup: Path | None,
        created: bool,
        had_existing: bool | None = None,
    ) -> None:
        self.dir_swaps.append({
            "target": Path(target),
            "staged": Path(staged),
            "backup": Path(backup) if backup is not None else None,
            "created": created,
            "had_existing": (not created) if had_existing is None else bool(had_existing),
            "promoted": False,
        })

    def restore(self) -> None:
        for swap in reversed(self.dir_swaps):
            target = swap["target"]
            backup = swap["backup"]
            staged = swap["staged"]
            had_existing = bool(swap.get("had_existing"))
            if backup is not None and backup.exists():
                if target.exists() or target.is_symlink():
                    if target.is_dir() and not target.is_symlink():
                        shutil.rmtree(target)
                    elif target.is_file() or target.is_symlink():
                        target.unlink()
                os.replace(backup, target)
            elif (not had_existing) and target.exists() and (staged == target or not staged.exists()):
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                elif target.is_file() or target.is_symlink():
                    target.unlink()
            if staged != target and staged.exists():
                if staged.is_dir() and not staged.is_symlink():
                    shutil.rmtree(staged, ignore_errors=True)
                elif staged.is_file() or staged.is_symlink():
                    staged.unlink()
        for path, payload in self.backups.items():
            if payload is None:
                if path.is_symlink() or path.is_file():
                    path.unlink()
            else:
                data, times = payload
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(path, data)
                os.utime(path, ns=times)

    def commit_dir_backups(self) -> None:
        for swap in self.dir_swaps:
            backup = swap.get("backup")
            if backup is not None and Path(backup).exists():
                shutil.rmtree(backup, ignore_errors=True)
            staged = swap.get("staged")
            target = swap.get("target")
            if staged is None or not Path(staged).exists():
                continue
            # In-place generated dirs (review *_edited_renders) register staged == target.
            # Deleting that path on commit would erase the just-published render directory.
            if target is not None and (
                Path(staged) == Path(target) or _paths_alias(Path(staged), Path(target))
            ):
                continue
            shutil.rmtree(staged, ignore_errors=True)


def _maybe_fail(step: str, fail_after: str | None) -> None:
    if fail_after and fail_after == step:
        raise RuntimeError(f"Injected failure after {step}")


def _resolve_path(value: Any, root: Path) -> Path | None:
    if value in (None, ""):
        return None
    path = Path(str(value))
    return path if path.is_absolute() else (root / path)


def _canon_value(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _canon_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canon_value(v) for v in value]
    return value


def _plan_finalize_review_outputs(
    mei_path: Path | None,
    *,
    work_key: str,
    review_dir: Path,
    spec_pages: list[Any],
    edition_config: EditionConfig = _DEFAULT_CONFIG,
) -> list[dict[str, Any]]:
    """Plan review HTML/sidecar paths from MEI surfaces, falling back to spec pages."""
    if mei_path is not None and Path(mei_path).is_file():
        from render_3pane_review import plan_work_review_outputs

        planned = plan_work_review_outputs(
            Path(mei_path), work_key=work_key, out_dir=review_dir, edition_config=edition_config,
        )
        if spec_pages:
            surface_pages = [int(item["page_no"]) for item in planned]
            expected = [int(p) for p in spec_pages]
            if surface_pages != expected:
                raise ValueError(
                    f"Work MEI surfaces {surface_pages} do not match spec pages {expected} for {work_key}"
                )
        return planned
    planned = []
    for idx, page_no in enumerate(spec_pages, start=1):
        html = review_dir / f"review_{work_key}_p{idx:02d}_{int(page_no):0{edition_config.source.page_digits}d}.html"
        planned.append({
            "page_idx": idx,
            "page_no": int(page_no),
            "html": html,
            "sidecar": html.with_suffix(".meta.json"),
            "html_name": html.name,
        })
    return planned


def _paths_alias(left: Path, right: Path) -> bool:
    try:
        if left.resolve() == right.resolve():
            return True
    except OSError:
        pass
    if left.exists() and right.exists():
        try:
            return left.samefile(right)
        except OSError:
            return False
    return False


def _require_regular_or_absent(path: Path, role: str) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{role} destination {path} must be absent or a regular file")


def _parse_versus_headings(items: list[str] | dict[str, str] | None) -> dict[tuple[int, str], str]:
    out: dict[tuple[int, str], str] = {}
    if not items:
        return out
    if isinstance(items, dict):
        for loc, txt in items.items():
            p_s, m_s = str(loc).split(":", 1)
            out[(int(p_s), str(m_s))] = str(txt).strip()
        return out
    for raw in items:
        loc, txt = raw.split("=", 1)
        p_s, m_s = loc.split(":", 1)
        out[(int(p_s), m_s)] = txt.strip()
    return out


def _parse_versus_meters(
    items: list[str] | dict[str, dict[str, str] | str] | None,
) -> dict[tuple[int, str], dict[str, str]]:
    out: dict[tuple[int, str], dict[str, str]] = {}
    if not items:
        return out
    if isinstance(items, dict):
        for loc, val in items.items():
            p_s, m_s = str(loc).split(":", 1)
            if isinstance(val, dict):
                out[(int(p_s), str(m_s))] = {str(k): str(v) for k, v in val.items()}
            else:
                parts = str(val).split(":")
                cu = parts[0].split("/")
                d = {"count": cu[0], "unit": cu[1]}
                if len(parts) > 1 and parts[1]:
                    d["sym"] = parts[1]
                out[(int(p_s), str(m_s))] = d
        return out
    for raw in items:
        loc, spec = raw.split("=", 1)
        p_s, m_s = loc.split(":", 1)
        parts = spec.split(":")
        cu = parts[0].split("/")
        d = {"count": cu[0], "unit": cu[1]}
        if len(parts) > 1 and parts[1]:
            d["sym"] = parts[1]
        out[(int(p_s), m_s)] = d
    return out


def _collision_error(scope: str, items: list[dict[str, Any]]) -> RuntimeError:
    return RuntimeError(
        f"{scope} has {len(items)} exact SVG rest collision(s): {json.dumps(items, ensure_ascii=False)}"
    )


def _legacy_py_works(path: Path) -> bool:
    if path.suffix != ".py" or not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    return bool(re.search(r"^WORKS\s*=\s*\[", text, re.M))


def _site_catalog_action(
    catalog_path: Path,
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
    dry_run: bool,
    readme_note: str | None = None,
) -> str:
    return upsert_site_work(
        catalog_path,
        work_key=work_key,
        work_id=work_id,
        label=label,
        composer=composer,
        title=title,
        catalogue=catalogue,
        printed_from=printed_from,
        printed_to=printed_to,
        staff_roles=staff_roles,
        dry_run=dry_run,
        readme_note=readme_note,
    )


def _resolve_ledger_path(
    *,
    ledger_path: Path | None,
    spec: dict[str, Any],
    root: Path,
    stage3_dir: Path | None,
    input_meis: list[Path],
) -> Path | None:
    if ledger_path is None and spec.get("ledger_path"):
        ledger_path = Path(spec["ledger_path"])
    if ledger_path is not None:
        path = Path(ledger_path)
        return path if path.is_absolute() else (root / path)
    ledger_dir = stage3_dir or (input_meis[0].parent if input_meis else None)
    if ledger_dir is None:
        return None
    candidates = [ledger_dir / LEDGER_FILENAME, ledger_dir.parent / LEDGER_FILENAME]
    existing = [path for path in candidates if path.exists() or path.is_symlink()]
    if len(existing) > 1:
        raise LedgerError("Multiple default ledgers found. Supply --ledger.")
    if existing:
        return existing[0]
    return candidates[0]


def _infer_stage3_dirs(stage3_dir: Path | None, input_meis: list[Path]) -> list[Path]:
    if stage3_dir is not None:
        return [stage3_dir]
    parents = []
    for path in input_meis:
        if path.parent not in parents:
            parents.append(path.parent)
    return parents


def _merge_position_reports(reports: list[dict[str, Any]]) -> dict[str, Any]:
    if not reports:
        return {"passed": True, "unresolved_flag_count": 0, "unresolved_hold_count": 0, "unresolved_flags": [], "unresolved_holds": []}
    merged = dict(reports[0])
    flags = []
    holds = []
    for report in reports:
        flags.extend(report.get("unresolved_flags") or [])
        holds.extend(report.get("unresolved_holds") or [])
    merged["unresolved_flags"] = flags
    merged["unresolved_holds"] = holds
    merged["unresolved_flag_count"] = len(flags)
    merged["unresolved_hold_count"] = len(holds)
    merged["passed"] = all(report.get("passed", True) for report in reports)
    return merged


def _swap_directory(tx: _Transaction, staged: Path, target: Path) -> None:
    backup = None
    had_existing = target.exists() or target.is_symlink()
    if had_existing:
        if target.is_symlink() or not target.is_dir():
            raise ValueError(f"Directory destination {target} must be absent or a directory")
        backup = target.parent / f".{target.name}.bak-{uuid.uuid4().hex}"
    tx.register_dir_swap(target=target, staged=staged, backup=backup, created=not had_existing)
    tx.dir_swaps[-1]["had_existing"] = had_existing
    if backup is not None:
        os.replace(target, backup)
    os.replace(staged, target)
    tx.dir_swaps[-1]["promoted"] = True


def _prepare_dir_backup(tx: _Transaction, target: Path) -> None:
    """Register rollback for an in-place generated directory (e.g., review *_edited_renders)."""
    backup = None
    had_existing = target.exists() or target.is_symlink()
    if had_existing:
        if target.is_symlink() or not target.is_dir():
            raise ValueError(f"Directory destination {target} must be absent or a directory")
        backup = target.parent / f".{target.name}.bak-{uuid.uuid4().hex}"
    tx.register_dir_swap(target=target, staged=target, backup=backup, created=not had_existing, had_existing=had_existing)
    if backup is not None:
        os.replace(target, backup)


@contextmanager
def _lock_repo_publication(root: Path):
    """Serialize shared repository publication state via directory-fd flock (no lockfile created)."""
    lock_dir = Path(root) / "validation"
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _ensure_dir_tracked(path: Path, created_dirs: list[Path], root: Path) -> None:
    """Create ``path`` if absent and record only directories newly created by this call."""
    missing = _missing_ancestors(path, root)
    if missing:
        path.mkdir(parents=True, exist_ok=True)
        for d in missing:
            if d not in created_dirs:
                created_dirs.append(d)


def _lexical(path: Path, root: Path) -> Path:
    path = Path(path)
    if not path.is_absolute():
        path = root / path
    return Path(os.path.abspath(path))


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        try:
            Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(parent)))
            return True
        except ValueError:
            return False


def _guard_protected_site(root: Path, target: Path, role: str) -> None:
    root_r = root.resolve()
    target_r = Path(target).resolve()
    if root_r.is_relative_to(target_r):
        raise ValueError(f"{role} {target} must not be the repository root or an ancestor")
    if target_r.is_relative_to(root_r) and not target_r.is_relative_to(root_r / "_site"):
        raise ValueError(f"{role} {target} is inside the repository but outside {root_r / '_site'}")


def _missing_ancestors(path: Path, root: Path) -> list[Path]:
    missing: list[Path] = []
    current = Path(os.path.abspath(path))
    root_abs = Path(os.path.abspath(root))
    if current != root_abs and root_abs not in current.parents:
        return missing
    while current != root_abs:
        if not current.exists() and not current.is_symlink():
            missing.append(current)
        current = current.parent
    return missing


def _remove_created_dirs(paths: list[Path]) -> None:
    for path in sorted({Path(p) for p in paths}, key=lambda item: len(item.parts), reverse=True):
        if not path.exists() or path.is_symlink() or not path.is_dir():
            continue
        try:
            path.rmdir()
        except OSError:
            shutil.rmtree(path, ignore_errors=True)


def _dir_conflicts(directory: Path, other: Path) -> bool:
    return _is_relative_to(directory, other) or _is_relative_to(other, directory)


@contextmanager
def _isolated_sys_modules(root: Path):
    path_before = list(sys.path)
    modules_before = set(sys.modules)
    try:
        yield
    finally:
        sys.path[:] = path_before
        root_prefix = str(Path(root).resolve())
        for name in list(sys.modules):
            if name in modules_before:
                continue
            module = sys.modules.get(name)
            filename = str(getattr(module, "__file__", "") or "")
            if filename.startswith(root_prefix):
                sys.modules.pop(name, None)


def _load_build_site_module(build_site_path: Path):
    if not build_site_path.is_file():
        import build_site as build_site_mod
        return build_site_mod
    spec = importlib.util.spec_from_file_location(f"build_site_{uuid.uuid4().hex}", build_site_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load build_site module from {build_site_path}")
    module = importlib.util.module_from_spec(spec)
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except SystemExit as exc:
        code = exc.code
        if code not in (0, None):
            raise RuntimeError(f"build_site.py exited during import with code {code}") from exc
    finally:
        sys.dont_write_bytecode = prev_dont_write
    if not callable(getattr(module, "build", None)):
        raise RuntimeError(f"{build_site_path} does not define build()")
    return module


def _restore_report_backups(root: Path, existed: bool, before_names: set[str]) -> None:
    backup_root = root / "validation" / "report-backups"
    if not backup_root.exists():
        return
    if not existed:
        if backup_root.is_dir() and not backup_root.is_symlink():
            shutil.rmtree(backup_root, ignore_errors=True)
        return
    if not backup_root.is_dir():
        return
    for child in list(backup_root.iterdir()):
        if child.name not in before_names:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            elif child.is_file() or child.is_symlink():
                child.unlink()


def _csv_paths_from_manifest(manifest_bytes: bytes | None, root: Path, fallback_mei: Path) -> list[Path]:
    paths = [fallback_mei.with_name(fallback_mei.stem + "_consistency_report.csv")]
    if not manifest_bytes:
        return paths
    try:
        data = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return paths
    for work in data.get("works") or []:
        rel = work.get("file")
        if not rel:
            continue
        mei = Path(rel)
        if not mei.is_absolute():
            mei = root / mei
        paths.append(mei.with_name(mei.stem + "_consistency_report.csv"))
    # unique preserve order
    seen: set[Path] = set()
    out: list[Path] = []
    for path in paths:
        resolved = path if path.is_absolute() else (root / path)
        if resolved not in seen:
            seen.add(resolved)
            out.append(resolved)
    return out


def finalize_work(
    spec_or_path: dict[str, Any] | Path | str,
    *,
    root: Path = ROOT,
    dry_run: bool = False,
    skip_page_rest_fix: bool = False,
    skip_assemble: bool = False,
    skip_work_rest_fix: bool = False,
    skip_gate: bool = False,
    skip_manifests: bool = False,
    skip_reports: bool = False,
    skip_site: bool = False,
    render_review: bool = False,
    allow_rest_collisions: bool = False,
    position_decisions: Path | None = None,
    allow_unresolved_position_flags: bool = False,
    skip_position_gate: bool = False,
    ledger_path: Path | None = None,
    expected_ledger_head: str | None = None,
    skip_replay_gate: bool = False,
    require_stage2_receipts: bool = True,
    site_out: Path | None = None,
    gate_json_out: Path | None = None,
    update_review_status: bool | None = None,
    update_provenance: bool | None = None,
    update_docs: bool = False,
    receipt_out: Path | None = None,
    use_site_catalog: bool | None = None,
    _fail_after_step: str | None = None,
) -> dict[str, Any]:
    """Stage, validate, atomically promote, and receipt a finalized work."""
    _ensure_scripts()
    from ai_editorial_loop.locale_guard import ensure_c_locale

    ensure_c_locale()
    root = Path(root).resolve()
    cfg = load_edition_config(root)
    t0 = time.monotonic()

    spec_path = None if isinstance(spec_or_path, dict) else Path(spec_or_path)
    spec = load_work_spec(spec_or_path, root=root)
    spec = validate_work_spec(spec, skip_assemble=skip_assemble, edition_config=cfg)

    work_key = str(spec["work_key"])
    work_id = str(spec["work_id"])
    label = str(spec["label"])
    composer = str(spec.get("composer") or cfg.edition.composer)
    title = str(spec["title"])
    catalogue = str(spec["catalogue"])
    pages = list(spec["pages"])
    printed_from = str(spec["printed_from"])
    printed_to = str(spec["printed_to"])
    page_offset = spec["page_offset"]
    staff_roles = {str(k): str(v) for k, v in spec["staff_roles"].items()}
    staffgrp_symbol = spec.get("staffgrp_symbol")
    consulted_sources = list(spec.get("consulted_sources") or [cfg.edition.base_source_id])
    primary_canvas_prefix = str(spec.get("primary_canvas_prefix") or cfg.source.iiif_canvas_prefix)
    explicit_status = spec.get("editorial_status")
    revision_note = spec.get("revision_note")
    assembly_date = spec.get("assembly_date")
    readme_note = spec.get("readme_note")

    stage3_dir = _resolve_path(spec.get("stage3_dir"), root)
    stage2_dir = _resolve_path(spec.get("stage2_dir"), root)
    if stage2_dir is None and stage3_dir is not None:
        stage2_dir = stage3_dir.parent / "stage2"
    pos_decisions_path = position_decisions
    if pos_decisions_path is None and spec.get("position_decisions"):
        pos_decisions_path = _resolve_path(spec.get("position_decisions"), root)

    out_rel = str(spec.get("file") or cfg.final_mei_rel(work_key))
    out_mei = _lexical(_resolve_path(out_rel, root) or (root / out_rel), root)
    try:
        out_rel_portable = out_mei.relative_to(root).as_posix()
    except ValueError:
        out_rel_portable = out_rel

    input_meis_raw = spec.get("input_meis")
    if input_meis_raw:
        input_meis = [_lexical(_resolve_path(p, root) or Path(p), root) for p in input_meis_raw]
    elif stage3_dir is not None:
        input_meis = [_lexical(stage3_dir / f"{cfg.page_stem(p)}_stage3.mei", root) for p in pages]
    else:
        input_meis = []

    g_out = None
    if gate_json_out is not None and not skip_gate:
        g_out = Path(gate_json_out)
        if not g_out.is_absolute():
            g_out = root / g_out
        g_out = _lexical(g_out, root)
    elif not skip_gate and stage3_dir is not None:
        g_out = _lexical(stage3_dir / f"{work_key}_work_gate.json", root)

    receipt_path = Path(receipt_out) if receipt_out is not None else (
        (stage3_dir / f"{work_key}_finalization_receipt.json") if stage3_dir is not None
        else (out_mei.parent / f"{work_key}_finalization_receipt.json")
    )
    if not receipt_path.is_absolute():
        receipt_path = root / receipt_path
    receipt_path = _lexical(receipt_path, root)

    editorial_manifest = root / cfg.paths.editorial_works
    works_manifest = root / cfg.paths.works_manifest
    site_catalog_path = root / cfg.paths.site_works
    build_site_path = root / "scripts" / "build_site.py"
    review_status_path = root / "validation" / "review_status.json"
    provenance_index = root / "validation" / "provenance" / "index.json"
    provenance_work = root / "validation" / "provenance" / f"{work_key}.json"
    reports_json = root / "validation" / "editorial-reports.json"
    target_site = (Path(site_out) if site_out is not None else (root / "_site"))
    if not target_site.is_absolute():
        target_site = root / target_site
    target_site = _lexical(target_site, root)
    review_dir = None
    if render_review:
        review_dir = _lexical(
            stage3_dir if stage3_dir is not None else (root / "validation" / "runs" / "review_html" / work_key),
            root,
        )

    explicit_ledger = ledger_path is not None or bool(spec.get("ledger_path"))
    resolved_ledger = _resolve_ledger_path(
        ledger_path=ledger_path, spec=spec, root=root, stage3_dir=stage3_dir, input_meis=input_meis,
    )
    replay_ledger = resolved_ledger if (resolved_ledger is not None and (explicit_ledger or resolved_ledger.is_file())) else None

    input_paths: list[tuple[str, Path]] = [("input_mei", path) for path in input_meis]
    if stage3_dir is not None:
        input_paths.append(("stage3_dir", stage3_dir))
    if stage2_dir is not None:
        input_paths.append(("stage2_dir", stage2_dir))
        if stage2_dir.is_dir():
            for child in sorted(stage2_dir.iterdir()):
                if child.is_file() or child.is_symlink():
                    input_paths.append((f"stage2_evidence:{child.name}", _lexical(child, root)))
    for s3_parent in _infer_stage3_dirs(stage3_dir, input_meis):
        if s3_parent.is_dir():
            for name in ("position_holds.json", "position_decisions.json"):
                cand = s3_parent / name
                if cand.is_file() or cand.is_symlink():
                    input_paths.append((f"stage3_evidence:{name}", _lexical(cand, root)))
            for child in sorted(s3_parent.glob("*_stage3_patch_plan.json")):
                input_paths.append((f"stage3_evidence:{child.name}", _lexical(child, root)))
    if spec_path is not None:
        resolved_spec = spec_path if spec_path.is_absolute() else (root / spec_path)
        input_paths.append(("work_spec", _lexical(resolved_spec, root)))
    sources = spec.get("resolved_sources") or {}
    for role in ("cross_page_ties", "work_ops", "work_spec"):
        src = sources.get(role) or {}
        if src.get("path"):
            input_paths.append((role, _lexical(Path(src["path"]), root)))
    if pos_decisions_path is not None:
        input_paths.append(("position_decisions", _lexical(Path(pos_decisions_path), root)))

    ledger_commit_path = resolved_ledger
    if ledger_commit_path is None:
        ledger_commit_path = _lexical((stage3_dir or out_mei.parent) / LEDGER_FILENAME, root)
    else:
        ledger_commit_path = _lexical(ledger_commit_path, root)

    dest_roles: list[tuple[str, Path]] = [
        ("out_mei", out_mei),
        ("receipt", receipt_path),
        ("editorial_works", editorial_manifest),
        ("works", works_manifest),
        ("site_catalog", site_catalog_path),
        ("ledger", ledger_commit_path),
    ]
    if g_out is not None:
        dest_roles.append(("gate_json", g_out))
    use_json_catalog_preflight = (
        True if use_site_catalog is True
        else False if use_site_catalog is False
        else (site_catalog_path.is_file() or not _legacy_py_works(build_site_path))
    )
    if not skip_manifests and not use_json_catalog_preflight:
        dest_roles.append(("build_site", build_site_path))
    if update_review_status is not False:
        dest_roles.append(("review_status", review_status_path))
    if update_provenance is not False:
        dest_roles.extend([("provenance_index", provenance_index), ("provenance_work", provenance_work)])
    manifest_bytes = editorial_manifest.read_bytes() if editorial_manifest.is_file() else None
    csv_paths = _csv_paths_from_manifest(manifest_bytes, root, out_mei)
    if not skip_reports:
        dest_roles.append(("editorial_reports", reports_json))
    for csv_path in csv_paths:
        dest_roles.append((f"report_csv:{csv_path.name}", csv_path))
    if update_docs:
        for name in ("README.md", "CHANGELOG.md", "HANDOFF.md"):
            dest_roles.append((name, root / name))
    review_files: list[tuple[str, Path]] = []
    review_dirs: list[tuple[str, Path]] = []
    planned_review_outputs: list[dict[str, Any]] = []
    if render_review and review_dir is not None:
        planned_review_outputs = _plan_finalize_review_outputs(
            out_mei if out_mei.is_file() else None,
            work_key=work_key,
            review_dir=review_dir,
            spec_pages=pages,
            edition_config=cfg,
        )
        for item in planned_review_outputs:
            html = item["html"]
            review_files.append((f"review_html:{html.name}", html))
            review_files.append((f"review_meta:{item['sidecar'].name}", item["sidecar"]))
        review_dirs.append((f"review_renders:{work_key}_work_edited_renders", review_dir / f"{work_key}_work_edited_renders"))
        dest_roles.extend(review_files)

    file_dests = [(role, path) for role, path in dest_roles]
    for role, path in file_dests:
        if role in {"README.md", "CHANGELOG.md", "HANDOFF.md"} and not path.exists() and not path.is_symlink():
            continue
        _require_regular_or_absent(path, role)
    dir_dests: list[tuple[str, Path]] = []
    if not skip_site:
        dir_dests.append(("target_site", target_site))
        _guard_protected_site(root, target_site, "site_out")
    if review_dir is not None:
        # Only register individual *_edited_renders subdirs as swapped directory targets;
        # review_dir itself (commonly stage3_dir) is never swapped or deleted.
        if review_dir.exists() or review_dir.is_symlink():
            if review_dir.is_symlink() or not review_dir.is_dir():
                raise ValueError(f"review_dir destination {review_dir} must be absent or a directory")
        dir_dests.extend(review_dirs)
    for role, path in dir_dests:
        if path.exists() or path.is_symlink():
            if path.is_symlink() or not path.is_dir():
                raise ValueError(f"{role} destination {path} must be absent or a directory")

    for dest_role, dest in file_dests:
        for in_role, src in input_paths:
            if _paths_alias(dest, src):
                raise ValueError(f"Destination {dest_role} aliases input {in_role}: {dest}")
    for i, (role_a, path_a) in enumerate(file_dests):
        for role_b, path_b in file_dests[i + 1:]:
            if role_a == role_b:
                continue
            if _paths_alias(path_a, path_b):
                raise ValueError(f"Destination roles {role_a} and {role_b} collide at {path_a}")
    for dir_role, directory in dir_dests:
        for in_role, src in input_paths:
            if dir_role.startswith("review_renders:") and in_role == "stage3_dir" and review_dir is not None and _paths_alias(review_dir, src):
                continue
            if _dir_conflicts(directory, src):
                raise ValueError(f"{dir_role} {directory} contains or is contained by input {in_role}: {src}")
        for dest_role, dest in file_dests:
            if _dir_conflicts(directory, dest):
                raise ValueError(f"{dir_role} {directory} contains or is contained by destination {dest_role}: {dest}")
        for other_role, other in dir_dests:
            if other_role == dir_role:
                continue
            if _dir_conflicts(directory, other):
                raise ValueError(f"Directory destinations {dir_role} and {other_role} collide at {directory}")

    if not skip_assemble:
        if len(input_meis) != len(pages):
            raise ValueError(f"input_meis count ({len(input_meis)}) must match pages count ({len(pages)})")
        missing = [str(p) for p in input_meis if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"Missing Stage 3 page MEI(s): {', '.join(missing)}")
    elif not out_mei.is_file():
        raise FileNotFoundError(f"--skip-assemble requested, but assembled MEI does not exist: {out_mei}")

    if update_review_status is None:
        update_review_status = review_status_path.is_file()
    if update_provenance is None:
        update_provenance = provenance_index.is_file()

    source_digests = spec.get("resolved_sources") or {}
    work_spec_file_sha256 = (source_digests.get("work_spec") or {}).get("sha256")
    cross_page_ties_sha256 = (source_digests.get("cross_page_ties") or {}).get("sha256")
    work_ops_sha256 = (source_digests.get("work_ops") or {}).get("sha256")
    effective_spec_sha256 = sha256_json(_canon_value({k: v for k, v in spec.items() if k != "resolved_sources"}))
    spec_sha = effective_spec_sha256

    result: dict[str, Any] = {
        "dry_run": dry_run,
        "work_key": work_key,
        "work_id": work_id,
        "catalogue": catalogue,
        "pages": pages,
        "printed_pages": f"{printed_from}-{printed_to}",
        "output_mei": str(out_mei),
        "steps": {},
    }

    from ai_editorial_loop.notehead_geometry import check_unresolved_position_flags

    unit_stems = {p.name.removesuffix("_stage3.mei") for p in input_meis} if input_meis else {
        cfg.page_stem(p) for p in pages
    }
    gate_stage3_dirs = _infer_stage3_dirs(stage3_dir, input_meis)
    if skip_position_gate:
        position_gate_report = {"skipped": True, "passed": True, "unresolved_flag_count": 0, "unresolved_hold_count": 0}
    else:
        reports = [
            check_unresolved_position_flags(
                stage2_dir=stage2_dir,
                stage3_dir=inferred,
                decisions_path=pos_decisions_path,
                unit_stems=unit_stems or None,
            )
            for inferred in (gate_stage3_dirs or [None])
        ]
        position_gate_report = _merge_position_reports(reports)
    result["steps"]["position_gate"] = position_gate_report
    if not dry_run and not position_gate_report.get("passed", True) and not allow_unresolved_position_flags:
        flag_n = position_gate_report.get("unresolved_flag_count", 0)
        hold_n = position_gate_report.get("unresolved_hold_count", 0)
        sample_ids = [
            f"{r.get('unit_id')}:{r.get('measure_id')}(m.{r.get('measure_n')})"
            for r in (position_gate_report.get("unresolved_flags", []) + position_gate_report.get("unresolved_holds", []))[:5]
        ]
        raise RuntimeError(
            f"Position gate FAILED for {work_key}: {flag_n} unresolved Stage-2 flag(s) and "
            f"{hold_n} unresolved pitch-edit hold(s) lack recorded decisions in position_decisions.json "
            f"(examples: {', '.join(sample_ids)}). Record decisions or pass --allow-unresolved-position-flags."
        )

    replay_gate = {
        "passed": True,
        "skipped": True,
        "reason": "skip_assemble" if skip_assemble else "skip_replay_gate",
    }
    replayed_ledger_head = None
    if not skip_replay_gate and not skip_assemble:
        from edition_pipeline.replay import verify_work_stage3_replay

        try:
            replay_gate = verify_work_stage3_replay(
                input_meis, work_key=work_key, stage2_dir=stage2_dir,
                ledger_path=replay_ledger,
                expected_ledger_head=(expected_ledger_head if expected_ledger_head is not None
                                      else spec.get("expected_ledger_head")),
                require_stage2_receipts=require_stage2_receipts, root=root,
            )
            replayed_ledger_head = replay_gate.get("ledger_head_sha256")
        except (ReplayMismatchError, LedgerError) as exc:
            if not dry_run:
                raise
            replay_gate = {"passed": False, "error": str(exc), **getattr(exc, "report", {})}
            if isinstance(exc, ReplayMismatchError) and exc.diffs:
                replay_gate["diffs"] = exc.diffs
    elif replay_ledger is not None and replay_ledger.is_file():
        replayed_ledger_head = ledger_head_sha256(replay_ledger)
    result["steps"]["replay_gate"] = replay_gate

    manifest_kwargs = dict(
        work_key=work_key,
        rel_file=out_rel_portable,
        catalogue=catalogue,
        printed_from=printed_from,
        printed_to=printed_to,
        staff_roles=staff_roles,
        consulted_sources=consulted_sources,
        primary_canvas_prefix=primary_canvas_prefix,
        explicit_status=explicit_status,
    )
    site_kwargs = dict(
        work_key=work_key,
        work_id=work_id,
        label=label,
        composer=composer,
        title=title,
        catalogue=catalogue,
        printed_from=printed_from,
        printed_to=printed_to,
        staff_roles=staff_roles,
        readme_note=readme_note,
    )

    if dry_run:
        manifest_plan = {}
        if not skip_manifests:
            if editorial_manifest.is_file():
                manifest_plan["editorial_works"] = upsert_work_manifest(editorial_manifest, dry_run=True, **manifest_kwargs)
            if works_manifest.is_file():
                manifest_plan["works"] = upsert_work_manifest(works_manifest, dry_run=True, **manifest_kwargs)
            if use_site_catalog is True or (
                use_site_catalog is not False and (site_catalog_path.is_file() or not _legacy_py_works(build_site_path))
            ):
                manifest_plan["build_site"] = _site_catalog_action(site_catalog_path, dry_run=True, **site_kwargs)
            elif build_site_path.is_file():
                from publish_work import upsert_build_site_works
                manifest_plan["build_site"] = upsert_build_site_works(build_site_path, dry_run=True, **{
                    k: site_kwargs[k] for k in site_kwargs if k != "readme_note"
                })
        result["steps"] = {
            "position_gate": position_gate_report,
            "replay_gate": replay_gate,
            "page_rest_fix": "skip" if (skip_page_rest_fix or skip_assemble) else f"would polish {len(input_meis)} page MEI(s)",
            "assemble": "skip" if skip_assemble else f"would assemble {len(input_meis)} page(s) -> {out_rel_portable}",
            "work_rest_fix": "skip" if skip_work_rest_fix else f"would polish {out_rel_portable} and verify 0 SVG collisions",
            "work_gate": "skip" if skip_gate else "would run full work-mode deterministic gate",
            "manifests": "skip" if skip_manifests else manifest_plan,
            "refresh_reports": "skip" if skip_reports else "would run refresh_editorial_reports.py",
            "build_site": "skip" if skip_site else f"would rebuild {target_site}",
            "render_review": "would render Review Workbench v3 HTMLs" if render_review else "skip",
        }
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        return result

    import assemble_work_mei
    import fix_rest_placements
    from ai_editorial_loop.gate import run_deterministic_gate

    staging_root = Path(tempfile.mkdtemp(prefix="finalize-stage-"))
    own_temp_dirs: list[Path] = [staging_root]
    tx = _Transaction()
    promoted: list[str] = []
    staged_ledger_entry: dict[str, Any] | None = None
    staged_rest_entry: dict[str, Any] | None = None
    input_stage3_hashes: dict[str, str] = {}
    rest_summary: dict[str, Any] = {}
    gate_summary: dict[str, Any] | None = None
    created_dirs: list[Path] = []
    refresh_invoked = False
    report_backups_existed = False
    report_backup_names: set[str] = set()
    committed = False
    repo_lock = _lock_repo_publication(root)
    ledger_lock = _lock_ledger_directory(ledger_commit_path)
    repo_lock.__enter__()
    ledger_lock.__enter__()
    try:
        if True:
            assembly_inputs = input_meis
            staged_pages_dir = staging_root / "pages"
            staged_pages_dir.mkdir(parents=True, exist_ok=True)
            if not skip_assemble:
                assembly_inputs = []
                verified_hashes = {
                    unit["unit_id"]: unit["stage3_sha256"] for unit in replay_gate.get("units", [])
                }
                for page_mei in input_meis:
                    data = page_mei.read_bytes()
                    digest = sha256_bytes(data)
                    unit_id = page_mei.stem.removesuffix("_stage3")
                    input_stage3_hashes[unit_id] = digest
                    if not skip_replay_gate and verified_hashes and digest != verified_hashes.get(unit_id, digest):
                        raise ReplayMismatchError(f"Stage 3 input changed after the replay gate: {page_mei.name}")
                    staged_mei = staged_pages_dir / page_mei.name
                    staged_mei.write_bytes(data)
                    assembly_inputs.append(staged_mei)

            if not skip_page_rest_fix and not skip_assemble:
                page_reports = []
                all_page_collisions: list[dict[str, Any]] = []
                for staged_mei in assembly_inputs:
                    out_bytes, rep = fix_rest_placements.optimize_rest_placements(staged_mei)
                    staged_mei.write_bytes(out_bytes)
                    colls = count_exact_svg_rest_collisions(staged_mei)
                    page_reports.append({
                        "file": staged_mei.name,
                        "rests": rep["total_rendered_rests"],
                        "ho_edits": rep["ho_edits"],
                        "loc_edits": rep["loc_edits"],
                        "exact_svg_collisions": len(colls),
                        "collisions": colls,
                    })
                    for coll in colls:
                        all_page_collisions.append({"file": staged_mei.name, **coll})
                result["steps"]["page_rest_fix"] = page_reports
                rest_summary["pages"] = page_reports
                if all_page_collisions and not allow_rest_collisions:
                    raise _collision_error("Page MEI rest polish", all_page_collisions)

            staged_work = staging_root / out_mei.name
            if not skip_assemble:
                asm = assemble_work_mei.assemble_work(
                    work_key=work_key,
                    title=title,
                    catalogue=catalogue,
                    pages=pages,
                    stage3_dir=staged_pages_dir,
                    out_path=staged_work,
                    input_meis=assembly_inputs,
                    staffgrp_symbol=staffgrp_symbol,
                    versus_headings=_parse_versus_headings(spec.get("versus_headings")),
                    versus_meter_breaks=_parse_versus_meters(spec.get("versus_meter_breaks")),
                    revision_note=revision_note,
                    cross_page_ties=spec.get("cross_page_ties"),
                    assembly_date=assembly_date,
                    printed_from=printed_from,
                    printed_to=printed_to,
                    page_offset=page_offset,
                    root=root,
                    edition_config=cfg,
                )
                result["steps"]["assemble"] = {
                    "total_measures": asm["total_measures"],
                    "editorial_annots": asm["editorial_annots"],
                    "accid_ges": asm["accid_ges"],
                    "cross_page_ties": asm.get("cross_page_ties", 0),
                    "cross_page_tie_ids": asm.get("cross_page_tie_ids", []),
                }
            else:
                staged_work.write_bytes(out_mei.read_bytes())

            work_ops = spec.get("work_level_ops") or []
            assembled_sha = sha256_file(staged_work)
            if work_ops:
                from ai_editorial_loop import patch_ops
                import xml.etree.ElementTree as ET

                pre_root = ET.parse(staged_work).getroot()
                by_id, parents, _used = patch_ops._build_indexes(pre_root)
                measure_ids: set[str] = set()
                for op in work_ops:
                    measure_ids.update(patch_ops._op_target_measure_ids(op, by_id, parents))
                patch_result = patch_ops.apply_patch_file(
                    staged_work, work_ops, mei_out=staged_work, regen_accid_ges=True,
                )
                position = patch_result.get("position_gate") or {}
                if position.get("held_measure_ids") or position.get("decision") in {"hold", "partial_hold"}:
                    raise RuntimeError(f"Work-level ops were held: {position}")
                for entry in patch_result.get("log") or []:
                    if isinstance(entry, dict) and entry.get("measure_id"):
                        measure_ids.add(str(entry["measure_id"]))
                staged_ledger_entry = {
                    "work_key": work_key,
                    "unit_id": work_key,
                    "target_scope": "work",
                    "stage": str(spec.get("work_ops_stage") or "finalize"),
                    "classification": str(spec.get("work_ops_classification") or "work_level_ops"),
                    "author": str(spec.get("work_ops_author") or "finalize_work"),
                    "expected_input_sha256": assembled_sha,
                    "output_sha256": sha256_file(staged_work),
                    "ops": work_ops,
                    "measure_ids": sorted(measure_ids),
                    "evidence": {"ops_applied": patch_result.get("ops_applied")},
                    "validation_result": {"ok": True},
                }
                result["steps"]["work_level_ops"] = {
                    "ops_applied": patch_result.get("ops_applied"),
                    "output_sha256": staged_ledger_entry["output_sha256"],
                }

            post_ops_sha = sha256_file(staged_work)
            if not skip_work_rest_fix:
                w_bytes, w_rep = fix_rest_placements.optimize_rest_placements(staged_work)
                staged_work.write_bytes(w_bytes)
                w_colls = count_exact_svg_rest_collisions(w_bytes)
                result["steps"]["work_rest_fix"] = {
                    "rests": w_rep["total_rendered_rests"],
                    "ho_edits": w_rep["ho_edits"],
                    "loc_edits": w_rep["loc_edits"],
                    "outside_staff_after": w_rep["outside_staff_after"],
                    "exact_svg_collisions": len(w_colls),
                    "collisions": w_colls,
                }
                rest_summary["work"] = result["steps"]["work_rest_fix"]
                if w_colls and not allow_rest_collisions:
                    raise _collision_error(f"Assembled work MEI {out_mei.name}", w_colls)
                final_after_rest = sha256_file(staged_work)
                if staged_ledger_entry is not None and final_after_rest != post_ops_sha:
                    staged_rest_entry = {
                        "work_key": work_key,
                        "unit_id": work_key,
                        "target_scope": "work",
                        "stage": "finalize",
                        "classification": "work_rest_fix",
                        "author": "finalize_work",
                        "expected_input_sha256": post_ops_sha,
                        "output_sha256": final_after_rest,
                        "ops": [],
                        "measure_ids": [],
                        "evidence": {
                            "ho_edits": w_rep["ho_edits"],
                            "loc_edits": w_rep["loc_edits"],
                        },
                        "validation_result": {"kind": "deterministic_rest_placement"},
                    }

            staged_gate_json = staging_root / f"{work_key}_work_gate.json"
            if not skip_gate:
                gate_rep = run_deterministic_gate(
                    staged_work,
                    staff_roles=staff_roles,
                    schematron_cache_dir=None,
                    page_mode=False,
                    fix_accid_ges=False,
                )
                atomic_write_json(staged_gate_json, gate_rep)
                gate_summary = {
                    "passed": gate_rep["passed"],
                    "blocking_error_count": gate_rep["blocking_error_count"],
                    "warning_count": gate_rep["warning_count"],
                    "gate_json": str(g_out) if g_out is not None else None,
                }
                result["steps"]["work_gate"] = gate_summary
                if not gate_rep["passed"]:
                    raise RuntimeError(
                        f"Work-mode deterministic gate FAILED for {out_mei.name} "
                        f"({gate_rep['blocking_error_count']} blocking error(s)): {gate_rep['blocking_errors'][:3]}"
                    )

            staged_mei_sha = sha256_file(staged_work)
            manifest_kwargs["current_mei_sha256"] = staged_mei_sha

            staged_manifests: dict[str, bytes] = {}
            manifest_actions: dict[str, str] = {}
            use_json_catalog = True
            if not skip_manifests:
                if editorial_manifest.is_file():
                    action, payload = _upsert_manifest_bytes(editorial_manifest, **manifest_kwargs)
                    staged_manifests[str(editorial_manifest)] = payload
                    manifest_actions["editorial_works"] = action
                if works_manifest.is_file():
                    action, payload = _upsert_manifest_bytes(works_manifest, **manifest_kwargs)
                    staged_manifests[str(works_manifest)] = payload
                    manifest_actions["works"] = action
                use_json_catalog = True if use_site_catalog is True else False if use_site_catalog is False else (
                    site_catalog_path.is_file() or not _legacy_py_works(build_site_path)
                )
                if use_json_catalog:
                    with tempfile.TemporaryDirectory(prefix="site-catalog-") as tmp:
                        tmp_catalog = Path(tmp) / "site-works.json"
                        if site_catalog_path.is_file():
                            tmp_catalog.write_bytes(site_catalog_path.read_bytes())
                        action = _site_catalog_action(tmp_catalog, dry_run=False, **site_kwargs)
                        staged_manifests[str(site_catalog_path)] = tmp_catalog.read_bytes()
                        manifest_actions["build_site"] = action
                elif build_site_path.is_file():
                    from publish_work import upsert_build_site_works
                    manifest_actions["build_site"] = upsert_build_site_works(
                        build_site_path, dry_run=True, **{k: site_kwargs[k] for k in site_kwargs if k != "readme_note"}
                    )

            staged_review_dir = staging_root / "review_html"
            staged_review_bundles: list[tuple[Path, Path, Path, Path]] = []
            env = dict(os.environ)
            env["LC_NUMERIC"] = "C"
            env.setdefault("MPLCONFIGDIR", str(root / ".venv" / ".mplconfig"))

            targets = [out_mei, receipt_path]
            if g_out is not None:
                targets.append(g_out)
            targets.extend(Path(p) for p in staged_manifests)
            if not use_json_catalog and not skip_manifests:
                targets.append(build_site_path)
            if update_review_status:
                targets.append(review_status_path)
            if update_provenance:
                targets.extend([provenance_index, provenance_work])
            manifest_bytes = staged_manifests.get(str(editorial_manifest))
            if manifest_bytes is None and editorial_manifest.is_file():
                manifest_bytes = editorial_manifest.read_bytes()
            if not skip_reports:
                targets.append(reports_json)
            targets.extend(_csv_paths_from_manifest(manifest_bytes, root, out_mei))
            if ledger_commit_path is not None:
                targets.append(ledger_commit_path)
            if update_docs:
                for name in ("README.md", "CHANGELOG.md", "HANDOFF.md"):
                    path = root / name
                    if path.is_file():
                        targets.append(path)
            if render_review and review_dir is not None:
                planned_review_outputs = _plan_finalize_review_outputs(
                    staged_work if staged_work.is_file() else None,
                    work_key=work_key,
                    review_dir=review_dir,
                    spec_pages=pages,
                    edition_config=cfg,
                )
                for item in planned_review_outputs:
                    targets.append(item["html"])
                    targets.append(item["sidecar"])
            for path in targets:
                if path.exists() or path.is_symlink():
                    _require_regular_or_absent(path, "promotion")
                tx.snapshot(path)

            if resolved_ledger is not None and replayed_ledger_head is not None:
                live_head = ledger_head_sha256(resolved_ledger) if resolved_ledger.is_file() else None
                if live_head != replayed_ledger_head:
                    raise LedgerError("Live ledger head changed after the replay gate")

            _ensure_dir_tracked(out_mei.parent, created_dirs, root)
            atomic_write_bytes(out_mei, staged_work.read_bytes())
            promoted.append(normalize_repo_path(out_mei, root))
            if not skip_gate and g_out is not None and staged_gate_json.is_file():
                _ensure_dir_tracked(Path(g_out).parent, created_dirs, root)
                atomic_write_bytes(Path(g_out), staged_gate_json.read_bytes())
                promoted.append(normalize_repo_path(g_out, root))
            _maybe_fail("promote_mei", _fail_after_step)

            if not skip_manifests:
                for path_str, payload in staged_manifests.items():
                    _ensure_dir_tracked(Path(path_str).parent, created_dirs, root)
                    atomic_write_bytes(Path(path_str), payload)
                    promoted.append(normalize_repo_path(path_str, root))
                if not use_json_catalog and build_site_path.is_file() and _legacy_py_works(build_site_path):
                    from publish_work import upsert_build_site_works
                    upsert_build_site_works(
                        build_site_path, dry_run=False, **{k: site_kwargs[k] for k in site_kwargs if k != "readme_note"}
                    )
                    promoted.append(normalize_repo_path(build_site_path, root))
                result["steps"]["manifests"] = manifest_actions
            _maybe_fail("promote_manifests", _fail_after_step)

            if not skip_reports:
                t_rep = time.monotonic()
                report_backups = root / "validation" / "report-backups"
                report_backups_existed = report_backups.is_dir()
                report_backup_names = {child.name for child in report_backups.iterdir()} if report_backups_existed else set()
                reports_out = staging_root / "editorial_reports_run"
                reports_out.mkdir(parents=True, exist_ok=True)
                cmd = [
                    sys.executable,
                    str(root / "scripts" / "refresh_editorial_reports.py"),
                    "--output-dir", str(reports_out),
                ]
                refresh_invoked = True
                proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
                result["steps"]["refresh_reports"] = {
                    "returncode": proc.returncode,
                    "elapsed_s": round(time.monotonic() - t_rep, 2),
                    "tail": proc.stdout.strip().splitlines()[-3:] if proc.stdout.strip() else [],
                }
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"refresh_editorial_reports.py failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
                    )
            _maybe_fail("refresh_reports", _fail_after_step)

            if not skip_site:
                _ensure_dir_tracked(target_site.parent, created_dirs, root)
                with _isolated_sys_modules(root):
                    build_site_mod = _load_build_site_module(build_site_path)
                    staged_site = target_site.parent / f".{target_site.name}.stage-{uuid.uuid4().hex}"
                    staged_site.mkdir(parents=True, exist_ok=True)
                    own_temp_dirs.append(staged_site)
                    try:
                        build_params = inspect.signature(build_site_mod.build).parameters
                        with contextlib.redirect_stdout(sys.stderr):
                            if "root" in build_params:
                                build_site_mod.build(staged_site, root=root)
                            else:
                                build_site_mod.build(staged_site)
                    except SystemExit as exc:
                        if exc.code not in (0, None):
                            raise RuntimeError(f"build_site.build exited with code {exc.code}") from exc
                _swap_directory(tx, staged_site, target_site)
                works_json = json.loads((target_site / "works.json").read_text(encoding="utf-8"))
                result["steps"]["build_site"] = {
                    "site_out": str(target_site),
                    "works_total": len(works_json.get("works", [])),
                    "works_with_mei": sum(1 for w in works_json.get("works", []) if "mei" in w),
                }
            _maybe_fail("build_site", _fail_after_step)

            if render_review and review_dir is not None:
                _ensure_dir_tracked(review_dir, created_dirs, root)
                rendered_htmls = []
                dest_renders = review_dir / f"{work_key}_work_edited_renders"
                _prepare_dir_backup(tx, dest_renders)
                planned_review_outputs = _plan_finalize_review_outputs(
                    out_mei,
                    work_key=work_key,
                    review_dir=review_dir,
                    spec_pages=pages,
                    edition_config=cfg,
                )
                cmd = [
                    sys.executable,
                    str(root / "scripts" / "render_3pane_review.py"),
                    "--work-mei", str(out_mei),
                    "--all-pages",
                    "--work-key", work_key,
                    "--out-dir", str(review_dir),
                    "--render-dir", str(dest_renders),
                    "--staff-roles", json.dumps(staff_roles, sort_keys=True),
                ]
                if not skip_gate:
                    cmd.append("--require-pass")
                proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True, env=env)
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"render_3pane_review.py failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
                    )
                missing = [
                    str(path)
                    for item in planned_review_outputs
                    for path in (item["html"], item["sidecar"])
                    if not path.is_file()
                ]
                if missing:
                    raise RuntimeError(
                        "render_3pane_review.py did not write planned review artifacts: "
                        + ", ".join(missing)
                    )
                for item in planned_review_outputs:
                    dest_html = item["html"]
                    dest_sidecar = item["sidecar"]
                    promoted.append(normalize_repo_path(dest_html, root))
                    promoted.append(normalize_repo_path(dest_sidecar, root))
                    staged_review_bundles.append((dest_html, dest_html, dest_renders, dest_renders))
                    rendered_htmls.append(str(dest_html))
                result["steps"]["render_review"] = rendered_htmls

            if update_review_status and editorial_manifest.is_file():
                from .review_status import build_corpus_review_status
                status_payload = build_corpus_review_status(root)
                atomic_write_json(review_status_path, status_payload)
                promoted.append(normalize_repo_path(review_status_path, root))

            if staged_ledger_entry is not None and ledger_commit_path is not None:
                entries = verify_ledger_chain(ledger_commit_path) if ledger_commit_path.is_file() else []
                work_entries = [
                    entry for entry in entries
                    if (entry.get("work_key"), entry.get("unit_id"), entry.get("target_scope")) == (
                        work_key, work_key, "work"
                    )
                ]
                expected_tail = [staged_ledger_entry]
                if staged_rest_entry is not None:
                    expected_tail.append(staged_rest_entry)
                identical = len(work_entries) >= len(expected_tail) and all(
                    work_entries[-len(expected_tail) + offset].get("expected_input_sha256") == item["expected_input_sha256"]
                    and work_entries[-len(expected_tail) + offset].get("ops") == item["ops"]
                    and work_entries[-len(expected_tail) + offset].get("output_sha256") == item["output_sha256"]
                    and work_entries[-len(expected_tail) + offset].get("classification") == item["classification"]
                    for offset, item in enumerate(expected_tail)
                )
                if not identical:
                    previous = work_entries[-1] if work_entries else None
                    fields = dict(staged_ledger_entry)
                    if previous is not None:
                        fields["supersedes"] = [previous["entry_id"]]
                    _append_locked(ledger_commit_path, fields)
                    if staged_rest_entry is not None:
                        rest_fields = dict(staged_rest_entry)
                        chain = verify_ledger_chain(ledger_commit_path)
                        rest_fields["supersedes"] = [chain[-1]["entry_id"]]
                        _append_locked(ledger_commit_path, rest_fields)
                    result["steps"]["ledger"] = "append" if previous is None else "supersede"
                else:
                    result["steps"]["ledger"] = "idempotent"
            _maybe_fail("ledger_commit", _fail_after_step)

            if update_provenance and provenance_index.is_file():
                from .audit_trail import (
                    A2_PATH,
                    _counts,
                    _index_row,
                    _optional_json,
                    _record_file,
                    _reference,
                    _verify_refs,
                    export_work_provenance,
                    verify_tracked_provenance_offline,
                )
                from .replay import inspect_legacy_stage3_unit, verify_work_stage3_replay
                runs_dir = root / "validation" / "runs"
                if runs_dir.is_dir():
                    work_record = next(
                        (w for w in json.loads(editorial_manifest.read_text(encoding="utf-8")).get("works", [])
                         if w.get("key") == work_key),
                        None,
                    )
                    if work_record is None:
                        raise RuntimeError(f"Cannot update provenance: work {work_key} is missing from editorial-works.json")
                    a2 = {
                        work["work_key"]: work
                        for work in _optional_json(root / A2_PATH, {"works": []}).get("works", [])
                    }
                    record = export_work_provenance(
                        work_record,
                        root=root,
                        band1_a2=a2.get(work_key),
                        inspect_stage3=inspect_legacy_stage3_unit,
                        verify_replay=verify_work_stage3_replay,
                    )
                    active_ledger = (
                        ledger_commit_path
                        if (ledger_commit_path is not None and ledger_commit_path.is_file())
                        else (resolved_ledger if (resolved_ledger is not None and resolved_ledger.is_file()) else None)
                    )
                    if active_ledger is not None and record.get("ledger_head_sha256") is None:
                        l_entries = verify_ledger_chain(active_ledger)
                        l_head = l_entries[-1]["entry_sha256"] if l_entries else None
                        if l_head is not None:
                            record["ledger_head_sha256"] = l_head
                            unit_ids = {u.get("unit_id") for u in record.get("units") or []}
                            record["ledger_entries"] = [
                                {
                                    key: entry[key]
                                    for key in ("seq", "entry_id", "unit_id", "target_scope", "stage", "classification",
                                                "author", "model_revision", "ops", "measure_ids", "supersedes", "recorded_utc")
                                }
                                for entry in l_entries
                                if entry.get("work_key") == work_key
                                and (entry.get("target_scope") == "work" or entry.get("unit_id") in unit_ids)
                            ]
                            record["legacy_gaps"] = [
                                g for g in (record.get("legacy_gaps") or [])
                                if g.get("kind") != "missing_editorial_ledger"
                            ]
                            try:
                                active_ledger.resolve().relative_to(root.resolve())
                                record.setdefault("artifacts", {})["editorial_ledger"] = _reference(active_ledger, root)
                            except ValueError:
                                pass
                    _verify_refs(record, root)
                    atomic_write_json(provenance_work, record)
                    index = json.loads(provenance_index.read_text(encoding="utf-8"))
                    rows = [row for row in index.get("works") or [] if row.get("work_key") != work_key]
                    rows.append(_index_row(record, provenance_work))
                    rows.sort(key=lambda row: row["work_key"])
                    index["works"] = rows
                    records = [
                        json.loads((provenance_index.parent / row["file"]).read_text(encoding="utf-8"))
                        for row in rows
                    ]
                    index.update(_counts(records))
                    artifacts = dict(index.get("artifacts") or {})
                    artifacts["works_manifest"] = _reference(works_manifest, root)
                    _record_file(artifacts, "band1_a2", root / A2_PATH, root)
                    index["artifacts"] = artifacts
                    atomic_write_json(provenance_index, index)
                    result["steps"]["provenance"] = {"work_key": work_key, "updated": True}
                    verify = verify_tracked_provenance_offline(root=root)
                    result["steps"]["provenance_verify"] = verify
                    if verify.get("passed") is False:
                        raise RuntimeError(f"Tracked provenance verification failed: {verify}")
                else:
                    verify = verify_tracked_provenance_offline(root=root)
                    result["steps"]["provenance_verify"] = verify
                    if verify.get("passed") is False:
                        raise RuntimeError(
                            "Tracked provenance drifted after finalization and validation/runs is absent"
                        )

            if update_docs:
                from .documentation import (
                    CHANGELOG_STUBS_BLOCK,
                    HANDOFF_STATUS_BLOCK,
                    README_SUMMARY_BLOCK,
                    README_TABLES_BLOCK,
                    render_changelog_stub,
                    render_handoff_status,
                    render_readme_summary,
                    render_readme_tables,
                    replace_marked_block,
                    upsert_changelog_stub,
                )
                buffers: dict[Path, str] = {}
                for filename, block, renderer in (
                    ("README.md", README_SUMMARY_BLOCK, lambda: render_readme_summary(root)),
                    ("README.md", README_TABLES_BLOCK, lambda: render_readme_tables(root)),
                    ("HANDOFF.md", HANDOFF_STATUS_BLOCK, lambda: render_handoff_status(root)),
                ):
                    path = root / filename
                    if not path.is_file():
                        continue
                    from .documentation import _read_text_preserve
                    text = buffers.get(path, _read_text_preserve(path))
                    new_text, changed = replace_marked_block(text, block, renderer())
                    if changed:
                        buffers[path] = new_text
                changelog = root / "CHANGELOG.md"
                if changelog.is_file():
                    from .documentation import _read_text_preserve
                    text = buffers.get(changelog, _read_text_preserve(changelog))
                    stub = render_changelog_stub(work_key, root=root)
                    new_text = upsert_changelog_stub(text, work_key, stub, block_name=CHANGELOG_STUBS_BLOCK)
                    if new_text != text:
                        buffers[changelog] = new_text
                for path, text in buffers.items():
                    atomic_write_bytes(path, text.encode("utf-8"))
                    promoted.append(normalize_repo_path(path, root))

            skipped_steps = []
            overrides = []
            if skip_gate:
                skipped_steps.append("gate")
            if skip_replay_gate:
                skipped_steps.append("replay_gate")
            if skip_assemble:
                skipped_steps.append("assemble")
            if skip_position_gate:
                skipped_steps.append("position_gate")
            if skip_page_rest_fix:
                skipped_steps.append("page_rest_fix")
            if skip_work_rest_fix:
                skipped_steps.append("work_rest_fix")
            if not require_stage2_receipts:
                skipped_steps.append("require_stage2_receipts")
            if allow_rest_collisions:
                overrides.append("allow_rest_collisions")
            if allow_unresolved_position_flags:
                overrides.append("allow_unresolved_position_flags")
            collision_count = 0
            for page in rest_summary.get("pages") or []:
                collision_count += int(page.get("exact_svg_collisions") or 0)
            if rest_summary.get("work"):
                collision_count += int(rest_summary["work"].get("exact_svg_collisions") or 0)
            status = "verified" if not skipped_steps and not overrides and collision_count == 0 else "completed_with_review"

            ties_sha = cross_page_ties_sha256
            artifacts = {"mei": out_mei}
            if g_out is not None and Path(g_out).is_file():
                artifacts["gate_json"] = Path(g_out)
            if editorial_manifest.is_file():
                artifacts["editorial_works"] = editorial_manifest
            if works_manifest.is_file():
                artifacts["works"] = works_manifest
            if site_catalog_path.is_file():
                artifacts["site_works"] = site_catalog_path
            elif not use_json_catalog and not skip_manifests and build_site_path.is_file():
                artifacts["build_site"] = build_site_path
            if review_status_path.is_file() and update_review_status:
                artifacts["review_status"] = review_status_path
            if reports_json.is_file() and not skip_reports:
                artifacts["editorial_reports"] = reports_json
            report_csv = out_mei.with_name(out_mei.stem + "_consistency_report.csv")
            if report_csv.is_file() and not skip_reports:
                artifacts["report_csv"] = report_csv
            if not skip_reports:
                for csv_path in _csv_paths_from_manifest(
                    editorial_manifest.read_bytes() if editorial_manifest.is_file() else None, root, out_mei
                ):
                    if csv_path.is_file():
                        artifacts[f"report_csv:{csv_path.name}"] = csv_path
            if provenance_work.is_file() and update_provenance:
                artifacts["provenance_work"] = provenance_work
            if provenance_index.is_file() and update_provenance:
                artifacts["provenance_index"] = provenance_index
            if update_docs:
                for name in ("README.md", "CHANGELOG.md", "HANDOFF.md"):
                    path = root / name
                    if path.is_file():
                        artifacts[name] = path
            directory_artifacts = {}
            if not skip_site and target_site.is_dir():
                from .receipts import _directory_inventory
                directory_artifacts["site"] = {
                    "path": normalize_repo_path(target_site, root),
                    "files": _directory_inventory(target_site),
                }
            if render_review:
                from .receipts import _directory_inventory
                seen_render_dirs: set[str] = set()
                for _staged_html, dest_html, _staged_renders, dest_renders in staged_review_bundles:
                    if dest_html.is_file():
                        artifacts[f"review_html:{dest_html.name}"] = dest_html
                    sidecar = dest_html.with_suffix(".meta.json")
                    if sidecar.is_file():
                        artifacts[f"review_meta:{sidecar.name}"] = sidecar
                    render_key = str(dest_renders)
                    if dest_renders.is_dir() and render_key not in seen_render_dirs:
                        seen_render_dirs.add(render_key)
                        directory_artifacts[f"review_renders:{dest_renders.name}"] = {
                            "path": normalize_repo_path(dest_renders, root),
                            "files": _directory_inventory(dest_renders),
                        }
            pinned_ledger = None
            if ledger_commit_path is not None and ledger_commit_path.is_file():
                pinned_ledger = ledger_head_sha256(ledger_commit_path)
            elif resolved_ledger is not None and resolved_ledger.is_file():
                pinned_ledger = ledger_head_sha256(resolved_ledger)
            elif replayed_ledger_head is not None:
                pinned_ledger = replayed_ledger_head
            receipt = build_finalization_receipt(
                root=root,
                work_key=work_key,
                work_id=work_id,
                status=status,
                artifacts=artifacts,
                input_stage3_hashes=input_stage3_hashes,
                spec_sha256=spec_sha,
                cross_page_ties_sha256=ties_sha,
                ledger_head_sha256=pinned_ledger,
                gate_summary=gate_summary,
                rest_summary=rest_summary,
                position_summary=position_gate_report,
                promoted_files=promoted,
                metadata={
                    "skipped_steps": skipped_steps,
                    "overrides": overrides,
                    "promoted_mei_sha256": sha256_file(out_mei),
                    "work_rest_fix": rest_summary.get("work"),
                    "work_spec_file_sha256": work_spec_file_sha256,
                    "cross_page_ties_sha256": cross_page_ties_sha256,
                    "work_ops_sha256": work_ops_sha256,
                    "effective_spec_sha256": effective_spec_sha256,
                    "directory_artifacts": directory_artifacts,
                },
            )
            _ensure_dir_tracked(receipt_path.parent, created_dirs, root)
            write_receipt(receipt_path, receipt)
            result["steps"]["receipt"] = str(receipt_path)
            result["receipt"] = receipt
            _maybe_fail("write_receipt", _fail_after_step)
            committed = True

        result["elapsed_s"] = round(time.monotonic() - t0, 2)
    except BaseException:
        if not committed:
            tx.restore()
            if refresh_invoked:
                _restore_report_backups(root, report_backups_existed, report_backup_names)
            _remove_created_dirs(created_dirs)
        raise
    finally:
        if committed:
            tx.commit_dir_backups()
        for path in own_temp_dirs:
            if path.exists() and path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
        ledger_lock.__exit__(None, None, None)
        repo_lock.__exit__(None, None, None)
    return result
