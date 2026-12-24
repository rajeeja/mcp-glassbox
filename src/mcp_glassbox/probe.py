"""Active conformance probe: send a stdio server the calls that usually break it.

``mcp-glassbox probe -- <server command>`` starts the server under ``wrap`` (so
the whole exchange is recorded), then acts as a small MCP client. It checks the
handshake, JSON-RPC id handling, unknown methods and tools, notifications, and
how each tool answers a call that is missing its required arguments or passes
the wrong types. Findings are appended to the recorded session as checks, so
the HTML report, ``check`` and ``export-bundle`` all carry them.

Calls are chosen to be safe on a real server: a tool is only ever called with
its required arguments missing, with wrong-typed arguments when it declares
``readOnlyHint``, or with no arguments when it is read-only and needs none.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse
from urllib.request import url2pathname

from mcp_glassbox.html_report import write_session_report
from mcp_glassbox.lint import KNOWN_PROTOCOL_VERSIONS, SCHEMA_BLOAT_BYTES, SCHEMA_BLOAT_TOOLS
from mcp_glassbox.proxy_http import _extract_jsonrpc_from_response, create_http_proxy
from mcp_glassbox.schema import (
    CheckRecord,
    default_home_dir,
    load_session_jsonl,
    summarize_payload,
)

#: ``bug`` breaks the spec or the client; ``weak`` works but misleads the model.
SEVERITIES = ("bug", "weak", "note")

_WRONG_VALUE = {
    "string": 12345,
    "integer": "not-a-number",
    "number": "not-a-number",
    "boolean": "not-a-boolean",
    "array": "not-an-array",
    "object": "not-an-object",
}

#: Text a server sends when it hides the real reason a call failed.
#: A successful-looking result whose text is really a failure.
_ERROR_TEXT = re.compile(
    r'"status"\s*:\s*[45]\d\d|\b(unauthori[sz]ed|forbidden|requires an api key|'
    r"api key (is )?(missing|required|invalid)|traceback \(most recent call last\))",
    re.IGNORECASE,
)

#: Startup failures that mean "configure me", not "I am broken".
_NEEDS_CONFIG = re.compile(
    r"(?=.*\b(api[ _-]?key|token|credentials?|environment variable|env var)\b)"
    r"(?=.*\b(required|missing|not set|not configured|must be (set|provided)|invalid|"
    r"no \S+ (provided|found)))",
    re.IGNORECASE,
)


#: The launcher (uvx, npx, a shell) failed before the server ran at all.
_LAUNCH_FAILED = re.compile(
    r"No solution found when resolving|npm (ERR!|error) code E404|command not found|"
    r"No such file or directory",
    re.IGNORECASE,
)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


_GENERIC_ERROR = re.compile(
    r"^(an? )?(internal|unexpected|unknown) (server )?error|execution failed|"
    r"^error( occurred)?\.?$|something went wrong",
    re.IGNORECASE,
)


@dataclass
class Finding:
    id: str
    severity: str
    title: str
    detail: str
    tool: str | None = None
    request: Any = None
    response: Any = None

    def to_check(self) -> CheckRecord:
        status = {"bug": "fail", "weak": "warn"}.get(self.severity, "info")
        evidence = {"severity": self.severity}
        if self.tool:
            evidence["tool"] = self.tool
        if self.request is not None:
            evidence["request"] = _clip(self.request)
        if self.response is not None:
            evidence["response"] = _clip(self.response)
        return CheckRecord(
            id=f"probe_{self.id}",
            category="probe",
            label=self.title,
            status=status,
            detail=self.detail,
            evidence=evidence,
        )


@dataclass
class ProbeReport:
    command: list[str]
    server: dict[str, Any] = field(default_factory=dict)
    tools: int = 0
    calls: int = 0
    findings: list[Finding] = field(default_factory=list)
    session_jsonl: str | None = None
    session_html: str | None = None

    def count(self, severity: str) -> int:
        return sum(1 for f in self.findings if f.severity == severity)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["summary"] = {s: self.count(s) for s in SEVERITIES}
        return d


def _clip(value: Any) -> Any:
    return summarize_payload(value, max_depth=5, max_str=300)


class _Client:
    """Newline-delimited JSON-RPC over a child process, with per-request timeouts."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            bufsize=0,
        )
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.non_json: list[str] = []
        self.stderr: list[str] = []
        self.unsolicited: list[dict[str, Any]] = []
        self._readers = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for t in self._readers:
            t.start()
        self._next = 1000
        self.last_rid: Any = None

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self.non_json.append(line[:200])
                continue
            if isinstance(msg, dict):
                self.inbox.put(msg)
            else:
                self.non_json.append(line[:200])
        self.inbox.put(None)

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self.stderr.append(raw.decode("utf-8", errors="replace").rstrip())

    def alive(self) -> bool:
        return self.proc.poll() is None

    def send(self, msg: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def request(
        self, method: str, params: Any = None, *, rid: Any = None, timeout: float = 30.0
    ) -> dict[str, Any] | None:
        """Send a request; return its response, or None on timeout or server exit."""
        if rid is None:
            self._next += 1
            rid = self._next
        self.last_rid = rid
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self.send(msg)
        except (BrokenPipeError, OSError):
            return None
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                got = self.inbox.get(timeout=left)
            except queue.Empty:
                return None
            if got is None:
                self.inbox.put(None)
                return None
            if "method" in got:
                self._answer_server(got)
                continue
            if got.get("id") == rid and type(got.get("id")) is type(rid):
                return got
            if str(got.get("id")) == str(rid):
                # Same id, different JSON type: return it so the caller can flag it.
                got["_glassbox_id_type_changed"] = True
                return got
            self.unsolicited.append(got)

    def _answer_server(self, msg: dict[str, Any]) -> None:
        """Server-to-client requests (ping, roots, sampling) get a minimal reply."""
        if "id" not in msg:
            return
        method = msg.get("method")
        if method == "ping":
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"], "result": {}}
        elif method == "roots/list":
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": {"roots": []}}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": f"probe does not support {method}"},
            }
        try:
            self.send(reply)
        except OSError:
            pass

    def drain(self, seconds: float) -> list[dict[str, Any]]:
        """Messages that arrive within ``seconds`` without being asked for."""
        got: list[dict[str, Any]] = []
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            try:
                msg = self.inbox.get(timeout=left)
            except queue.Empty:
                break
            if msg is None:
                self.inbox.put(None)
                break
            if "method" in msg:
                self._answer_server(msg)
            else:
                got.append(msg)
        return got

    def close(self) -> int:
        rc = self._stop()
        # The trace marker is wrap's last stderr line; collect it before returning.
        for t in self._readers:
            t.join(timeout=10)
        return rc

    def _stop(self) -> int:
        try:
            assert self.proc.stdin is not None
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            return self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                # wrap gives the server 5 s after SIGTERM, then finalizes the trace.
                return self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                return self.proc.wait()


