"""End-to-end tests for the Streamable-HTTP tracing reverse proxy."""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mcp_glassbox.proxy_http import _SSEParser, create_http_proxy
from mcp_glassbox.recorder import TraceRecorder

UpstreamFn = Callable[[BaseHTTPRequestHandler, bytes], None]


@contextmanager
def _serve(server: ThreadingHTTPServer) -> Iterator[ThreadingHTTPServer]:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _upstream(fn: UpstreamFn) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            fn(self, self.rfile.read(length) if length else b"")

        do_POST = _handle  # noqa: N815
        do_GET = _handle  # noqa: N815
        do_DELETE = _handle  # noqa: N815

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    return server


@contextmanager
def _proxied(
    tmp_path: Path, fn: UpstreamFn
) -> Iterator[tuple[http.client.HTTPConnection, TraceRecorder]]:
    upstream = _upstream(fn)
    with _serve(upstream):
        recorder = TraceRecorder(
            server_name="test", transport="http", trace_dir=tmp_path, auto_render=False
        )
        port = upstream.server_address[1]
        proxy = create_http_proxy(
            f"http://127.0.0.1:{port}/", port=0, recorder=recorder, preflight=False
        )
        with _serve(proxy):
            conn = http.client.HTTPConnection("127.0.0.1", proxy.server_address[1], timeout=10)
            try:
                yield conn, recorder
            finally:
                conn.close()
        recorder.finalize()


def _send_json(h: BaseHTTPRequestHandler, status: int, payload: Any, **headers: str) -> None:
    body = json.dumps(payload).encode()
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(body)))
    for k, v in headers.items():
        h.send_header(k.replace("_", "-"), v)
    h.end_headers()
    h.wfile.write(body)


def _post(
    conn: http.client.HTTPConnection, payload: Any, headers: dict[str, str] | None = None
) -> http.client.HTTPResponse:
    conn.request(
        "POST",
        "/mcp",
        body=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **(headers or {}),
        },
    )
    return conn.getresponse()


def _wait_for(pred: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def _steps(rec: TraceRecorder, **match: Any) -> list[Any]:
    return [s for s in list(rec.session.steps) if all(getattr(s, k) == v for k, v in match.items())]


def test_sse_parser_handles_split_chunks_and_multiline_data() -> None:
    parser = _SSEParser()
    assert parser.feed(b'event: message\r\ndata: {"jsonrpc":"2.0",') == []
    assert parser.feed(b'\ndata: "id":1,"result":{}}\r\n') == []
    msgs = parser.feed(b"\r\n: keepalive\n\n")
    assert msgs == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_json_round_trip_records_step_and_session_headers(tmp_path: Path) -> None:
    def upstream(h: BaseHTTPRequestHandler, body: bytes) -> None:
        req = json.loads(body)
        assert h.headers["Host"] == f"127.0.0.1:{h.server.server_address[1]}"
        _send_json(
            h,
            200,
            {"jsonrpc": "2.0", "id": req["id"], "result": {"tools": [{"name": "ping"}]}},
            Mcp_Session_Id="sess-xyz",
        )

    with _proxied(tmp_path, upstream) as (conn, rec):
        resp = _post(
            conn,
            {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}},
            {"Mcp-Session-Id": "sess-xyz", "MCP-Protocol-Version": "2025-06-18"},
        )
        assert resp.status == 200
        assert resp.getheader("Mcp-Session-Id") == "sess-xyz"
        data = json.loads(resp.read())
        assert data["result"]["tools"][0]["name"] == "ping"
        # Keep-alive: a second request on the same connection still works.
        resp2 = _post(conn, {"jsonrpc": "2.0", "id": 8, "method": "tools/list"})
        assert json.loads(resp2.read())["id"] == 8

        _wait_for(lambda: len(_steps(rec, method="tools/list")) == 2)
        step = _steps(rec, request_id="7")[0]
        assert step.routing["mcp_session_id"] == "sess-xyz"
        assert step.routing["mcp_protocol_version"] == "2025-06-18"
        assert step.wire_response is not None
        assert rec.session.available_tools == ["ping"]


