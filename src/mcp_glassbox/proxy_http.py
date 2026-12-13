"""Transparent HTTP / Streamable-HTTP MCP proxy for web-hosted MCP servers.

Forwards requests to an upstream HTTP MCP server (supporting both JSON and
``text/event-stream`` SSE responses), extracts the same handshake/check/tool
mechanics, and writes the interactive HTML trace report automatically.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mcp_glassbox.extract import extract_initialize, extract_tool_call, extract_tools_list
from mcp_glassbox.probes import run_preflight_probes
from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import TraceStep, new_id, summarize_payload, utc_now_iso


def _extract_jsonrpc_from_response(content_type: str, body: bytes) -> list[dict[str, Any]]:
    text = body.decode("utf-8", errors="replace")
    messages: list[dict[str, Any]] = []
    if "text/event-stream" in content_type.lower():
        for line in text.splitlines():
            if line.startswith("data:"):
                raw = line[5:].strip()
                if raw.startswith("{"):
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            messages.append(parsed)
                    except json.JSONDecodeError:
                        pass
    else:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                messages.append(parsed)
            elif isinstance(parsed, list):
                messages.extend(m for m in parsed if isinstance(m, dict))
        except json.JSONDecodeError:
            pass
    return messages


def run_http_proxy(
    upstream: str,
    *,
    host: str = "127.0.0.1",
    port: int = 8002,
    trace_dir: Path | str | None = None,
) -> int:
    """Start an HTTP reverse proxy that traces Streamable-HTTP MCP traffic."""
    upstream_base = upstream.rstrip("/")
    recorder = TraceRecorder(
        server_name=f"HTTP MCP ({upstream_base})",
        transport="http",
        command=[upstream_base],
        trace_dir=trace_dir,
        auto_render=True,
    )
    run_preflight_probes(recorder)
    recorder.check(
        "http_proxy_ready",
        "transport",
        "HTTP MCP Proxy Ready",
        "pass",
        f"Listening on http://{host}:{port} → {upstream_base}",
        evidence={"listen": f"http://{host}:{port}", "upstream": upstream_base},
    )

    class _ProxyHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover
            pass

        def _forward(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            req_body = self.rfile.read(length) if length > 0 else b""
            target_url = f"{upstream_base}{self.path}"

            req_msg: dict[str, Any] | None = None
            if req_body:
                try:
                    parsed = json.loads(req_body.decode("utf-8"))
                    if isinstance(parsed, dict):
                        req_msg = parsed
                except Exception:
                    pass

            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "content-length", "connection")
            }
            req = urllib.request.Request(
                target_url,
                data=req_body if req_body else None,
                headers=headers,
                method=self.command,
            )
            t0 = time.perf_counter()
            started_iso = utc_now_iso()
            status_code = 502
            resp_headers: list[tuple[str, str]] = []
            resp_body = b""
            transport_error: str | None = None
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    status_code = resp.status
                    resp_headers = list(resp.headers.items())
                    resp_body = resp.read()
            except urllib.error.HTTPError as err:
                status_code = err.code
                resp_headers = list(err.headers.items()) if err.headers else []
                resp_body = err.read()
            except Exception as exc:
                transport_error = f"{type(exc).__name__}: {exc}"
                resp_body = json.dumps({"error": transport_error}).encode("utf-8")

            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            content_type = dict((k.lower(), v) for k, v in resp_headers).get("content-type", "")

            if req_msg and isinstance(req_msg.get("method"), str):
                method = req_msg["method"]
                raw_params = req_msg.get("params")
                params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
                tool_name = (
                    str(params["name"]) if method == "tools/call" and params.get("name") else None
                )
                step = TraceStep(
                    step_id=new_id("step"),
                    seq=recorder.next_seq(),
                    phase="handshake" if method == "initialize" else "execution",
                    kind="tool_call" if method == "tools/call" else "rpc_request",
                    lane="server",
                    title=f"{tool_name}()" if tool_name else method,
                    started_at=started_iso,
                    ended_at=utc_now_iso(),
                    duration_ms=dur_ms,
                    method=method,
                    tool_name=tool_name,
                    request_id=str(req_msg.get("id")) if req_msg.get("id") is not None else None,
                    arguments=summarize_payload(params),
                    wire_request=summarize_payload(req_msg, max_depth=4, max_list=10, max_str=220),
                )
                step.timing.total_ms = dur_ms
                if transport_error:
                    step.status = "error"
                    step.error = transport_error
                    step.summary = f"HTTP upstream error: {transport_error}"
                else:
                    msgs = _extract_jsonrpc_from_response(content_type, resp_body)
                    matched = msgs[-1] if msgs else {}
                    step.wire_response = summarize_payload(
                        matched, max_depth=4, max_list=10, max_str=220
                    )
                    raw_res = matched.get("result")
                    raw_err = matched.get("error")
                    rpc_res: dict[str, Any] | None = raw_res if isinstance(raw_res, dict) else None
                    rpc_err: dict[str, Any] | None = raw_err if isinstance(raw_err, dict) else None
                    if method == "initialize":
                        extract_initialize(recorder.session, step, params, rpc_res, rpc_err)
                    elif method == "tools/list":
                        extract_tools_list(recorder.session, step, rpc_res)
                    elif method == "tools/call":
                        t_args = params.get("arguments")
                        extract_tool_call(
                            recorder.session,
                            step,
                            t_args if isinstance(t_args, dict) else {},
                            rpc_res,
                            rpc_err,
                        )
                    else:
                        step.summary = f"HTTP {status_code} {method} ({dur_ms:.1f} ms)"
                recorder.add_step(step)

            self.send_response(status_code)
            for k, v in resp_headers:
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def do_POST(self) -> None:  # noqa: N802
            self._forward()

        def do_GET(self) -> None:  # noqa: N802
            self._forward()

        def do_DELETE(self) -> None:  # noqa: N802
            self._forward()

    httpd = ThreadingHTTPServer((host, port), _ProxyHandler)
    print(
        f"[mcp-glassbox] HTTP proxy listening on http://{host}:{port} → {upstream_base}",
        file=sys.stderr,
    )
    print(
        f"[mcp-glassbox] Live HTML trace: {recorder.html_path.resolve().as_uri()}",
        file=sys.stderr,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        recorder.finalize()
    return 0