class _ProbeTransport(Protocol):
    non_json: list[str]
    stderr: list[str]
    last_rid: Any

    def alive(self) -> bool: ...
    def send(self, msg: dict[str, Any]) -> None: ...
    def request(
        self, method: str, params: Any = None, *, rid: Any = None, timeout: float = 30.0
    ) -> dict[str, Any] | None: ...
    def drain(self, seconds: float) -> list[dict[str, Any]]: ...
    def close(self) -> int: ...


class _HttpClient:
    """Streamable-HTTP JSON-RPC probe client routed through ``create_http_proxy``."""

    def __init__(
        self,
        url: str,
        *,
        trace_dir: Path,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.proxy = create_http_proxy(url, host="127.0.0.1", port=0, trace_dir=trace_dir)
        self.proxy.recorder.session.user_prompt = f"mcp-glassbox probe --url {url}"
        self._thread = threading.Thread(
            target=self.proxy.serve_forever, name="mcp-glassbox-probe-http", daemon=True
        )
        self._thread.start()
        self._base_url = f"{self.proxy.url}/"
        self._extra_headers = dict(headers or {})
        self._session_id: str | None = None
        self._protocol_version: str = KNOWN_PROTOCOL_VERSIONS[-1]
        self._alive = True
        self._next = 1000
        self.last_rid: Any = None
        self.non_json: list[str] = []
        self.stderr: list[str] = []
        self._stray: list[dict[str, Any]] = []
        self.jsonl_path: Path = self.proxy.recorder.jsonl_path

    def alive(self) -> bool:
        return self._alive

    def _headers(self) -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self._protocol_version,
            **self._extra_headers,
        }
        if self._session_id:
            hdrs["Mcp-Session-Id"] = self._session_id
        return hdrs

    def _post(
        self, msg: dict[str, Any], timeout: float
    ) -> tuple[int, str, bytes, dict[str, str]] | None:
        req = urllib.request.Request(
            self._base_url,
            data=json.dumps(msg).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = int(resp.status)
                ctype = resp.headers.get("Content-Type", "") or ""
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                return status, ctype, resp.read(), dict(resp.headers.items())
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:
                pass
            ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
            if exc.code in (401, 403):
                self._alive = False
                self.stderr.append(
                    f"HTTP {exc.code}: authentication token or API key required for this endpoint"
                )
                return None
            return int(exc.code), ctype, body, dict(exc.headers.items()) if exc.headers else {}
        except Exception as exc:
            self._alive = False
            self.stderr.append(f"HTTP connection failed: {type(exc).__name__}: {exc}")
            return None

    def send(self, msg: dict[str, Any]) -> None:
        res = self._post(msg, timeout=10.0)
        if res is None:
            return
        _status, ctype, body, _hdrs = res
        if not body.strip():
            return
        for got in _extract_jsonrpc_from_response(ctype, body):
            if "result" in got or "error" in got:
                self._stray.append(got)

    def request(
        self, method: str, params: Any = None, *, rid: Any = None, timeout: float = 30.0
    ) -> dict[str, Any] | None:
        if rid is None:
            self._next += 1
            rid = self._next
        self.last_rid = rid
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        res = self._post(msg, timeout=timeout)
        if res is None:
            return None
        _status, ctype, body, _hdrs = res
        if not body.strip():
            return None
        msgs = _extract_jsonrpc_from_response(ctype, body)
        for got in msgs:
            if "method" in got:
                continue
            if got.get("id") == rid and type(got.get("id")) is type(rid):
                if method == "initialize" and isinstance(got.get("result"), dict):
                    pv = got["result"].get("protocolVersion")
                    if isinstance(pv, str) and pv:
                        self._protocol_version = pv
                return got
            if str(got.get("id")) == str(rid):
                got["_glassbox_id_type_changed"] = True
                return got
        return msgs[-1] if msgs else None

    def drain(self, seconds: float) -> list[dict[str, Any]]:
        stray = list(self._stray)
        self._stray.clear()
        return stray

    def close(self) -> int:
        try:
            self.proxy.shutdown()
        except Exception:
            pass
        self._thread.join(timeout=5)
        try:
            self.proxy.server_close()
        except Exception:
            pass
        self.proxy.state.wire.close()
        self.proxy.recorder.finalize()
        return 0


def _text_of(result: dict[str, Any]) -> str:
    parts = []
    content = result.get("content")
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "\n".join(parts).strip()


def _schema_types(prop: Any) -> set[str] | None:
    """Every JSON type the schema allows, or None when any value may be valid."""
    if not isinstance(prop, dict):
        return None
    t = prop.get("type")
    if isinstance(t, str):
        return {t}
    if isinstance(t, list) and all(isinstance(x, str) for x in t):
        return set(t)
    options = (prop.get("anyOf") or []) + (prop.get("oneOf") or [])
    if not options:
        return None
    found: set[str] = set()
    for option in options:
        sub = _schema_types(option)
        if sub is None:
            return None
        found |= sub
    return found


def _wrong_value(prop: Any) -> Any:
    """A value no branch of the schema accepts, or None when there is none."""
    allowed = _schema_types(prop)
    if not allowed or "null" in allowed or not allowed <= set(_WRONG_VALUE):
        return None
    for value in (12345, "not-a-number", "not-an-array", "not-an-object", 3.5):
        if not any(_type_ok(value, t) for t in allowed):
            return value
    return None


def _type_ok(value: Any, expected: str | None) -> bool:
    checks = {
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: (
            (isinstance(v, int) and not isinstance(v, bool))
            or (isinstance(v, float) and v.is_integer())
        ),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "array": lambda v: isinstance(v, list),
        "object": lambda v: isinstance(v, dict),
        "null": lambda v: v is None,
    }
    return expected not in checks or checks[expected](value)


def _matches(value: Any, prop: Any) -> bool:
    allowed = _schema_types(prop)
    return allowed is None or any(_type_ok(value, t) for t in allowed)


def _violations(value: Any, schema: Any, path: str = "$", depth: int = 0) -> list[str]:
    """Paths where ``value`` breaks ``schema`` (type, required, properties, items, enum,
    anyOf/oneOf). Keywords it does not know, such as ``$ref``, are not enforced."""
    if not isinstance(schema, dict) or depth > 20:
        return []
    if "$ref" in schema:
        return []
    options = (schema.get("anyOf") or []) + (schema.get("oneOf") or [])
    if options and isinstance(options, list):
        if not any(not _violations(value, o, path, depth + 1) for o in options):
            return [path]
    t = schema.get("type")
    allowed = {t} if isinstance(t, str) else set(t) if isinstance(t, list) else None
    if allowed and not any(_type_ok(value, x) for x in allowed if isinstance(x, str)):
        return [path]
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        return [path]
    bad: list[str] = []
    if isinstance(value, dict):
        req = schema.get("required")
        if isinstance(req, list):
            bad += [f"{path}.{k}" for k in req if isinstance(k, str) and k not in value]
        props = _dict(schema.get("properties"))
        for k, v in value.items():
            if k in props:
                bad += _violations(v, props[k], f"{path}.{k}", depth + 1)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, v in enumerate(value[:200]):
            bad += _violations(v, schema["items"], f"{path}[{i}]", depth + 1)
    return bad


class Prober:
    def __init__(self, client: _ProbeTransport, report: ProbeReport, timeout: float) -> None:
        self.c = client
        self.r = report
        self.timeout = timeout
        #: Request ids of deliberate bad calls; their error replies are the point.
        self.expected_errors: set[str] = set()

    def add(self, fid: str, severity: str, title: str, detail: str, **kw: Any) -> None:
        if any(f.id == fid for f in self.r.findings):
            return
        self.r.findings.append(Finding(fid, severity, title, detail, **kw))

    def call(
        self, method: str, params: Any = None, *, expect_error: bool = False, **kw: Any
    ) -> dict[str, Any] | None:
        self.r.calls += 1
        kw.setdefault("timeout", self.timeout)
        resp = self.c.request(method, params, **kw)
        if expect_error:
            self.expected_errors.add(str(self.c.last_rid))
        return resp

    def lost(self, what: str, request: Any) -> bool:
        """Record a hang or a crash; True when the server can no longer be probed."""
        if what == "initialize":
            time.sleep(0.5)  # let the process exit and the stderr reader catch up
        if not self.c.alive() and what == "initialize":
            tail = [ln for ln in self.c.stderr if ln.strip() and "[mcp-glassbox]" not in ln]
            text = "\n".join(tail[-8:])
            spawn_failed = any("trace saved: " in ln for ln in self.c.stderr)
            if spawn_failed and not tail:
                tail = [f"Could not start {' '.join(self.r.command)}"]
            if spawn_failed or _LAUNCH_FAILED.search(text):
                fid, sev, title = "launch_failed", "note", "Server could not be launched"
            elif _NEEDS_CONFIG.search(text):
                fid, sev, title = "startup_config", "note", "Server needs configuration"
            else:
                fid, sev, title = "startup_crash", "bug", "Server crashed on startup"
            self.add(
                fid,
                sev,
                title,
                (
                    " ".join(" ".join(tail[-4:]).split())
                    if fid == "launch_failed"
                    else next((ln for ln in reversed(tail) if _NEEDS_CONFIG.search(ln)), tail[-1])
                    if tail
                    else "The server exited before answering initialize."
                )[:300],
                response={"stderr_tail": tail[-8:]},
            )
            return True
        if not self.c.alive():
            self.add(
                "server_crashed",
                "bug",
                "Server exited during a call",
                f"The server process exited while answering {what}.",
                request=request,
                response={"stderr_tail": self.c.stderr[-5:]},
            )
            return True
        self.add(
            f"timeout_{len(self.r.findings)}",
            "bug",
            "Request never answered",
            f"No response to {what} within {self.timeout:.0f} s; a client would hang.",
            request=request,
        )
        return False

    # -- handshake ---------------------------------------------------------

    def handshake(self, startup_timeout: float) -> bool:
        params = {
            "protocolVersion": KNOWN_PROTOCOL_VERSIONS[-1],
            "capabilities": {"roots": {"listChanged": False}},
            "clientInfo": {"name": "mcp-glassbox-probe", "version": "1"},
        }
        resp = self.call("initialize", params, rid=0, timeout=startup_timeout)
        if resp is None:
            self.lost("initialize", params)
            return False
        if resp.get("_glassbox_id_type_changed"):
            self.add(
                "id_type_changed",
                "bug",
                "Response id has a different JSON type",
                f"Request id 0 came back as {resp.get('id')!r}; JSON-RPC requires the same value.",
            )
        if not isinstance(resp.get("result"), dict) and "error" not in resp:
            self.add(
                "initialize_shape",
                "bug",
                "initialize result is not an object",
                f"Got result {resp.get('result')!r}.",
                response=resp,
            )
            return False
        if "error" in resp:
            self.add(
                "initialize_error",
                "bug",
                "initialize failed",
                f"The server rejected initialize: {resp['error']}",
                request=params,
                response=resp,
            )
            return False
        result = _dict(resp.get("result"))
        info = _dict(result.get("serverInfo"))
        self.r.server = {
            "name": info.get("name"),
            "version": info.get("version"),
            "protocolVersion": result.get("protocolVersion"),
        }
        if resp.get("jsonrpc") != "2.0":
            self.add(
                "jsonrpc_field",
                "bug",
                'Response missing "jsonrpc": "2.0"',
                "Every JSON-RPC response must carry jsonrpc 2.0.",
                response=resp,
            )
        if not info.get("name"):
            self.add(
                "server_info",
                "bug",
                "initialize result has no serverInfo.name",
                "Clients use serverInfo to name the server; the spec requires it.",
                response=result,
            )
        if not isinstance(result.get("capabilities"), dict):
            self.add(
                "capabilities",
                "bug",
                "initialize result has no capabilities object",
                "The spec requires capabilities, even when empty.",
                response=result,
            )
        if result.get("protocolVersion") not in KNOWN_PROTOCOL_VERSIONS:
            self.add(
                "protocol_version",
                "bug",
                "Unknown protocolVersion",
                f"The server answered {result.get('protocolVersion')!r}.",
                response=result,
            )
        try:
            self.c.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except OSError:
            return False
        return True

    # -- JSON-RPC behaviour ------------------------------------------------

    def rpc_checks(self) -> None:
        resp = self.call("ping", rid="glassbox-string-id")
        if resp is None:
            if self.lost("ping", {"method": "ping"}):
                return
        elif resp.get("_glassbox_id_type_changed"):
            self.add(
                "string_id",
                "bug",
                "String request id echoed with a different type",
                f"Sent id 'glassbox-string-id', got {resp.get('id')!r}.",
                response=resp,
            )
        elif "error" in resp:
            self.add(
                "ping",
                "bug",
                "ping returned an error",
                "Every MCP server must answer ping with an empty result.",
                response=resp,
            )

        resp = self.call("glassbox/no_such_method", {}, expect_error=True)
        if resp is None:
            if self.lost("an unknown method", {"method": "glassbox/no_such_method"}):
                return
        elif "result" in resp:
            self.add(
                "unknown_method_ok",
                "bug",
                "Unknown method answered with success",
                "A method the server does not implement must return error -32601.",
                response=resp,
            )
        elif _dict(resp.get("error")).get("code") != -32601:
            self.add(
                "unknown_method_code",
                "bug",
                "Unknown method uses the wrong error code",
                f"Expected -32601 (Method not found), got {_dict(resp.get('error')).get('code')}.",
                response=resp,
            )

        try:
            self.c.send({"jsonrpc": "2.0", "method": "notifications/glassbox_unknown"})
        except OSError:
            return
        stray = self.c.drain(1.0)
        if stray:
            self.add(
                "notification_reply",
                "bug",
                "Server replied to a notification",
                "Notifications have no id and must never get a response.",
                response=stray[:3],
            )

    # -- tools ------------------------------------------------------------

    def tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(50):
            params = {"cursor": cursor} if cursor else {}
            resp = self.call("tools/list", params)
            if resp is None:
                self.lost("tools/list", params)
                return tools
            if "error" in resp:
                if not tools:
                    self.add(
                        "tools_list_error",
                        "note",
                        "tools/list returned an error",
                        f"{resp['error']}",
                        response=resp,
                    )
                return tools
            result = _dict(resp.get("result"))
            listed = result.get("tools")
            if not isinstance(listed, list):
                self.add(
                    "tools_list_shape",
                    "bug",
                    "tools/list result has no tools array",
                    f"Got {resp.get('result')!r}"[:300],
                    response=resp,
                )
                return tools
            tools += [t for t in listed if isinstance(t, dict)]
            cursor = result.get("nextCursor")
            if not cursor:
                break
        self.r.tools = len(tools)
        total_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))
        if total_bytes >= SCHEMA_BLOAT_BYTES or len(tools) >= SCHEMA_BLOAT_TOOLS:
            est_tokens = total_bytes // 4
            largest = sorted(
                (
                    (
                        len(json.dumps(t, ensure_ascii=False).encode("utf-8")),
                        str(t.get("name") or "?"),
                    )
                    for t in tools
                ),
                reverse=True,
            )[:3]
            top_desc = ", ".join(f"{n} (~{sz // 4:,} tok)" for sz, n in largest)
            self.add(
                "schema_token_bloat",
                "weak",
                "Tool catalog bloats LLM context",
                f"{len(tools)} tools consume {total_bytes:,} bytes (~{est_tokens:,} prompt tokens). "
                f"Largest: {top_desc}.",
            )
        for tool in tools:
            self._schema_checks(tool)
        return tools

    def _schema_checks(self, tool: dict[str, Any]) -> None:
        name = str(tool.get("name"))
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict):
            return
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        if (
            not isinstance(props, dict)
            or not isinstance(required, list)
            or not all(isinstance(r, str) for r in required)
        ):
            self.add(
                f"schema_shape_{name}",
                "bug",
                "inputSchema properties/required malformed",
                f"{name}: properties must be an object and required a list of strings.",
                tool=name,
            )
            return
        ghost = [r for r in required if r not in props]
        if ghost and schema.get("additionalProperties") is not True:
            self.add(
                f"schema_required_{name}",
                "bug",
                "Required argument not described",
                f"{name}: required {ghost} are not in properties, so the model cannot know their type.",
                tool=name,
            )
        defaulted = [
            r for r in required if isinstance(props.get(r), dict) and "default" in props[r]
        ]
        if defaulted:
            self.add(
                f"schema_required_default_{name}",
                "weak",
                "Required argument also has a default",
                f"{name}: {defaulted[:5]} are required yet declare a default, so clients and "
                "models are forced to send a value the server does not need.",
                tool=name,
            )
        vague = [k for k, v in props.items() if isinstance(v, dict) and not v]
        if vague:
            self.add(
                f"schema_untyped_{name}",
                "note",
                "Arguments without a schema",
                f"{name}: {vague[:5]} accept anything, so the model must guess the type.",
                tool=name,
            )

    def tool_calls(self, tools: list[dict[str, Any]]) -> None:
        resp = self.call(
            "tools/call", {"name": "glassbox_no_such_tool", "arguments": {}}, expect_error=True
        )
        if resp is None:
            if self.lost("a call to an unknown tool", {"name": "glassbox_no_such_tool"}):
                return
        elif "result" in resp and not _dict(resp["result"]).get("isError"):
            self.add(
                "unknown_tool_ok",
                "bug",
                "Unknown tool answered with success",
                "Calling a tool that does not exist must fail (error -32602 or isError).",
                response=resp,
            )

        for tool in tools:
            if not self.c.alive():
                return
            name = str(tool.get("name"))
            schema = _dict(tool.get("inputSchema"))
            props = _dict(schema.get("properties"))
            raw_required = schema.get("required", [])
            if not isinstance(raw_required, list) or not all(
                isinstance(r, str) for r in raw_required
            ):
                continue  # reported by _schema_checks; any call would be guesswork
            required: list[str] = raw_required
            ann = _dict(tool.get("annotations"))
            read_only = ann.get("readOnlyHint") is True
            # A required argument with a default is reported by _schema_checks;
            # a server that then fills it in is behaving as its schema implies.
            strict = [
                r
                for r in required
                if not (isinstance(props.get(r), dict) and "default" in props[r])
            ]
            if strict:
                self._bad_call(name, {}, strict, "missing")
                typed = {r: v for r in required if (v := _wrong_value(props.get(r))) is not None}
                # Every required argument must be present, or the server may
                # rightly complain about the missing one instead.
                if read_only and typed and len(typed) == len(required):
                    self._bad_call(name, typed, list(typed), "wrong_type")
            elif read_only:
                self._good_call(tool)

    def _bad_call(self, name: str, args: dict[str, Any], about: list[str], kind: str) -> None:
        params = {"name": name, "arguments": args}
        resp = self.call("tools/call", params, expect_error=True)
        what = "missing required arguments" if kind == "missing" else "wrong-typed arguments"
        if resp is None:
            self.lost(f"{name} with {what}", params)
            return
        if "error" in resp:
            message = str(_dict(resp["error"]).get("message") or "")
            if not any(a in message for a in about):
                self.add(
                    f"{kind}_vague_{name}",
                    "weak",
                    "Validation error does not name the argument",
                    f"{name} with {what}: {message[:160]!r} never mentions {about[:3]}.",
                    tool=name,
                    request=params,
                    response=resp,
                )
            return
        if not self._result_ok(name, resp, params):
            return
        result = _dict(resp.get("result"))
        text = _text_of(result)
        if not result.get("isError") and _ERROR_TEXT.search(text):
            self.add(
                f"error_as_success_{name}",
                "bug",
                "Failure reported as success",
                f"{name} returned isError=false, but the text is a failure: {text[:160]!r}. "
                "Clients and models treat this as a result, and the call was never validated "
                f"({what} reached the backend).",
                tool=name,
                request=params,
                response=result,
            )
        elif not result.get("isError"):
            self.add(
                f"{kind}_accepted_{name}",
                "bug",
                f"Tool accepted {what}",
                f"{name} returned success for {args}; it should report which argument is wrong. "
                f"Reply: {text[:160]!r}",
                tool=name,
                request=params,
                response=result,
            )
        elif _GENERIC_ERROR.search(text) or not any(a in text for a in about):
            self.add(
                f"{kind}_vague_{name}",
                "weak",
                "Error hides what was wrong",
                f"{name} with {what} said {text[:160]!r}, which never names {about[:3]}, "
                "so the model cannot correct the call.",
                tool=name,
                request=params,
                response=result,
            )

    def _result_ok(self, name: str, resp: dict[str, Any], params: Any) -> bool:
        """A tools/call success must be an object whose content is a list."""
        result = resp.get("result")
        if isinstance(result, dict) and isinstance(result.get("content", []), list):
            return True
        self.add(
            f"result_shape_{name}",
            "bug",
            "Malformed tool result",
            f"{name}: a tools/call result must be an object with a content list; "
            f"got {json.dumps(result, default=str)[:160]}.",
            tool=name,
            request=params,
            response=resp,
        )
        return False

    def _good_call(self, tool: dict[str, Any]) -> None:
        name = str(tool.get("name"))
        params = {"name": name, "arguments": {}}
        resp = self.call("tools/call", params)
        if resp is None:
            self.lost(f"{name} with no arguments", params)
            return
        if "error" in resp or not self._result_ok(name, resp, params):
            return
        result = resp["result"]
        text = _text_of(result)
        if not result.get("isError") and _ERROR_TEXT.search(text):
            self.add(
                f"error_as_success_{name}",
                "bug",
                "Failure reported as success",
                f"{name} returned isError=false, but the text is a failure: {text[:160]!r}.",
                tool=name,
                request=params,
                response=result,
            )
            return
        if "content" not in result and "structuredContent" not in result:
            self.add(
                f"no_content_{name}",
                "bug",
                "Result has no content",
                f"{name}: a tool result needs content (or structuredContent).",
                tool=name,
                response=result,
            )
        out = tool.get("outputSchema")
        if not isinstance(out, dict) or result.get("isError"):
            return
        sc = result.get("structuredContent")
        if not isinstance(sc, dict):
            self.add(
                f"structured_missing_{name}",
                "bug",
                "outputSchema declared but no structuredContent",
                f"{name} declares an outputSchema, so the spec requires structuredContent.",
                tool=name,
                response=result,
            )
            return
        bad = _violations(sc, out)
        if bad:
            self.add(
                f"structured_mismatch_{name}",
                "bug",
                "structuredContent does not match outputSchema",
                f"{name}: {len(bad)} violation(s) at {bad[:5]}.",
                tool=name,
                response=sc,
            )