def test_sse_response_is_streamed_incrementally(tmp_path: Path) -> None:
    release_second = threading.Event()
    sent_final = threading.Event()

    def upstream(h: BaseHTTPRequestHandler, body: bytes) -> None:
        req = json.loads(body)
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.send_header("Connection", "close")
        h.end_headers()
        progress = {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {"progressToken": "tok", "progress": 1, "total": 2, "message": "half"},
        }
        log = {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {"level": "info", "data": "working"},
        }
        h.wfile.write(f"event: message\ndata: {json.dumps(progress)}\n\n".encode())
        h.wfile.write(f"data: {json.dumps(log)}\n\n".encode())
        h.wfile.flush()
        release_second.wait(5)
        result = {"jsonrpc": "2.0", "id": req["id"], "result": {"content": [], "isError": False}}
        h.wfile.write(f"event: message\ndata: {json.dumps(result)}\n\n".encode())
        h.wfile.flush()
        sent_final.set()
        h.close_connection = True

    with _proxied(tmp_path, upstream) as (conn, rec):
        resp = _post(
            conn,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "slow", "arguments": {}, "_meta": {"progressToken": "tok"}},
            },
        )
        assert resp.status == 200
        assert resp.getheader("Content-Length") is None
        first = b""
        while b"\n\n" not in first:
            first += resp.read1(4096)
        # Received before upstream was allowed to send the final event.
        assert b"notifications/progress" in first
        assert not sent_final.is_set()
        release_second.set()
        rest = resp.read()
        assert b'"id": 1' in first + rest

        _wait_for(lambda: bool(_steps(rec, tool_name="slow")))
        step = _steps(rec, tool_name="slow")[0]
        assert step.routing["progress"][0]["message"] == "half"
        assert any("progress update" in r for r in step.reasoning)
        log_steps = _steps(rec, method="notifications/message")
        assert log_steps and log_steps[0].lane == "server"
        assert log_steps[0].kind == "notification"


def test_get_sse_stream_records_server_request(tmp_path: Path) -> None:
    def upstream(h: BaseHTTPRequestHandler, body: bytes) -> None:
        if h.command == "GET":
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream")
            h.send_header("Transfer-Encoding", "chunked")
            h.end_headers()
            msg = {"jsonrpc": "2.0", "id": "s1", "method": "roots/list"}
            data = f"data: {json.dumps(msg)}\n\n".encode()
            h.wfile.write(b"%x\r\n%s\r\n0\r\n\r\n" % (len(data), data))
            return
        h.send_response(202)
        h.send_header("Content-Length", "0")
        h.end_headers()

    with _proxied(tmp_path, upstream) as (conn, rec):
        conn.request("GET", "/mcp", headers={"Accept": "text/event-stream"})
        resp = conn.getresponse()
        assert b"roots/list" in resp.read()
        _wait_for(lambda: bool(_steps(rec, kind="server_request")))
        resp2 = _post(conn, {"jsonrpc": "2.0", "id": "s1", "result": {"roots": []}})
        assert resp2.status == 202
        resp2.read()
        _wait_for(lambda: _steps(rec, kind="server_request")[-1].status == "ok")
        assert _steps(rec, kind="server_request")[-1].lane == "server"


def test_401_records_www_authenticate_and_redacts_token(tmp_path: Path) -> None:
    token = "s3cr3t-T0ken-abcdefghijklmnopqrstuvwxyz0123"
    challenge = (
        'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"'
    )

    def upstream(h: BaseHTTPRequestHandler, body: bytes) -> None:
        _send_json(h, 401, {"error": "invalid_token"}, WWW_Authenticate=challenge)

    with _proxied(tmp_path, upstream) as (conn, rec):
        resp = _post(
            conn,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"Authorization": f"Bearer {token}", "Cookie": f"sid={token}"},
        )
        assert resp.status == 401
        assert resp.getheader("WWW-Authenticate") == challenge
        resp.read()
        _wait_for(lambda: bool(_steps(rec, status="error")))
        step = _steps(rec, status="error")[0]
        assert "401" in step.summary
        assert "resource_metadata" in step.summary
        assert step.routing["authorization"] == f"Bearer <redacted, {len(token)} chars>"

    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files
    for path in files:
        assert token not in path.read_text(encoding="utf-8", errors="replace"), path


