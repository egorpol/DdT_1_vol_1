#!/usr/bin/env python3
"""Blind external-vendor vision adapter for benchmark arms R2 and A2."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from edition_pipeline.receipts import atomic_write_json  # noqa: E402
from edition_pipeline.telemetry import (  # noqa: E402
    build_child_call_record,
    count_prompt_images,
    normalize_token_usage,
    utc_now,
)

FORBIDDEN_SUBSTRINGS = (
    str(ROOT),
    ROOT.name,
    "DdT_1_vol_1",
    "01_scheidt_",
    "01_scheidt_tabulatura_nova_final",
    "validation/",
    "validation/remediation",
    ".mei",
    "_key.json",
)
DEFAULT_MODEL = "gpt-6.2-sol"
BLIND_ISOLATION_MODE = "bwrap_mount_namespace_staged_tempdir_codex_readonly"
SYSTEM_RO_PATHS = ("/usr", "/etc", "/bin", "/lib", "/lib64", "/sbin")


def _assert_blind_text(text: str, label: str) -> None:
    for needle in FORBIDDEN_SUBSTRINGS:
        if needle and needle in text:
            raise SystemExit(f"Blind isolation violated in {label}: {needle}")


def _path_contains_repo(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    root = ROOT.resolve()
    text = str(resolved)
    if resolved == root or root in resolved.parents:
        return True
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        pass
    # Binding an ancestor of the repository would expose ROOT and validation/.
    if resolved in root.parents:
        return True
    if str(root) in text or str(root / "validation") in text:
        return True
    if "validation/" in text or text.endswith("/validation") or "/validation/" in text:
        return True
    return False


def _assert_bind_paths_safe(paths: list[Path]) -> None:
    for path in paths:
        if _path_contains_repo(path):
            raise SystemExit(f"Refusing to bind repository or validation path into vendor namespace: {path}")


def _reencode_png(src: Path, dest: Path) -> None:
    try:
        from PIL import Image
    except ImportError as exc:
        raise SystemExit("Pillow is required to sanitize vendor input images") from exc
    try:
        with Image.open(src) as im:
            rgb = im.convert("RGB")
            clean = Image.frombytes("RGB", rgb.size, rgb.tobytes())
            dest.parent.mkdir(parents=True, exist_ok=True)
            clean.save(dest, format="PNG")
    except Exception as exc:
        raise SystemExit(f"Rejected non-image input {src}: {exc}") from exc


def _schema_text(schema: dict[str, Any] | Path) -> str:
    if isinstance(schema, Path):
        return Path(schema).read_text(encoding="utf-8")
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def stage_isolated_workdir(
    *,
    prompt: str,
    images: list[Path],
    schema: dict[str, Any] | Path,
) -> tuple[Path, Path, list[Path], Path]:
    _assert_blind_text(prompt, "prompt")
    schema_text = _schema_text(schema)
    _assert_blind_text(schema_text, "schema")
    tmp = Path(tempfile.mkdtemp(prefix="vendor_blind_"))
    try:
        prompt_path = tmp / "prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        copied = []
        for index, image in enumerate(images, start=1):
            src = Path(image)
            dest = tmp / f"image_{index:03d}.png"
            _reencode_png(src, dest)
            copied.append(dest)
        schema_path = tmp / "schema.json"
        schema_path.write_text(schema_text, encoding="utf-8")
        listing = " ".join(p.name for p in tmp.iterdir())
        _assert_blind_text(listing, "workdir listing")
        return tmp, prompt_path, copied, schema_path
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def build_codex_command(
    *,
    workdir: Path,
    images: list[Path],
    schema_path: Path,
    out_path: Path,
    model: str | None = None,
) -> list[str]:
    cmd = ["codex", "exec", "--skip-git-repo-check", "--json"]
    if model:
        cmd.extend(["-m", str(model)])
    for image in images:
        cmd.extend(["-i", str(image)])
    cmd.extend([
        "--output-schema", str(schema_path),
        "-o", str(out_path),
        "--ephemeral",
        "--sandbox", "read-only",
        "-C", str(workdir),
        "-",
    ])
    return cmd


def build_bwrap_codex_command(
    *,
    workdir: Path,
    images: list[Path],
    schema_path: Path,
    out_path: Path,
    model: str | None,
    codex_bin: str | None = None,
    codex_home: Path | None = None,
) -> list[str]:
    workdir = Path(workdir)
    resolved_codex = Path(codex_bin) if codex_bin else None
    if resolved_codex is None:
        found = shutil.which("codex")
        resolved_codex = Path(found) if found else Path("codex")
    home = Path(codex_home) if codex_home is not None else Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    cmd = ["bwrap"]
    bound: list[Path] = []
    for raw in SYSTEM_RO_PATHS:
        path = Path(raw)
        if path.exists():
            cmd.extend(["--ro-bind", str(path), str(path)])
            bound.append(path)
    if resolved_codex.is_absolute() or resolved_codex.exists():
        parent = resolved_codex.resolve().parent if resolved_codex.exists() else resolved_codex.parent
        under_usr = False
        try:
            parent.resolve().relative_to(Path("/usr"))
            under_usr = True
        except (ValueError, OSError):
            under_usr = str(parent).startswith("/usr/")
        if not under_usr and not _path_contains_repo(parent):
            cmd.extend(["--ro-bind-try", str(parent), str(parent)])
            bound.append(parent)
    if not _path_contains_repo(home):
        cmd.extend(["--ro-bind-try", str(home), str(home)])
        bound.append(home)
    cmd.extend([
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--die-with-parent",
        "--bind", str(workdir), "/work",
        "--chdir", "/work",
    ])
    bound.append(workdir)
    _assert_bind_paths_safe([p for p in bound if p != workdir])
    inner_images = [Path("/work") / Path(image).name for image in images]
    inner = ["codex", "exec", "--skip-git-repo-check", "--json"]
    if model:
        inner.extend(["-m", str(model)])
    for image in inner_images:
        inner.extend(["-i", str(image)])
    inner.extend([
        "--output-schema", "/work/schema.json",
        "-o", "/work/out.json",
        "--ephemeral",
        "--sandbox", "read-only",
        "-C", "/work",
        "-",
    ])
    cmd.append("--")
    cmd.extend(inner)
    return cmd


def _codex_usage_tokens(usage: dict[str, Any]) -> dict[str, Any]:
    cache_read = int(usage.get("cached_input_tokens") or usage.get("cache_read_tokens") or 0)
    raw_input = int(usage.get("input_tokens") or 0)
    if "cached_input_tokens" in usage:
        uncached = max(0, raw_input - cache_read)
    else:
        uncached = raw_input
    output_tokens = int(usage.get("output_tokens") or 0)
    return {
        "input_tokens": uncached,
        "cache_read_tokens": cache_read,
        "output_tokens": output_tokens,
        "total_tokens": uncached + cache_read + output_tokens,
        "tokens_recorded": True,
    }


def _parse_jsonl_telemetry(stdout: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    tokens = None
    revision = None
    thread_id = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("type") == "thread.started" and isinstance(payload.get("thread_id"), str):
            thread_id = payload["thread_id"]
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None
        if usage and any(k in usage for k in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_read_tokens")):
            tokens = _codex_usage_tokens(usage)
        for container in (payload, usage or {}):
            value = container.get("model_revision")
            if isinstance(value, str) and value:
                revision = value
    return tokens, revision, thread_id


def _validate_result(payload: Any, schema: dict[str, Any]) -> None:
    expected_type = schema.get("type")
    if expected_type == "object" and not isinstance(payload, dict):
        raise SystemExit("Vendor result is not a JSON object")
    if expected_type == "array" and not isinstance(payload, list):
        raise SystemExit("Vendor result is not a JSON array")
    if isinstance(payload, dict):
        missing = [key for key in (schema.get("required") or []) if key not in payload]
        if missing:
            raise SystemExit(f"Vendor result missing required keys: {missing}")


def _resolve_prompt(args: argparse.Namespace) -> str:
    if args.prompt_text:
        return str(args.prompt_text)
    if not args.prompt:
        return ""
    prompt_path = Path(args.prompt)
    if prompt_path.is_file():
        return prompt_path.read_text(encoding="utf-8")
    return str(args.prompt)


def _load_schema(args: argparse.Namespace) -> tuple[dict[str, Any] | Path, dict[str, Any]]:
    if args.schema:
        path = Path(args.schema)
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SystemExit("Schema must be a JSON object")
        return path, data
    schema = {"type": "object"}
    return schema, schema


def run_adapter(args: argparse.Namespace) -> dict[str, Any]:
    prompt = _resolve_prompt(args)
    images = [Path(p) for p in (args.image or [])]
    schema_src, schema_obj = _load_schema(args)
    workdir = None
    try:
        workdir, prompt_path, copied, schema_path = stage_isolated_workdir(
            prompt=prompt, images=images, schema=schema_src,
        )
        out_json = workdir / "out.json"
        model = args.model or DEFAULT_MODEL
        cmd = build_bwrap_codex_command(
            workdir=workdir, images=copied, schema_path=schema_path, out_path=out_json, model=model,
        )
        started = utc_now()
        t0 = time.monotonic()
        status = "ok"
        tokens = None
        revision = args.model_revision
        conversation_id = args.conversation_id
        result_payload: Any = None
        if args.dry_run:
            payload = {
                "ok": True,
                "dry_run": True,
                "workdir": str(workdir),
                "command": cmd,
                "images": [str(p) for p in copied],
                "schema": str(schema_path),
                "isolated_blind_dir": True,
                "blind_isolation_mode": BLIND_ISOLATION_MODE,
                "arm_id": args.arm,
            }
            print(json.dumps(payload, indent=2))
            return payload
        if args.mock_response:
            shutil.copy2(args.mock_response, out_json)
            result_payload = json.loads(out_json.read_text(encoding="utf-8"))
            tokens = normalize_token_usage(
                args.mock_tokens and json.loads(Path(args.mock_tokens).read_text(encoding="utf-8"))
            )
        else:
            if shutil.which("bwrap") is None:
                raise SystemExit("bwrap is required for live vendor execution; refusing unisolated run")
            proc = subprocess.run(cmd, cwd=str(workdir), capture_output=True, text=True, input=prompt)
            if proc.returncode != 0:
                status = "error"
                raise SystemExit(f"codex exec failed rc={proc.returncode}: {proc.stderr}")
            parsed_tokens, parsed_rev, thread_id = _parse_jsonl_telemetry(proc.stdout)
            if parsed_tokens:
                tokens = parsed_tokens
            if parsed_rev:
                revision = parsed_rev
            if not conversation_id and thread_id:
                conversation_id = thread_id
            result_payload = json.loads(out_json.read_text(encoding="utf-8"))
        _validate_result(result_payload, schema_obj)
        wall = time.monotonic() - t0
        images_doc = count_prompt_images([str(p) for p in copied])
        record = build_child_call_record(
            stage=args.arm or "vendor",
            unit_id=args.unit_id,
            scope_id=args.scope_id,
            round_label=args.round_label,
            role=args.role or "external_vendor",
            model=model,
            model_revision=revision,
            conversation_id=conversation_id,
            tokens=tokens,
            image_count=images_doc["image_count"],
            image_breakdown=images_doc["image_breakdown"],
            wall_seconds=wall,
            started_utc=started,
            finished_utc=utc_now(),
            status=status,
        )
        payload = {
            "ok": status == "ok",
            "arm_id": args.arm,
            "response": result_payload,
            "result": result_payload,
            "isolated_blind_dir": True,
            "blind_isolation_mode": BLIND_ISOLATION_MODE,
            "command": cmd,
            "telemetry": record,
            "workdir": str(workdir),
        }
        if args.out:
            atomic_write_json(Path(args.out), payload)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return payload
    finally:
        if workdir is not None and not args.keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--arm", choices=("R2", "A2"), default="A2")
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-text")
    ap.add_argument("--image", action="append", default=[])
    ap.add_argument("--schema")
    ap.add_argument("--out")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--mock-response")
    ap.add_argument("--mock-tokens")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--model-revision")
    ap.add_argument("--conversation-id")
    ap.add_argument("--unit-id")
    ap.add_argument("--scope-id")
    ap.add_argument("--round-label")
    ap.add_argument("--role")
    ap.add_argument("--keep-workdir", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    run_adapter(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