def run_probe(
    command: list[str],
    *,
    trace_dir: Path | str | None = None,
    timeout: float = 30.0,
    startup_timeout: float = 120.0,
) -> ProbeReport:
    """Probe a stdio server under ``wrap`` and attach the findings to its session."""
    root = Path(trace_dir) if trace_dir else default_home_dir()
    report = ProbeReport(command=list(command))
    env = {**os.environ, "MCP_GLASSBOX_PROMPT": "mcp-glassbox probe: " + " ".join(command)}
    argv = [sys.executable, "-m", "mcp_glassbox.cli", "--trace-dir", str(root), "wrap", "--"]
    client = _Client(argv + list(command), env)
    prober = Prober(client, report, timeout)
    try:
        if prober.handshake(startup_timeout) and client.alive():
            prober.rpc_checks()
            tools = prober.tools()
            prober.tool_calls(tools)
    finally:
        client.close()
    if client.non_json:
        report.findings.insert(
            0,
            Finding(
                "stdout_pollution",
                "bug",
                "Non-JSON text on stdout",
                "stdout is the protocol channel; logs must go to stderr. First line: "
                f"{client.non_json[0]!r}",
            ),
        )
    _attach(report, client.stderr, root, prober.expected_errors)
    return report


def run_probe_http(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    trace_dir: Path | str | None = None,
    timeout: float = 30.0,
    startup_timeout: float = 120.0,
) -> ProbeReport:
    """Probe a Streamable-HTTP MCP server through ``proxy-http`` and attach findings."""
    root = Path(trace_dir) if trace_dir else default_home_dir()
    report = ProbeReport(command=["--url", url])
    client = _HttpClient(url, trace_dir=root, headers=headers)
    prober = Prober(client, report, timeout)
    try:
        if prober.handshake(startup_timeout) and client.alive():
            prober.rpc_checks()
            tools = prober.tools()
            prober.tool_calls(tools)
    finally:
        client.close()
    _attach_session(report, client.jsonl_path, root, prober.expected_errors)
    return report