def test_notification_202(tmp_path: Path) -> None:
    def upstream(h: BaseHTTPRequestHandler, body: bytes) -> None:
        h.send_response(202)
        h.send_header("Content-Length", "0")
        h.end_headers()

    with _proxied(tmp_path, upstream) as (conn, rec):
        resp = _post(conn, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert resp.status == 202
        assert resp.read() == b""
        _wait_for(lambda: bool(_steps(rec, method="notifications/initialized")))
        step = _steps(rec, method="notifications/initialized")[0]
        assert step.lane == "client"
        assert step.kind == "notification"


def test_batch_request(tmp_path: Path) -> None:
    def upstream(h: BaseHTTPRequestHandler, body: bytes) -> None:
        reqs = json.loads(body)
        out = [
            {"jsonrpc": "2.0", "id": r["id"], "result": {"n": r["id"]}} for r in reqs if "id" in r
        ]
        _send_json(h, 200, out)

    with _proxied(tmp_path, upstream) as (conn, rec):
        resp = _post(
            conn,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
            ],
        )
        assert resp.status == 200
        assert [m["id"] for m in json.loads(resp.read())] == [1, 2]
        _wait_for(lambda: len(_steps(rec, kind="rpc_request")) == 2)
        assert {s.method for s in _steps(rec, kind="rpc_request")} == {"ping", "resources/list"}
        assert all(s.status == "ok" for s in _steps(rec, kind="rpc_request"))
        _wait_for(lambda: bool(_steps(rec, method="notifications/initialized")))


def test_upstream_down_returns_502(tmp_path: Path) -> None:
    recorder = TraceRecorder(
        server_name="t", transport="http", trace_dir=tmp_path, auto_render=False
    )
    proxy = create_http_proxy("http://127.0.0.1:9/", port=0, recorder=recorder, preflight=False)
    with _serve(proxy):
        conn = http.client.HTTPConnection("127.0.0.1", proxy.server_address[1], timeout=10)
        resp = _post(conn, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert resp.status == 502
        resp.read()
        conn.close()
        _wait_for(lambda: bool(_steps(recorder, status="error")))
    recorder.finalize()


def test_recording_failure_does_not_break_traffic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def upstream(h: BaseHTTPRequestHandler, body: bytes) -> None:
        _send_json(h, 200, {"jsonrpc": "2.0", "id": 1, "result": {}})

    with _proxied(tmp_path, upstream) as (conn, rec):

        def boom(step: Any) -> Any:
            raise RuntimeError("recorder broke")

        monkeypatch.setattr(rec, "add_step", boom)
        resp = _post(conn, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert resp.status == 200
        assert json.loads(resp.read())["id"] == 1


def test_join_upstream_path_avoids_duplicate_mcp_suffix() -> None:
    from mcp_glassbox.proxy_http import _join_upstream_path

    assert _join_upstream_path("", "/mcp") == "/mcp"
    assert _join_upstream_path("/mcp", "/") == "/mcp"
    assert _join_upstream_path("/mcp", "/mcp") == "/mcp"
    assert _join_upstream_path("/mcp", "/mcp?session=1") == "/mcp?session=1"
    assert _join_upstream_path("/mcp", "/?session=1") == "/mcp?session=1"
    assert _join_upstream_path("/mcp", "/mcp/events") == "/mcp/events"
    assert _join_upstream_path("/v1", "/mcp") == "/v1/mcp"


def test_generic_http_proxy_preflight_has_no_hpc_wording(tmp_path: Path) -> None:
    proxy = create_http_proxy("https://mcp.example.com/mcp", port=0, trace_dir=tmp_path)
    try:
        steps = proxy.recorder.session.steps
        assert steps
        assert steps[0].title == "Preflight: Runtime Check"
        assert "Compute ID" not in steps[0].title
        assert "config.yaml" not in steps[0].summary
    finally:
        proxy.server_close()
        proxy.state.wire.close()
        proxy.recorder.finalize()
