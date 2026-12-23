"""Transparent HTTP / Streamable-HTTP MCP proxy for web-hosted MCP servers.

Forwards requests to an upstream HTTP MCP server (supporting both JSON and
``text/event-stream`` SSE responses), extracts the same handshake/check/tool
mechanics, and writes the interactive HTML trace report automatically.

Bytes are always forwarded before anything is recorded: SSE streams are relayed
chunk by chunk as they arrive, and every recording call is guarded so a
recording bug can never break the proxied traffic. Credential header values
(``Authorization``, ``Cookie``, API keys) are never written to the trace.
"""

from __future__ import annotations

import http.client
import json
import socket
import socketserver
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from mcp_glassbox.extract import (
    extract_initialize,
    extract_server_discover,
    extract_tool_call,
    extract_tools_list,
)
from mcp_glassbox.probes import run_preflight_probes
from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import TraceStep, new_id, summarize_payload, utc_now_iso
from mcp_glassbox.textutil import StopSignals
from mcp_glassbox.wire import WireLog, wire_path_for

UPSTREAM_TIMEOUT_S = 120.0
_STREAM_CHUNK = 65536
_MAX_SSE_BUFFER = 16 * 1024 * 1024

# Never forwarded verbatim between hops (RFC 9110 §7.6.1) or recomputed by us.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-connection",
    "transfer-encoding",
    "te",
    "trailer",
    "upgrade",
    "content-length",
    "host",
}
_SENSITIVE_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api-key",
}


def _extract_jsonrpc_from_response(content_type: str, body: bytes) -> list[dict[str, Any]]:
    if "text/event-stream" in content_type.lower():
        parser = _SSEParser()
        return parser.feed(body) + parser.close()
    return _parse_json_messages(body)


def _parse_json_messages(body: bytes) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError):
        return []
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [m for m in parsed if isinstance(m, dict)]
    return []


class _SSEParser:
    """Incremental ``text/event-stream`` parser yielding JSON-RPC messages."""

    def __init__(self) -> None:
        self._buf = b""
        self._data: list[bytes] = []

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        self._buf += chunk
        out: list[dict[str, Any]] = []
        while True:
            idx = self._buf.find(b"\n")
            if idx < 0:
                break
            line = self._buf[:idx].rstrip(b"\r")
            self._buf = self._buf[idx + 1 :]
            if not line:
                out.extend(self._dispatch())
            elif line.startswith(b"data:"):
                value = line[5:]
                self._data.append(value[1:] if value.startswith(b" ") else value)
        if len(self._buf) > _MAX_SSE_BUFFER:  # runaway line; recording only, drop it
            self._buf = b""
        return out

    def close(self) -> list[dict[str, Any]]:
        if self._buf:
            self.feed(b"\n")
        return self._dispatch()

    def _dispatch(self) -> list[dict[str, Any]]:
        if not self._data:
            return []
        raw = b"\n".join(self._data)
        self._data = []
        return _parse_json_messages(raw)


def _redact_credential(value: str) -> str:
    scheme, _, cred = value.strip().partition(" ")
    if cred.strip():
        return f"{scheme} <redacted, {len(cred.strip())} chars>"
    return f"<redacted, {len(value.strip())} chars>"


def _has_id(msg: dict[str, Any]) -> bool:
    return msg.get("id") is not None


def _join_upstream_path(upstream_path: str, req_path: str) -> str:
    """Combine upstream base path and client request path without duplicating shared suffixes.

    If ``--upstream`` is ``https://example.com/mcp`` (``upstream_path='/mcp'``),
    both ``POST /`` and ``POST /mcp`` forward to ``/mcp`` instead of ``/mcp/mcp``.
    """
    base = upstream_path.rstrip("/")
    if not base:
        return req_path or "/"
    path_only, sep, query = req_path.partition("?")
    suffix = f"?{query}" if sep else ""
    if path_only in ("", "/"):
        return f"{base}{suffix}"
    if path_only == base or path_only.startswith(f"{base}/"):
        return f"{path_only}{suffix}"
    return f"{base}{path_only}{suffix}"


