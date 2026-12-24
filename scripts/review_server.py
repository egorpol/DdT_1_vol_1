#!/usr/bin/env python3
"""Serve the review workbench and persist its active reviews to a local bundle."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import socket
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote

ROOT = Path(__file__).resolve().parents[1]
API_PATH = "/api/review-state"
PACKET_API_PATH = "/api/packet-state"
PACKET_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
STORAGE_PREFIX = "ddt-01-review-v2:"
BUNDLE_KIND = "review-workbench-bundle"
FORMAT_VERSION = 1
MAX_BODY_BYTES = 10 * 1024 * 1024
GRADE_KEYS = ("system_grades", "grades")
EDIT_KEYS = ("system_mei_edits", "measure_mei_edits", "zone_edits", "facs_links")
TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_timestamp(value: object) -> datetime | None:
    if isinstance(value, str) and TIMESTAMP_RE.fullmatch(value):
        try:
            return datetime.fromisoformat(value).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def valid_storage_key(key: object) -> bool:
    return isinstance(key, str) and key.startswith(STORAGE_PREFIX) and len(key) > len(STORAGE_PREFIX)


def grade_and_note(record: object) -> tuple[str, str]:
    if isinstance(record, str):
        return record, ""
    if isinstance(record, dict):
        grade, note = record.get("grade"), record.get("note")
        return grade if isinstance(grade, str) else "", note if isinstance(note, str) else ""
    return "", ""


def has_review_activity(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    for field in GRADE_KEYS:
        records = entry.get(field)
        if isinstance(records, dict):
            for record in records.values():
                grade, note = grade_and_note(record)
                if grade or note.strip():
                    return True
    return any(isinstance(entry.get(field), dict) and entry[field] for field in EDIT_KEYS)


def validate_bundle(bundle: object) -> dict:
    if (not isinstance(bundle, dict) or type(bundle.get("format_version")) is not int
            or bundle["format_version"] != FORMAT_VERSION or bundle.get("kind") != BUNDLE_KIND
            or not isinstance(bundle.get("entries"), dict)):
        raise ValueError(f"Expected a {BUNDLE_KIND} version {FORMAT_VERSION} with an entries object")
    for key, entry in bundle["entries"].items():
        if not valid_storage_key(key) or not isinstance(entry, dict):
            raise ValueError(f"Invalid review entry for {key!r}")
        if entry.get("storage_key", key) != key:
            raise ValueError(f"Entry storage_key does not match {key!r}")
        for field in (*GRADE_KEYS, *EDIT_KEYS):
            if field in entry and not isinstance(entry[field], dict):
                raise ValueError(f"{key}: {field} must be an object")
    return bundle


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}")


def load_json(raw: str) -> object:
    return json.loads(raw, parse_constant=_reject_json_constant)


def _json_bytes(data: object, *, indent: int | None = None) -> bytes:
    return (json.dumps(data, indent=indent, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


class ReviewStateError(RuntimeError):
    """The review state could not be read or written."""


class ReviewStateStore:
    def __init__(self, state_file: Path):
        self.state_file = Path(state_file).resolve()
        self.lock_file = self.state_file.with_name(f".{self.state_file.name}.lock")
        self._lock = threading.Lock()

    @contextmanager
    def _locked(self):
        with self._lock:
            try:
                self.lock_file.parent.mkdir(parents=True, exist_ok=True)
                with self.lock_file.open("a+b") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    yield
            except OSError as exc:
                raise ReviewStateError(f"Could not access review state {self.state_file}: {exc}") from exc

    def _read(self) -> dict:
        try:
            raw = self.state_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {
                "format_version": FORMAT_VERSION, "kind": BUNDLE_KIND,
                "updated_utc": utc_now(), "source": "review_server", "entries": {},
            }
        except UnicodeError as exc:
            raise ReviewStateError(f"Invalid review state {self.state_file}: {exc}") from exc
        try:
            bundle = validate_bundle(load_json(raw))
            _json_bytes(bundle)
        except (ValueError, RecursionError) as exc:
            raise ReviewStateError(f"Invalid review state {self.state_file}: {exc}") from exc
        if parse_timestamp(bundle.get("updated_utc")) is None:
            bundle["updated_utc"] = utc_now()
        bundle["source"] = "review_server"
        return bundle

    def read(self) -> dict:
        with self._locked():
            return self._read()

    def _write(self, bundle: dict) -> None:
        bundle["updated_utc"] = utc_now()
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.state_file.parent, mode="wb", delete=False) as out:
                temp_path = Path(out.name)
                out.write(_json_bytes(bundle, indent=2))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_path, self.state_file)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def update(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ValueError("Request body must be an object")
        bulk = "entries" in body
        if bulk:
            incoming = body["entries"]
            mode = body.get("mode", "merge")
            if not isinstance(incoming, dict) or mode not in ("merge", "replace"):
                raise ValueError("Expected an entries object and mode merge or replace")
        else:
            key = body.get("storage_key")
            if not valid_storage_key(key):
                raise ValueError(f"Expected a storage_key starting with {STORAGE_PREFIX}")
            payload = body.get("payload", body.get("entry"))
            if body.get("clear") is True:
                payload = {}
            if not isinstance(payload, dict):
                raise ValueError("Expected a payload or entry object")
            incoming = {key: {**payload, "saved_utc": body.get("saved_utc", payload.get("saved_utc"))}}
            mode = "merge"
        for key, entry in incoming.items():
            if not valid_storage_key(key) or not isinstance(entry, dict):
                raise ValueError(f"Invalid review entry for {key!r}")
            for field in (*GRADE_KEYS, *EDIT_KEYS, "meta", "summary", "mei_edit_baselines"):
                if field in entry and not isinstance(entry[field], dict):
                    raise ValueError(f"{key}: {field} must be an object")

        with self._locked():
            bundle = self._read()
            before = bundle["entries"]
            entries = {} if mode == "replace" else dict(before)
            stored = []
            for key, entry in incoming.items():
                timestamp = parse_timestamp(entry.get("saved_utc"))
                existing = parse_timestamp(entries.get(key, {}).get("saved_utc"))
                if bulk and body.get("force") is not True and existing is not None:
                    if timestamp is None or timestamp < existing:
                        continue
                if has_review_activity(entry):
                    entries[key] = {
                        **dict.fromkeys((*GRADE_KEYS, *EDIT_KEYS, "meta", "summary"), {}),
                        **entry,
                        "storage_key": key,
                        "saved_utc": timestamp.isoformat().replace("+00:00", "Z") if timestamp else utc_now(),
                        "mei_edit_baselines": {"measures": {}, "systems": {}, **entry.get("mei_edit_baselines", {})},
                    }
                    stored.append(key)
                elif not bulk or entry.get("clear") is True:
                    entries.pop(key, None)
            removed = sorted(before.keys() - entries.keys())
            if stored or removed:
                bundle["entries"] = entries
                self._write(bundle)
            return {
                "updated_utc": bundle["updated_utc"], "entry_count": len(entries),
                "stored_keys": stored, "removed_keys": removed,
            }

    def delete(self, key: str) -> dict:
        if not valid_storage_key(key):
            raise ValueError(f"Expected a key starting with {STORAGE_PREFIX}")
        with self._locked():
            bundle = self._read()
            entries = bundle["entries"]
            removed = key in entries
            if removed:
                del entries[key]
                self._write(bundle)
            return {"removed": removed, "entry_count": len(entries)}


class PacketStateStore:
    def __init__(self, root: Path, packet: str):
        runs = root / "validation" / "runs"
        self.path = runs / packet / "decisions.json"
        if (runs.resolve() != runs or self.path.resolve() != self.path
                or not self.path.is_relative_to(runs)):
            raise ValueError("Packet state path escapes its storage directory")
        self.packet = packet

    def read(self) -> dict:
        try:
            data = load_json(self.path.read_text(encoding="utf-8"))
            _json_bytes(data)
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError) as exc:
            raise ReviewStateError("Packet decisions.json is invalid") from exc
        if not isinstance(data, dict) or not isinstance(data.get("decisions"), dict):
            raise ReviewStateError("Packet decisions.json must contain a decisions object")
        return data["decisions"]

    def update(self, body: dict) -> dict:
        if "decisions" in body:
            if ("item_id" in body or "decision" in body or not isinstance(body["decisions"], dict)
                    or any(not key.strip() or not isinstance(value, dict)
                           for key, value in body["decisions"].items())):
                raise ValueError("Expected a decisions object keyed by item ID")
        elif (not isinstance(body.get("item_id"), str) or not body["item_id"].strip()
              or not isinstance(body.get("decision"), dict)):
            raise ValueError("Expected an item_id and a decision object")

        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(".decisions.json.lock")
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "rb+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if "decisions" in body:
                decisions = body["decisions"]
            else:
                decisions = self.read()
                decisions[body["item_id"]] = body["decision"]
            updated = utc_now()
            state = {"schema_version": 1, "packet": self.packet, "updated_utc": updated, "decisions": decisions}
            raw = _json_bytes(state, indent=2)
            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.path.parent, prefix=".decisions-", delete=False) as temp:
                    temp_path = Path(temp.name)
                    temp.write(raw)
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp_path, self.path)
            finally:
                if temp_path is not None:
                    temp_path.unlink(missing_ok=True)
        return {"updated_utc": updated, "decision_count": len(decisions)}


class ReviewRequestHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, root: Path, store: ReviewStateStore, **kwargs):
        self.root = root
        self.store = store
        super().__init__(*args, directory=str(root), **kwargs)

    def _json(self, status: int, data: dict) -> None:
        raw = _json_bytes(data)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _api_error(self, status: int, error: str) -> None:
        self._json(status, {"error": error, "server": True})

    def _origin_allowed(self) -> bool:
        origins = self.headers.get_all("Origin", [])
        if not origins:
            return True
        port = self.server.server_port
        return len(origins) == 1 and any(
            origins[0] in (f"http://{host}", f"http://{host}:{port}")
            for host in ("localhost", "127.0.0.1", "[::1]")
        )

    def _read_body(self) -> dict | None:
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0])
                or self.headers.get("Transfer-Encoding") is not None):
            self._api_error(400, "A valid Content-Length is required")
            return None
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY_BYTES)) or int(digits) > MAX_BODY_BYTES:
            self._api_error(413, "Review request exceeds 10 MiB")
            return None
        size = int(digits)
        try:
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError("Incomplete request")
            body = load_json(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("Expected an object")
            _json_bytes(body)
        except (ValueError, RecursionError):
            self._api_error(400, "Expected a valid UTF-8 JSON object")
            return None
        return body

    def _handle_api(self) -> bool:
        path, _, query = self.path.partition("?")
        if not path.startswith("/api/"):
            return False
        if path == PACKET_API_PATH:
            self._handle_packet_api(query)
            return True
        if path != API_PATH:
            self._api_error(404, "Unknown API route")
            return True
        if self.command in ("POST", "DELETE") and not self._origin_allowed():
            self._api_error(403, "Review writes require a loopback Origin")
            return True
        params = parse_qs(query, keep_blank_values=True)
        key = params.get("key", [None])[0]
        try:
            if self.command == "GET":
                if key is not None and (len(params["key"]) != 1 or not valid_storage_key(key)):
                    raise ValueError(f"Expected a single key starting with {STORAGE_PREFIX}")
                bundle = self.store.read()
                result = (
                    {**bundle, "state_file": str(self.store.state_file)}
                    if key is None else {"storage_key": key, "entry": bundle["entries"].get(key)}
                )
            elif self.command == "POST":
                body = self._read_body()
                if body is None:
                    return True
                result = {"ok": True, **self.store.update(body)}
            elif self.command == "DELETE":
                if len(params.get("key", [])) != 1:
                    raise ValueError("Expected a single key")
                result = {"ok": True, **self.store.delete(key)}
            else:
                self._api_error(405, "Method not allowed")
                return True
        except ValueError as exc:
            self._api_error(400, str(exc))
        except ReviewStateError as exc:
            self._api_error(500, str(exc))
        else:
            self._json(200, {**result, "server": True})
        return True

    def _handle_packet_api(self, query: str) -> None:
        packets = parse_qs(query, keep_blank_values=True).get("packet", [])
        if len(packets) != 1 or not PACKET_SLUG.fullmatch(packets[0]):
            self._api_error(400, "Expected a single valid packet slug")
            return
        packet = packets[0]
        if self.command == "POST" and (not self.headers.get("Origin") or not self._origin_allowed()):
            self._api_error(403, "Packet writes require a loopback Origin")
            return
        try:
            store = PacketStateStore(self.root, packet)
            if self.command in ("GET", "HEAD"):
                result = {"state_file": str(store.path), "decisions": store.read()}
            elif self.command == "POST":
                body = self._read_body()
                if body is None:
                    return
                result = store.update(body)
            else:
                self._api_error(405, "Method not allowed")
                return
        except ValueError as exc:
            self._api_error(400, str(exc))
        except (OSError, RuntimeError) as exc:
            self._api_error(500, str(exc))
        else:
            self._json(200, {"ok": True, "server": True, "packet": packet, **result})

    def send_error(self, code, message=None, explain=None):
        path = getattr(self, "path", "").partition("?")[0]
        if code == 501 and path.startswith("/api/"):
            if path in (API_PATH, PACKET_API_PATH):
                self._api_error(405, "Method not allowed")
            else:
                self._api_error(404, "Unknown API route")
            return
        super().send_error(code, message, explain)

    def send_head(self):
        try:
            translated = Path(self.translate_path(self.path))
            resolved = translated.resolve()
            url_path = unquote(self.path.partition("?")[0])
            candidates = [resolved]
            if resolved.is_dir():
                candidates.extend((translated / name).resolve() for name in ("index.html", "index.htm"))
            if ".." in url_path.split("/") or any(not p.is_relative_to(self.root) for p in candidates):
                self.send_error(403, "Static path outside the review root")
                return None
        except (ValueError, OSError, RuntimeError):
            self.send_error(404, "Static file not found")
            return None
        return super().send_head()

    def do_GET(self):
        if not self._handle_api():
            super().do_GET()

    def do_HEAD(self):
        if not self._handle_api():
            super().do_HEAD()

    def do_POST(self):
        if not self._handle_api():
            self.send_error(405)

    do_DELETE = do_PUT = do_PATCH = do_OPTIONS = do_POST


def create_server(
    *, bind: str = "127.0.0.1", port: int = 8000, root: Path = ROOT,
    state_file: Path | None = None,
) -> ThreadingHTTPServer:
    root = Path(root).resolve()
    store = ReviewStateStore(state_file if state_file is not None else root / "validation/runs/local_review_state.json")

    def handler(*args, **kwargs):
        return ReviewRequestHandler(*args, root=root, store=store, **kwargs)

    if ":" in bind:
        class IPv6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6

        return IPv6Server((bind, port), handler)
    return ThreadingHTTPServer((bind, port), handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--state-file", type=Path)
    args = parser.parse_args(argv)
    with create_server(bind=args.bind, port=args.port, root=args.root, state_file=args.state_file) as server:
        host = f"[{args.bind}]" if ":" in args.bind else args.bind
        print(f"Serving review workbench at http://{host}:{server.server_port}/validation/runs/index.html", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
