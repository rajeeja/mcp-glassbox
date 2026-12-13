"""Full-fidelity wire log, and what is built on it: replay, HAR export, CI checks.

Steps keep summarized JSON for reading. The wire log keeps every JSON-RPC
message exactly as sent (secret-keyed values aside), one per line::

    {"t": 0.0123, "dir": "c2s" | "s2c", "msg": {...}}

``t`` is seconds since the session started.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any, Iterator

from mcp_glassbox.schema import _SECRET_KEY_RE, TraceSession

WIRE_SUFFIX = ".wire.ndjson"


def scrub_secrets(value: Any) -> Any:
    """Replace values under secret-looking keys; leave everything else exact."""
    if isinstance(value, dict):
        return {
            k: ("<redacted>" if _SECRET_KEY_RE.search(str(k)) else scrub_secrets(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_secrets(v) for v in value]
    return value


class WireLog:
    """Append-only, thread-safe writer for one session's wire log."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._t0 = time.perf_counter()
        self._lock = threading.Lock()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self._fh: IO[str] | None = os.fdopen(fd, "a", encoding="utf-8")

    def write(self, direction: str, msg: Any) -> None:
        line = json.dumps(
            {
                "t": round(time.perf_counter() - self._t0, 4),
                "dir": direction,
                "msg": scrub_secrets(msg),
            },
            separators=(",", ":"),
        )
        with self._lock:
            if self._fh is not None:
                self._fh.write(line + "\n")
                self._fh.flush()

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None


def wire_path_for(jsonl: Path) -> Path:
    name = jsonl.name
    stem = name[: -len(".jsonl")] if name.endswith(".jsonl") else jsonl.stem
    return jsonl.with_name(stem + WIRE_SUFFIX)