@dataclass
class _Pending:
    step: TraceStep
    params: dict[str, Any]
    started_perf: float
    progress_token: str | None = None
    progress: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Exchange:
    """One HTTP request/response pair passing through the proxy."""

    http_method: str
    path: str
    session_key: str
    routing: dict[str, Any]
    auth_note: str | None
    started_perf: float = field(default_factory=time.perf_counter)
    request_ids: list[str] = field(default_factory=list)
    client_notifications: list[dict[str, Any]] = field(default_factory=list)
    client_responses: list[dict[str, Any]] = field(default_factory=list)
    status_code: int = 0
    sse_events: int = 0


class _HttpTraceState:
    """Correlates JSON-RPC traffic across HTTP exchanges and records trace steps."""

    def __init__(self, recorder: TraceRecorder) -> None:
        self.recorder = recorder
        self.wire = WireLog(wire_path_for(recorder.jsonl_path))
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], _Pending] = {}
        self._server_pending: dict[tuple[str, str], tuple[TraceStep, float]] = {}

    # -- client → server -------------------------------------------------

    def register_client_messages(self, msgs: list[dict[str, Any]], ex: _Exchange) -> None:
        """In-memory only (no I/O), so it is safe to run before forwarding."""
        for msg in msgs:
            method = msg.get("method")
            if isinstance(method, str):
                if not _has_id(msg):
                    ex.client_notifications.append(msg)
                    continue
                raw_params = msg.get("params")
                params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
                tool_name = (
                    str(params["name"]) if method == "tools/call" and params.get("name") else None
                )
                rid = str(msg["id"])
                step = TraceStep(
                    step_id=new_id("step"),
                    seq=self.recorder.next_seq(),
                    phase="handshake" if method == "initialize" else "execution",
                    kind="tool_call" if method == "tools/call" else "rpc_request",
                    lane="server",
                    title=f"{tool_name}()" if tool_name else method,
                    started_at=utc_now_iso(),
                    method=method,
                    tool_name=tool_name,
                    request_id=rid,
                    arguments=summarize_payload(params),
                    wire_request=summarize_payload(msg, max_depth=4, max_list=10, max_str=220),
                )
                meta = params.get("_meta")
                token = meta.get("progressToken") if isinstance(meta, dict) else None
                with self._lock:
                    self._pending[(ex.session_key, rid)] = _Pending(
                        step=step,
                        params=params,
                        started_perf=time.perf_counter(),
                        progress_token=None if token is None else str(token),
                    )
                ex.request_ids.append(rid)
            elif _has_id(msg) and ("result" in msg or "error" in msg):
                ex.client_responses.append(msg)

    def _record_client_notification(self, msg: dict[str, Any], ex: _Exchange) -> None:
        method = str(msg.get("method"))
        raw_params = msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        status = "ok"
        summary = f"Client notification: {method}"
        tool_name = None
        if method == "notifications/cancelled":
            rid = str(params.get("requestId"))
            with self._lock:
                req = self._pending.pop((ex.session_key, rid), None)
            what = (req.step.title if req else None) or rid
            tool_name = req.step.tool_name if req else None
            reason = params.get("reason")
            summary = f"Client cancelled {what}" + (f": {reason}" if reason else ".")
            status = "warning"
        step = TraceStep(
            step_id=new_id("step"),
            seq=self.recorder.next_seq(),
            phase="handshake" if "initialized" in method else "execution",
            kind="notification",
            lane="client",
            title=method,
            summary=summary,
            method=method,
            tool_name=tool_name,
            arguments=summarize_payload(params),
            status=status,
            reasoning=[f"Client sent JSON-RPC notification `{method}` (HTTP {ex.status_code})."],
            routing=dict(ex.routing),
        )
        self.recorder.add_step(step)

    def _record_client_response(self, msg: dict[str, Any], ex: _Exchange) -> None:
        rid = str(msg.get("id"))
        with self._lock:
            entry = self._server_pending.pop((ex.session_key, rid), None)
        if entry is None:
            return
        step, started = entry
        dur = round((time.perf_counter() - started) * 1000.0, 2)
        step.ended_at = utc_now_iso()
        step.duration_ms = dur
        step.timing.total_ms = dur
        err = msg.get("error")
        if isinstance(err, dict):
            step.status = "error"
            step.error = json.dumps(err, default=str)
            step.summary = f"Client answered {step.method} with error: {err.get('message', err)}"
        else:
            step.status = "ok"
            step.summary = f"Client answered {step.method} ({dur:.0f} ms)"
            res = msg.get("result")
            step.result_summary = summarize_payload(
                res if isinstance(res, dict) else {"value": res}
            )
        step.wire_response = summarize_payload(msg, max_depth=4, max_list=10, max_str=220)
        self.recorder.commit_step(step)

    # -- server → client -------------------------------------------------

    def on_server_message(self, msg: dict[str, Any], ex: _Exchange) -> None:
        self._guard(self.wire.write, "s2c", msg)
        method = msg.get("method")
        if isinstance(method, str):
            raw_params = msg.get("params")
            params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
            if _has_id(msg):
                self._record_server_request(method, params, msg, ex)
            else:
                self._record_server_notification(method, params, ex)
            return
        if _has_id(msg) and ("result" in msg or "error" in msg):
            with self._lock:
                pending = self._pending.pop((ex.session_key, str(msg["id"])), None)
            if pending is not None:
                self._complete(pending, msg, ex)

    def _record_server_request(
        self, method: str, params: dict[str, Any], msg: dict[str, Any], ex: _Exchange
    ) -> None:
        rid = str(msg["id"])
        step = TraceStep(
            step_id=new_id("step"),
            seq=self.recorder.next_seq(),
            phase="execution",
            kind="server_request",
            lane="server",
            title=method,
            summary=f"Server request: {method} (awaiting client)",
            status="running",
            method=method,
            request_id=rid,
            arguments=summarize_payload(params),
            wire_request=summarize_payload(msg, max_depth=4, max_list=10, max_str=220),
            reasoning=[f"Server sent JSON-RPC request `{method}` to the client."],
            routing=dict(ex.routing),
        )
        with self._lock:
            self._server_pending[(ex.session_key, rid)] = (step, time.perf_counter())
        self.recorder.add_step(step)

    def _record_server_notification(
        self, method: str, params: dict[str, Any], ex: _Exchange
    ) -> None:
        if method == "notifications/progress":
            token = str(params.get("progressToken"))
            with self._lock:
                owner = next(
                    (
                        p
                        for (sess, _), p in self._pending.items()
                        if sess == ex.session_key and p.progress_token == token
                    ),
                    None,
                )
                if owner is not None:
                    owner.progress.append(
                        {k: params[k] for k in ("progress", "total", "message") if k in params}
                    )
                    return
        status = "ok"
        summary = f"Server notification: {method}"
        if method == "notifications/message":
            level = str(params.get("level", "info"))
            data = params.get("data")
            text = data if isinstance(data, str) else json.dumps(data, default=str)
            summary = f"Server log [{level}]: {text[:160]}"
            if level in ("warning", "error", "critical", "alert", "emergency"):
                status = "warning"
        elif method.endswith("/list_changed"):
            summary = f"Server says its {method.split('/')[1]} list changed; clients re-list."
        elif method == "notifications/resources/updated":
            summary = f"Resource updated: {params.get('uri')}"
        self.recorder.add_step(
            TraceStep(
                step_id=new_id("step"),
                seq=self.recorder.next_seq(),
                phase="execution",
                kind="notification",
                lane="server",
                title=method,
                summary=summary,
                method=method,
                arguments=summarize_payload(params),
                status=status,
                reasoning=[f"Server sent JSON-RPC notification `{method}`."],
                routing=dict(ex.routing),
            )
        )

    # -- completion ------------------------------------------------------

    def _finish_step(self, pending: _Pending, ex: _Exchange) -> TraceStep:
        step = pending.step
        dur = round((time.perf_counter() - pending.started_perf) * 1000.0, 2)
        step.ended_at = utc_now_iso()
        step.duration_ms = dur
        step.timing.total_ms = dur
        step.routing.update(ex.routing)
        if ex.auth_note:
            step.routing["authorization"] = ex.auth_note
        return step

    def _complete(self, pending: _Pending, msg: dict[str, Any], ex: _Exchange) -> None:
        step = self._finish_step(pending, ex)
        method = step.method or ""
        params = pending.params
        step.wire_response = summarize_payload(msg, max_depth=4, max_list=10, max_str=220)
        raw_res = msg.get("result")
        raw_err = msg.get("error")
        rpc_res: dict[str, Any] | None = raw_res if isinstance(raw_res, dict) else None
        rpc_err: dict[str, Any] | None = raw_err if isinstance(raw_err, dict) else None
        if method == "initialize":
            extract_initialize(self.recorder.session, step, params, rpc_res, rpc_err)
        elif method == "server/discover":
            extract_server_discover(self.recorder.session, step, params, rpc_res, rpc_err)
        elif method == "tools/list":
            extract_tools_list(self.recorder.session, step, rpc_res, params)
        elif method == "tools/call":
            t_args = params.get("arguments")
            extract_tool_call(
                self.recorder.session,
                step,
                t_args if isinstance(t_args, dict) else {},
                rpc_res,
                rpc_err,
            )
        elif rpc_err is not None:
            step.status = "error"
            step.error = json.dumps(rpc_err, default=str)
            step.summary = f"{method} error: {rpc_err.get('message', rpc_err)}"
        else:
            step.summary = f"HTTP {ex.status_code or 200} {method} ({step.duration_ms:.1f} ms)"
            step.result_summary = summarize_payload(rpc_res or {})
        if pending.progress:
            last = pending.progress[-1]
            frac = (
                f"{last.get('progress')}/{last['total']}"
                if "total" in last
                else str(last.get("progress"))
            )
            note = f"{len(pending.progress)} progress update(s), last {frac}"
            if last.get("message"):
                note += f": {last['message']}"
            step.reasoning.append(note + ".")
            step.routing["progress"] = pending.progress[-20:]
        self.recorder.add_step(step)

    def finish_exchange(
        self,
        ex: _Exchange,
        resp_headers: list[tuple[str, str]],
        transport_error: str | None,
    ) -> None:
        lower = {k.lower(): v for k, v in resp_headers}
        if lower.get("mcp-session-id"):
            ex.routing["mcp_session_id_response"] = lower["mcp-session-id"]
        ex.routing["http_status"] = ex.status_code
        if ex.sse_events:
            ex.routing["sse_events"] = ex.sse_events

        for note in ex.client_notifications:
            self._guard(self._record_client_notification, note, ex)
        for resp in ex.client_responses:
            self._guard(self._record_client_response, resp, ex)

        with self._lock:
            leftovers = [
                p for rid in ex.request_ids if (p := self._pending.pop((ex.session_key, rid), None))
            ]

        if ex.status_code in (401, 403) and not transport_error:
            self._record_auth_failure(ex, lower.get("www-authenticate"), leftovers)
            return
        for pending in leftovers:
            step = self._finish_step(pending, ex)
            if transport_error:
                step.status = "error"
                step.error = transport_error
                step.summary = f"HTTP upstream error: {transport_error}"
            elif ex.status_code >= 400:
                step.status = "error"
                step.error = f"HTTP {ex.status_code}"
                step.summary = f"HTTP {ex.status_code} for {step.method} (no JSON-RPC response)"
            else:
                step.status = "warning"
                step.summary = (
                    f"HTTP {ex.status_code} for {step.method} but no matching JSON-RPC response"
                )
            self.recorder.add_step(step)

        if ex.http_method == "DELETE":
            self.recorder.add_step(
                TraceStep(
                    step_id=new_id("step"),
                    seq=self.recorder.next_seq(),
                    phase="execution",
                    kind="notification",
                    lane="client",
                    title="Session terminated",
                    summary=f"Client DELETE {ex.path} → HTTP {ex.status_code}",
                    status="ok" if ex.status_code < 400 else "warning",
                    routing=dict(ex.routing),
                )
            )

    def _record_auth_failure(
        self, ex: _Exchange, www_auth: str | None, leftovers: list[_Pending]
    ) -> None:
        reason = "Unauthorized" if ex.status_code == 401 else "Forbidden"
        summary = f"HTTP {ex.status_code} {reason}"
        summary += f"; WWW-Authenticate: {www_auth}" if www_auth else "; no WWW-Authenticate header"
        reasoning = [
            f"Request carried Authorization: {ex.auth_note}."
            if ex.auth_note
            else "Request had no Authorization header."
        ]
        if ex.status_code == 401:
            reasoning.append(
                "The server wants (re-)authentication; MCP clients should follow the "
                "WWW-Authenticate resource_metadata to discover the authorization server."
            )
        steps: list[TraceStep] = [self._finish_step(p, ex) for p in leftovers]
        if not steps:
            steps.append(
                TraceStep(
                    step_id=new_id("step"),
                    seq=self.recorder.next_seq(),
                    phase="handshake",
                    kind="check",
                    lane="server",
                    title=f"{ex.http_method} {ex.path}",
                    started_at=utc_now_iso(),
                    ended_at=utc_now_iso(),
                    routing=dict(ex.routing),
                )
            )
        for step in steps:
            step.status = "error"
            step.error = summary
            step.summary = f"{step.title}: {summary}"
            step.reasoning.extend(reasoning)
            if www_auth:
                step.routing["www_authenticate"] = www_auth
            if ex.auth_note:
                step.routing["authorization"] = ex.auth_note
            self.recorder.add_step(step)

    @staticmethod
    def _guard(fn: Any, *args: Any) -> None:
        try:
            fn(*args)
        except Exception as exc:  # a recording bug must never break traffic
            print(f"[mcp-glassbox] recording error: {type(exc).__name__}: {exc}", file=sys.stderr)