def _attach(report: ProbeReport, stderr: list[str], root: Path, expected: set[str]) -> None:
    marks = ("trace ready: ", "trace saved: ")
    uri = next((ln.split(m, 1)[1] for ln in stderr for m in marks if m in ln), "")
    if not uri:
        return
    parsed = urlparse(uri.strip())
    html = Path(url2pathname(parsed.path)) if parsed.scheme == "file" else Path(uri.strip())
    _attach_session(report, html.with_suffix(".jsonl"), root, expected)


def _attach_session(report: ProbeReport, jsonl: Path, root: Path, expected: set[str]) -> None:
    if not jsonl.is_file():
        return
    before = load_session_jsonl(jsonl)
    with open(jsonl, "a", encoding="utf-8") as fh:
        for f in report.findings:
            fh.write(
                json.dumps({"event": "preflight_check", "data": f.to_check().to_dict()}) + "\n"
            )
        # Deliberate bad calls are meant to fail; keep the evidence but not as
        # step failures, so `check` gates on findings rather than on the probe itself.
        for step in before.steps:
            if step.request_id in expected and step.status in ("error", "warning", "refusal"):
                step.status = "info"
                step.summary = f"Expected rejection (probe). {step.summary}"
                fh.write(json.dumps({"event": "step", "data": step.to_dict()}) + "\n")
    session = load_session_jsonl(jsonl)
    html_path, _ = write_session_report(session, root)
    report.session_jsonl = str(jsonl)
    report.session_html = str(html_path)


def format_report(report: ProbeReport) -> str:
    s = report.server
    lines = [
        f"{s.get('name') or '?'} {s.get('version') or ''} (MCP {s.get('protocolVersion') or '?'}): "
        f"{report.tools} tool(s), {report.calls} probe call(s)",
    ]
    order = {sev: i for i, sev in enumerate(SEVERITIES)}
    for f in sorted(report.findings, key=lambda f: order.get(f.severity, 9)):
        where = f"[{f.tool}] " if f.tool else ""
        lines.append(f"  {f.severity.upper():4} {where}{f.title}: {f.detail}")
    if not report.findings:
        lines.append("  no findings")
    summary = ", ".join(f"{report.count(s)} {s}" for s in SEVERITIES)
    lines.append(f"Summary: {summary}")
    if report.session_html:
        lines.append(f"Report: {Path(report.session_html).resolve().as_uri()}")
    return "\n".join(lines)