def read_wire(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn last line from a crash
        if isinstance(rec, dict) and isinstance(rec.get("msg"), dict):
            records.append(rec)
    return records


# ---------------------------------------------------------------------------
# Replay: serve a recorded session as a stdio MCP server.
# ---------------------------------------------------------------------------


def _match_key(msg: dict[str, Any]) -> tuple[str, str]:
    raw = msg.get("params")
    params: dict[str, Any] = raw if isinstance(raw, dict) else {}
    method = str(msg.get("method"))
    if method == "tools/call":
        return method, json.dumps(
            [params.get("name"), params.get("arguments") or {}], sort_keys=True
        )
    if method in ("resources/read", "prompts/get"):
        return method, json.dumps(
            [params.get("uri"), params.get("name"), params.get("arguments")], sort_keys=True
        )
    return method, ""


def _progress_token(msg: dict[str, Any]) -> Any:
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    if msg.get("method") == "notifications/progress":
        return params.get("progressToken")
    meta = params.get("_meta")
    return meta.get("progressToken") if isinstance(meta, dict) else None


def _progress_owner(note: dict[str, Any], requests: dict[str, dict[str, Any]]) -> str | None:
    """The open request whose ``progressToken`` this progress notification carries."""
    token = _progress_token(note) if note.get("method") == "notifications/progress" else None
    if token is None:
        return None
    for key, req in requests.items():
        if _progress_token(req) == token:
            return key
    return None


class Cassette:
    """Recorded request → (notifications, response) pairs, matched in order."""

    def __init__(self, records: list[dict[str, Any]]) -> None:
        requests: dict[str, dict[str, Any]] = {}
        self._exact: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._by_method: dict[str, list[dict[str, Any]]] = {}
        pending_notes: dict[str, list[dict[str, Any]]] = {}
        for rec in records:
            msg = rec["msg"]
            if rec.get("dir") == "c2s" and "method" in msg and "id" in msg:
                key = json.dumps(msg["id"])
                requests[key] = msg
                pending_notes[key] = []
            elif rec.get("dir") == "s2c" and "method" in msg and "id" not in msg:
                owner = _progress_owner(msg, requests)
                if owner is None and pending_notes:
                    # Otherwise attribute it to the request opened most recently.
                    owner = list(pending_notes)[-1]
                if owner is not None:
                    pending_notes[owner].append(msg)
            elif rec.get("dir") == "s2c" and "id" in msg and "method" not in msg:
                key = json.dumps(msg["id"])
                req = requests.pop(key, None)
                if req is None:
                    continue
                entry = {
                    "request": req,
                    "response": msg,
                    "notifications": pending_notes.pop(key, []),
                }
                self._exact.setdefault(_match_key(req), []).append(entry)
                self._by_method.setdefault(str(req["method"]), []).append(entry)

    def answer(self, msg: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Recorded notifications and response for ``msg``, re-addressed to its id."""
        key = _match_key(msg)
        queue = self._exact.get(key)
        entry: dict[str, Any] | None = None
        if queue:
            entry = queue.pop(0) if len(queue) > 1 else queue[0]
        elif key[0] in ("initialize", "tools/list", "resources/list", "prompts/list", "ping"):
            fallback = self._by_method.get(key[0])
            entry = fallback[0] if fallback else None
        if entry is None:
            return [], {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {
                    "code": -32601,
                    "message": f"mcp-glassbox replay: no recorded response for {key[0]}",
                    "data": {"method": key[0], "match": key[1][:500]},
                },
            }
        response = dict(entry["response"])
        response["id"] = msg.get("id")
        notes = []
        rp = msg.get("params")
        req_params: dict[str, Any] = rp if isinstance(rp, dict) else {}
        rm = req_params.get("_meta")
        token = rm.get("progressToken") if isinstance(rm, dict) else None
        for note in entry["notifications"]:
            note = json.loads(json.dumps(note))
            if note.get("method") == "notifications/progress":
                if token is None:
                    continue  # the client did not ask for progress this time
                note.setdefault("params", {})["progressToken"] = token
            notes.append(note)
        return notes, response


def serve_replay(
    records: list[dict[str, Any]],
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
) -> int:
    """Answer stdio JSON-RPC requests from a recording. Notifications are ignored."""
    cassette = Cassette(records)
    src = stdin or sys.stdin
    dst = stdout or sys.stdout
    for line in src:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict) or "id" not in msg or "method" not in msg:
            continue
        notes, response = cassette.answer(msg)
        for out in [*notes, response]:
            dst.write(json.dumps(out) + "\n")
        dst.flush()
    return 0


# ---------------------------------------------------------------------------
# HAR export (one entry per JSON-RPC request), for HAR viewers and diff tools.
# ---------------------------------------------------------------------------


def _iso_at(base_iso: str, offset_s: float) -> str:
    from datetime import datetime, timedelta

    try:
        base = datetime.fromisoformat(base_iso)
    except ValueError:
        return base_iso
    return (base + timedelta(seconds=offset_s)).isoformat(timespec="milliseconds")


def _pairs(records: list[dict[str, Any]]) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    open_reqs: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    done: dict[str, dict[str, Any]] = {}
    for rec in records:
        msg = rec["msg"]
        if "method" in msg and "id" in msg:
            key = f"{rec.get('dir')}:{json.dumps(msg['id'])}"
            open_reqs[key] = rec
            order.append(key)
        elif "id" in msg and "method" not in msg:
            other = "c2s" if rec.get("dir") == "s2c" else "s2c"
            key = f"{other}:{json.dumps(msg['id'])}"
            if key in open_reqs:
                done[key] = rec
    for key in order:
        yield open_reqs[key], done.get(key)


def to_har(session: TraceSession, records: list[dict[str, Any]]) -> dict[str, Any]:
    entries = []
    url = session.command[0] if session.transport == "http" and session.command else "stdio://"
    for req, resp in _pairs(records):
        msg = req["msg"]
        body = json.dumps(msg)
        out = json.dumps(resp["msg"]) if resp else ""
        wait_ms = round(((resp["t"] if resp else req["t"]) - req["t"]) * 1000.0, 2)
        tool = (msg.get("params") or {}).get("name") if msg.get("method") == "tools/call" else None
        entries.append(
            {
                "startedDateTime": _iso_at(session.created_at, float(req["t"])),
                "time": wait_ms,
                "comment": f"{msg.get('method')}" + (f" {tool}" if tool else ""),
                "request": {
                    "method": "POST",
                    "url": f"{url.rstrip('/')}/{msg.get('method')}",
                    "httpVersion": "JSON-RPC/2.0",
                    "headers": [],
                    "queryString": [],
                    "cookies": [],
                    "headersSize": -1,
                    "bodySize": len(body),
                    "postData": {"mimeType": "application/json", "text": body},
                },
                "response": {
                    "status": 200
                    if resp and "error" not in resp["msg"]
                    else (0 if not resp else 500),
                    "statusText": "" if resp else "no response",
                    "httpVersion": "JSON-RPC/2.0",
                    "headers": [],
                    "cookies": [],
                    "content": {"size": len(out), "mimeType": "application/json", "text": out},
                    "redirectURL": "",
                    "headersSize": -1,
                    "bodySize": len(out),
                },
                "cache": {},
                "timings": {"send": 0, "wait": wait_ms, "receive": 0},
            }
        )
    return {
        "log": {
            "version": "1.2",
            "creator": {"name": "mcp-glassbox", "version": _version()},
            "pages": [],
            "entries": entries,
        }
    }


def _version() -> str:
    try:
        from importlib.metadata import version

        return version("mcp-glassbox")
    except Exception:
        return "0"