class GlassboxHTTPProxy(ThreadingHTTPServer):
    """Reverse proxy server; ``serve_forever()`` it, then ``server_close()``."""

    daemon_threads = True

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse DNS lookup (socket.getfqdn) that
        # can stall for many seconds on some hosts; the proxy never uses the name.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return  # a client hanging up is routine, not a proxy bug
        super().handle_error(request, client_address)

    def __init__(self, address: tuple[str, int], upstream: str, recorder: TraceRecorder) -> None:
        self.upstream_base = upstream.rstrip("/")
        parts = urlsplit(self.upstream_base)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"Upstream must be an http(s) URL, got {upstream!r}")
        self.upstream_scheme = parts.scheme
        self.upstream_host = parts.hostname
        self.upstream_port = parts.port or (443 if parts.scheme == "https" else 80)
        self.upstream_netloc = parts.netloc
        self.upstream_path = parts.path
        self.recorder = recorder
        self.state = _HttpTraceState(recorder)
        super().__init__(address, _ProxyHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host!s}:{port}"

    def new_upstream_connection(self) -> http.client.HTTPConnection:
        if self.upstream_scheme == "https":
            return http.client.HTTPSConnection(
                self.upstream_host, self.upstream_port, timeout=UPSTREAM_TIMEOUT_S
            )
        return http.client.HTTPConnection(
            self.upstream_host, self.upstream_port, timeout=UPSTREAM_TIMEOUT_S
        )


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover
        pass

    @property
    def proxy(self) -> GlassboxHTTPProxy:
        return cast(GlassboxHTTPProxy, self.server)

    def _read_body(self) -> bytes:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            parts: list[bytes] = []
            while True:
                size_line = self.rfile.readline()
                size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass
                    break
                parts.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(parts)
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _new_exchange(self) -> _Exchange:
        routing: dict[str, Any] = {"http_method": self.command, "path": self.path}
        session_id = self.headers.get("Mcp-Session-Id")
        if session_id:
            routing["mcp_session_id"] = session_id
        proto = self.headers.get("MCP-Protocol-Version")
        if proto:
            routing["mcp_protocol_version"] = proto
        auth = self.headers.get("Authorization")
        return _Exchange(
            http_method=self.command,
            path=self.path,
            session_key=session_id or "",
            routing=routing,
            auth_note=_redact_credential(auth) if auth else None,
        )

    def _upstream_headers(self) -> dict[str, str]:
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in _HOP_BY_HOP and k.lower() != "accept-encoding"
        }
        # Uncompressed so SSE events can be relayed and parsed as they arrive.
        headers["Accept-Encoding"] = "identity"
        headers["Host"] = self.proxy.upstream_netloc
        return headers

    def _send_head(self, status: int, headers: list[tuple[str, str]]) -> None:
        self.send_response_only(status)
        for k, v in headers:
            if k.lower() not in _HOP_BY_HOP:
                self.send_header(k, v)

    def _forward(self) -> None:
        proxy = self.proxy
        state = proxy.state
        req_body = self._read_body()
        ex = self._new_exchange()
        client_msgs: list[dict[str, Any]] = []
        try:
            client_msgs = _parse_json_messages(req_body) if req_body else []
            state.register_client_messages(client_msgs, ex)
        except Exception:
            pass

        conn = proxy.new_upstream_connection()
        sock: socket.socket | None = None
        try:
            send_body = req_body if (req_body or self.command in ("POST", "PUT", "PATCH")) else None
            try:
                conn.request(
                    self.command,
                    _join_upstream_path(proxy.upstream_path, self.path),
                    body=send_body,
                    headers=self._upstream_headers(),
                )
                sock = conn.sock
                for msg in client_msgs:
                    state._guard(state.wire.write, "c2s", msg)
                resp = conn.getresponse()
            except Exception as exc:
                self._bad_gateway(ex, f"{type(exc).__name__}: {exc}")
                return

            ex.status_code = resp.status
            resp_headers = resp.getheaders()
            content_type = resp.getheader("Content-Type", "") or ""
            if "text/event-stream" in content_type.lower():
                if sock is not None:
                    # SSE streams (notably the GET stream) may idle indefinitely.
                    sock.settimeout(None)
                self._relay_stream(resp, resp_headers, ex)
            else:
                self._relay_body(resp, resp_headers, ex)
        finally:
            conn.close()

    def _bad_gateway(self, ex: _Exchange, error: str) -> None:
        body = json.dumps({"error": error}).encode("utf-8")
        ex.status_code = 502
        try:
            self.send_response_only(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            self.close_connection = True
        _HttpTraceState._guard(self.proxy.state.finish_exchange, ex, [], error)

    def _relay_body(
        self,
        resp: http.client.HTTPResponse,
        resp_headers: list[tuple[str, str]],
        ex: _Exchange,
    ) -> None:
        try:
            body = resp.read()
        except Exception as exc:
            self._bad_gateway(ex, f"{type(exc).__name__}: {exc}")
            return
        try:
            self._send_head(resp.status, resp_headers)
            if resp.status >= 200 and resp.status not in (204, 304):
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body and self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            self.close_connection = True

        state = self.proxy.state
        try:
            for msg in _parse_json_messages(body) if body else []:
                state._guard(state.on_server_message, msg, ex)
        except Exception:
            pass
        state._guard(state.finish_exchange, ex, resp_headers, None)

    def _relay_stream(
        self,
        resp: http.client.HTTPResponse,
        resp_headers: list[tuple[str, str]],
        ex: _Exchange,
    ) -> None:
        state = self.proxy.state
        parser = _SSEParser()
        client_gone = False
        upstream_error: str | None = None
        try:
            self._send_head(resp.status, resp_headers)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
        except OSError:
            self.close_connection = True
            return

        while True:
            try:
                chunk = resp.read1(_STREAM_CHUNK)
            except Exception as exc:
                upstream_error = f"{type(exc).__name__}: {exc}"
                break
            if not chunk:
                break
            try:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            except OSError:
                client_gone = True
                break
            try:
                for msg in parser.feed(chunk):
                    ex.sse_events += 1
                    state._guard(state.on_server_message, msg, ex)
            except Exception:
                pass

        if client_gone or upstream_error:
            # Close without the terminating chunk so the client sees a truncated stream.
            self.close_connection = True
        else:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                self.close_connection = True
        try:
            for msg in parser.close():
                ex.sse_events += 1
                state._guard(state.on_server_message, msg, ex)
        except Exception:
            pass
        state._guard(state.finish_exchange, ex, resp_headers, upstream_error)

    def do_POST(self) -> None:  # noqa: N802
        self._forward()

    def do_GET(self) -> None:  # noqa: N802
        self._forward()

    def do_DELETE(self) -> None:  # noqa: N802
        self._forward()

    def do_PUT(self) -> None:  # noqa: N802
        self._forward()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._forward()


def create_http_proxy(
    upstream: str,
    *,
    host: str = "127.0.0.1",
    port: int = 8002,
    trace_dir: Path | str | None = None,
    recorder: TraceRecorder | None = None,
    preflight: bool = True,
) -> GlassboxHTTPProxy:
    """Bind (but do not start) the tracing reverse proxy. ``port=0`` picks a free port."""
    upstream_base = upstream.rstrip("/")
    if recorder is None:
        recorder = TraceRecorder(
            server_name=f"HTTP MCP ({upstream_base})",
            transport="http",
            command=[upstream_base],
            trace_dir=trace_dir,
            auto_render=True,
        )
    if preflight:
        run_preflight_probes(recorder, uxarray="uxarray" in upstream_base.lower())
    httpd = GlassboxHTTPProxy((host, port), upstream_base, recorder)
    recorder.check(
        "http_proxy_ready",
        "transport",
        "HTTP MCP Proxy Ready",
        "pass",
        f"Listening on {httpd.url} → {upstream_base}",
        evidence={"listen": httpd.url, "upstream": upstream_base},
    )
    return httpd


def run_http_proxy(
    upstream: str,
    *,
    host: str = "127.0.0.1",
    port: int = 8002,
    trace_dir: Path | str | None = None,
) -> int:
    """Start an HTTP reverse proxy that traces Streamable-HTTP MCP traffic."""
    stop = StopSignals()
    try:
        httpd = create_http_proxy(upstream, host=host, port=port, trace_dir=trace_dir)
    except BaseException:
        stop.restore()
        raise
    recorder = httpd.recorder
    print(
        f"[mcp-glassbox] HTTP proxy listening on {httpd.url} → {httpd.upstream_base}",
        file=sys.stderr,
    )
    print(
        f"[mcp-glassbox] Live HTML trace: {recorder.html_path.resolve().as_uri()}",
        file=sys.stderr,
    )
    try:
        stop.arm()
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.state.wire.close()
        recorder.finalize()
        stop.restore()
    return 0
