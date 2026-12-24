"""Zero-code transparent stdio MCP proxy.

Spawns any stdio MCP server as a child process, relays newline-delimited
JSON-RPC transparently between the LLM client and the server, and records a
complete HTML traceability report to ``~/.mcp_glassbox/sessions/<id>.html``.

Never writes diagnostic text to ``stdout`` — all trace links go to ``stderr``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from mcp_glassbox.extract import (
    extract_initialize,
    extract_server_discover,
    extract_tool_call,
    extract_tools_list,
)
from mcp_glassbox.probes import run_preflight_probes
from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import CheckRecord, TraceStep, new_id, summarize_payload, utc_now_iso
from mcp_glassbox.textutil import StopSignals, clean_error_message
from mcp_glassbox.wire import WireLog, wire_path_for


@dataclass
class _PendingRequest:
    request_id: str
    method: str
    params: dict[str, Any]
    started_perf: float
    started_iso: str
    tool_name: str | None = None
    progress_token: str | None = None
    progress: list[dict[str, Any]] = field(default_factory=list)


def _raw_lines(fd: int) -> Iterator[bytes]:
    """Lines from a file descriptor via ``os.read``.

    ``sys.stdin.buffer`` takes a lock that a daemon thread still holds when the
    server exits first, and the interpreter then aborts at shutdown ("could not
    acquire lock for <stdin>"), replacing the server's exit code with 134.
    """
    pending = b""
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        pending += chunk
        *lines, pending = pending.split(b"\n")
        for line in lines:
            yield line + b"\n"
    if pending:
        yield pending


def _phase_for_method(method: str) -> tuple[str, str, str]:
    if method in ("initialize", "server/discover"):
        return "handshake", "rpc_request", "preflight"
    if method in ("tools/list", "resources/list", "prompts/list", "skills/list"):
        return "discovery", "rpc_request", "server"
    if method == "tools/call":
        return "execution", "tool_call", "server"
    return "execution", "rpc_request", "server"


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _describe_rpc(method: str, params: dict[str, Any], result: dict[str, Any]) -> tuple[str, str]:
    """Readable title and outcome for non-tool requests (resources, prompts, ...)."""
    if method == "resources/read":
        uri = str(params.get("uri", "?"))
        parts = _as_list(result.get("contents"))
        kinds = []
        size = 0
        for c in parts:
            if not isinstance(c, dict):
                continue
            kinds.append(str(c.get("mimeType") or ("text" if "text" in c else "blob")))
            size += len(str(c.get("text") or c.get("blob") or ""))
        return f"read {uri}", f"{len(parts)} part(s) {', '.join(sorted(set(kinds)))}, {size} chars"
    if method == "prompts/get":
        msgs = _as_list(result.get("messages"))
        args = params.get("arguments") or {}
        shown = ", ".join(f"{k}={v}" for k, v in args.items()) if isinstance(args, dict) else ""
        return f"prompt {params.get('name', '?')}({shown})", f"{len(msgs)} message(s)"
    if method == "completion/complete":
        arg = _as_dict(params.get("argument"))
        comp = _as_dict(result.get("completion"))
        values = _as_list(comp.get("values"))
        preview = ", ".join(map(str, values[:3]))
        return (
            f"complete {arg.get('name', '?')}={arg.get('value', '')!r}",
            f"{len(values)} suggestion(s)" + (f": {preview}" if preview else ""),
        )
    for listing in ("resources", "prompts", "resourceTemplates"):
        items = result.get(listing)
        if isinstance(items, list):
            names = [str(i.get("name") or i.get("uri") or "") for i in items if isinstance(i, dict)]
            more = f" (+{len(names) - 4})" if len(names) > 4 else ""
            return method, f"{len(items)} {listing}: {', '.join(names[:4])}{more}"
    if method == "ping":
        return "ping", "server alive"
    return method, "completed"


_LAUNCHERS = {"uvx", "uv", "npx", "pnpm", "bunx", "python", "python3", "node", "run", "-y", "-m"}


def _is_uxarray(command: list[str]) -> bool:
    """True when the wrapped command looks like uxarray-mcp (or config is forced)."""
    if os.environ.get("MCP_GLASSBOX_CONFIG") or os.environ.get("MCP_TRACE_CONFIG"):
        return True
    return any("uxarray" in Path(tok).name.lower() for tok in command)


def _guess_server_name(command: list[str]) -> str:
    """Best name before serverInfo arrives: skip launchers like `uvx`/`npx -y`."""
    for tok in command:
        name = Path(tok).name
        if name in _LAUNCHERS or tok.startswith("-"):
            continue
        return name
    return Path(command[0]).name


def run_stdio_proxy(
    command: list[str],
    *,
    trace_dir: Path | str | None = None,
    open_browser: bool = False,
) -> int:
    """Wrap a stdio MCP server command and record its complete session trace."""
    if not command:
        raise ValueError("A server command is required after `--`.")

    stop = StopSignals()
    try:
        return _run_stdio_proxy(command, stop, trace_dir=trace_dir, open_browser=open_browser)
    finally:
        stop.restore()


def _run_stdio_proxy(
    command: list[str],
    stop: StopSignals,
    *,
    trace_dir: Path | str | None,
    open_browser: bool,
) -> int:
    recorder = TraceRecorder(
        server_name=_guess_server_name(command),
        transport="stdio",
        command=command,
        trace_dir=trace_dir,
        auto_render=True,
    )
    bridge_url = next((tok for tok in command if tok.startswith(("https://", "http://"))), "")
    if bridge_url:
        recorder.session.environment["remote_bridge_url"] = bridge_url
    env_prompt = os.environ.get("MCP_GLASSBOX_PROMPT", "").strip()
    if env_prompt:
        recorder.set_prompt(env_prompt)
    run_preflight_probes(recorder, uxarray=_is_uxarray(command))
    pending: dict[str, _PendingRequest] = {}
    server_pending: dict[str, _PendingRequest] = {}
    pending_lock = threading.Lock()
    stderr_lines: list[str] = []

    t_spawn = time.perf_counter()
    try:
        proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
    except Exception as exc:
        recorder.check(
            "process_spawn",
            "server_liveness",
            "Server Process Spawn",
            "fail",
            f"Failed to start {' '.join(command)}: {exc}",
        )
        html_path = recorder.finalize()
        print(f"[mcp-glassbox] trace saved: {html_path.resolve().as_uri()}", file=sys.stderr)
        return 1

    spawn_ms = round((time.perf_counter() - t_spawn) * 1000.0, 2)
    wire = WireLog(wire_path_for(recorder.jsonl_path))
    spawn_chk = CheckRecord(
        id="process_spawn",
        category="server_liveness",
        label="Server Process Started",
        status="pass",
        detail=f"Spawned PID {proc.pid} ({' '.join(command)}) in {spawn_ms:.1f} ms",
        evidence={"pid": proc.pid, "command": command},
    )
    recorder.add_preflight_check(spawn_chk)
    recorder.add_step(
        TraceStep(
            step_id=new_id("step"),
            seq=recorder.next_seq(),
            phase="preflight",
            kind="process",
            lane="preflight",
            title=f"Spawn MCP server ({Path(command[0]).name})",
            summary=f"Child process PID {proc.pid} started on stdio.",
            duration_ms=spawn_ms,
            status="ok",
            checks=[spawn_chk],
            reasoning=[f"Started child process `{' '.join(command)}` (PID {proc.pid})."],
        )
    )

    def _register_pending(msg: dict[str, Any]) -> None:
        """Register an outbound request in memory before forwarding so fast replies never race."""
        method = msg.get("method")
        req_id = msg.get("id")
        if not isinstance(method, str) or req_id is None:
            return
        raw_params = msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        tool_name = (
            str(params.get("name")) if method == "tools/call" and params.get("name") else None
        )
        key = str(req_id)
        meta = params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        with pending_lock:
            pending[key] = _PendingRequest(
                request_id=key,
                method=method,
                params=params,
                started_perf=time.perf_counter(),
                started_iso=utc_now_iso(),
                tool_name=tool_name,
                progress_token=None if token is None else str(token),
            )

    def _handle_client_message(msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if not isinstance(method, str):
            if "id" in msg and ("result" in msg or "error" in msg):
                _handle_client_response(msg)
            return
        req_id = msg.get("id")
        raw_params = msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        if req_id is None and method == "notifications/cancelled":
            _record_cancel(params)
            return
        if req_id is None:
            # Notification from client (e.g., notifications/initialized)
            recorder.add_step(
                TraceStep(
                    step_id=new_id("step"),
                    seq=recorder.next_seq(),
                    phase="handshake" if "initialized" in method else "execution",
                    kind="notification",
                    lane="client",
                    title=method,
                    summary=f"Client notification: {method}",
                    method=method,
                    arguments=summarize_payload(params),
                    status="ok",
                    reasoning=[f"Client sent JSON-RPC notification `{method}`."],
                )
            )
            return

    def _record_cancel(params: dict[str, Any]) -> None:
        key = str(params.get("requestId"))
        with pending_lock:
            req = pending.pop(key, None)
        what = f"{req.tool_name}()" if req and req.tool_name else (req.method if req else key)
        reason = params.get("reason")
        waited = f" after {(time.perf_counter() - req.started_perf) * 1000.0:.0f} ms" if req else ""
        recorder.add_step(
            TraceStep(
                step_id=new_id("step"),
                seq=recorder.next_seq(),
                phase="execution",
                kind="notification",
                lane="client",
                title=f"{what} cancelled",
                summary=f"Client cancelled {what}{waited}" + (f": {reason}" if reason else "."),
                method="notifications/cancelled",
                tool_name=req.tool_name if req else None,
                request_id=key,
                arguments=summarize_payload(req.params if req else params),
                status="warning",
                reasoning=["The client gave up on this request; no response will be recorded."],
            )
        )

    def _record_server_notification(method: str, params: dict[str, Any]) -> None:
        if method == "notifications/progress":
            token = str(params.get("progressToken"))
            with pending_lock:
                req = next((r for r in pending.values() if r.progress_token == token), None)
                if req is not None:
                    req.progress.append(
                        {k: params[k] for k in ("progress", "total", "message") if k in params}
                    )
                    return
        status = "ok"
        summary = f"Server notification: {method}"
        if method == "notifications/message":
            level = str(params.get("level", "info"))
            data = params.get("data")
            text = data if isinstance(data, str) else json.dumps(data, default=str)
            summary = f"Server log [{level}]: {clean_error_message(text, max_len=160)}"
            if level in ("warning", "error", "critical", "alert", "emergency"):
                status = "warning"
        elif method.endswith("/list_changed"):
            summary = f"Server says its {method.split('/')[1]} list changed; clients re-list."
        elif method == "notifications/resources/updated":
            summary = f"Resource updated: {params.get('uri')}"
        recorder.add_step(
            TraceStep(
                step_id=new_id("step"),
                seq=recorder.next_seq(),
                phase="execution",
                kind="notification",
                lane="server",
                title=method,
                summary=summary,
                method=method,
                arguments=summarize_payload(params),
                status=status,
                reasoning=[f"Server sent JSON-RPC notification `{method}`."],
            )
        )

    def _handle_client_response(msg: dict[str, Any]) -> None:
        """The client answering a server-initiated request (sampling, elicitation, roots)."""
        key = str(msg["id"])
        with pending_lock:
            req = server_pending.pop(key, None)
        if req is None:
            return
        duration_ms = round((time.perf_counter() - req.started_perf) * 1000.0, 2)
        error = msg.get("error") if isinstance(msg.get("error"), dict) else None
        raw_result = msg.get("result")
        result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
        step = TraceStep(
            step_id=new_id("step"),
            seq=recorder.next_seq(),
            phase="execution",
            kind="rpc_request",
            lane="client",
            title=f"server asks client: {req.method}",
            started_at=req.started_iso,
            ended_at=utc_now_iso(),
            duration_ms=duration_ms,
            method=req.method,
            request_id=key,
            arguments=summarize_payload(req.params),
            wire_request=summarize_payload(
                {"jsonrpc": "2.0", "id": key, "method": req.method, "params": req.params},
                max_depth=4,
                max_list=10,
                max_str=220,
            ),
            wire_response=summarize_payload(msg, max_depth=4, max_list=10, max_str=220),
        )
        if error is not None:
            step.status = "error"
            step.error = json.dumps(error)
            step.summary = f"Client refused {req.method}: {error.get('message', error)}"
        else:
            step.status = "ok"
            action = result.get("action")
            step.summary = (
                f"Client answered {req.method}"
                + (f" ({action})" if action else "")
                + f" in {duration_ms:.0f} ms"
            )
            step.result_summary = summarize_payload(result)
        recorder.add_step(step)

    def _handle_server_message(msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if isinstance(method, str):
            raw = msg.get("params")
            params: dict[str, Any] = raw if isinstance(raw, dict) else {}
            if "id" in msg:
                with pending_lock:
                    server_pending[str(msg["id"])] = _PendingRequest(
                        request_id=str(msg["id"]),
                        method=method,
                        params=params,
                        started_perf=time.perf_counter(),
                        started_iso=utc_now_iso(),
                    )
            else:
                _record_server_notification(method, params)
            return
        if "id" not in msg or ("result" not in msg and "error" not in msg):
            return
        key = str(msg["id"])
        with pending_lock:
            req = pending.pop(key, None)
        if req is None:
            return

        duration_ms = round((time.perf_counter() - req.started_perf) * 1000.0, 2)
        phase, kind, lane = _phase_for_method(req.method)
        title = f"{req.tool_name}()" if req.tool_name else req.method
        step = TraceStep(
            step_id=new_id("step"),
            seq=recorder.next_seq(),
            phase=phase,
            kind=kind,
            lane=lane,
            title=title,
            started_at=req.started_iso,
            ended_at=utc_now_iso(),
            duration_ms=duration_ms,
            method=req.method,
            tool_name=req.tool_name,
            request_id=req.request_id,
            arguments=summarize_payload(req.params),
            wire_request=summarize_payload(
                {
                    "jsonrpc": "2.0",
                    "id": req.request_id,
                    "method": req.method,
                    "params": req.params,
                },
                max_depth=4,
                max_list=10,
                max_str=220,
            ),
            wire_response=summarize_payload(msg, max_depth=4, max_list=10, max_str=220),
        )
        step.timing.total_ms = duration_ms

        result = msg.get("result") if isinstance(msg.get("result"), dict) else None
        error = msg.get("error") if isinstance(msg.get("error"), dict) else None

        if req.method == "initialize":
            extract_initialize(recorder.session, step, req.params, result, error)
        elif req.method == "server/discover":
            extract_server_discover(recorder.session, step, req.params, result, error)
        elif req.method == "tools/list":
            extract_tools_list(recorder.session, step, result, req.params)
        elif req.method == "tools/call":
            tool_args = req.params.get("arguments")
            extract_tool_call(
                recorder.session,
                step,
                tool_args if isinstance(tool_args, dict) else {},
                result,
                error,
            )
        else:
            if error is not None:
                step.status = "error"
                step.error = json.dumps(error)
                step.summary = f"{req.method} error: {error.get('message', error)}"
            else:
                step.title, detail = _describe_rpc(req.method, req.params, result or {})
                step.summary = f"{step.title} → {detail} ({duration_ms:.0f} ms)"
                step.result_summary = summarize_payload(result or {})

        if req.progress:
            last = req.progress[-1]
            frac = (
                f"{last.get('progress')}/{last['total']}"
                if "total" in last
                else str(last.get("progress"))
            )
            note = f"{len(req.progress)} progress update(s), last {frac}"
            if last.get("message"):
                note += f": {last['message']}"
            step.reasoning.append(note + ".")
            step.routing["progress"] = req.progress[-20:]
        recorder.add_step(step)

    def _pump_stdin() -> None:
        assert proc.stdin is not None
        try:
            for line in _raw_lines(sys.stdin.fileno()):
                decoded: dict[str, Any] | None = None
                try:
                    raw_decoded = json.loads(line.decode("utf-8"))
                    if isinstance(raw_decoded, dict):
                        decoded = raw_decoded
                        _register_pending(decoded)
                except Exception:
                    pass
                # Forward before any recording I/O so tracing never blocks traffic.
                proc.stdin.write(line)
                proc.stdin.flush()
                if decoded is not None:
                    try:
                        wire.write("c2s", decoded)
                        _handle_client_message(decoded)
                    except Exception:
                        pass
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    def _pump_stdout() -> None:
        assert proc.stdout is not None
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                try:
                    decoded = json.loads(line.decode("utf-8"))
                    if isinstance(decoded, dict):
                        wire.write("s2c", decoded)
                        _handle_server_message(decoded)
                except Exception:
                    pass
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _pump_stderr() -> None:
        assert proc.stderr is not None
        try:
            for raw in proc.stderr:
                try:
                    text = raw.decode("utf-8", errors="replace")
                    if len(stderr_lines) < 200:
                        stderr_lines.append(text.rstrip())
                except Exception:
                    pass
                try:
                    sys.stderr.buffer.write(raw)
                    sys.stderr.buffer.flush()
                except (BrokenPipeError, OSError, ValueError):
                    break
        except (OSError, ValueError):
            pass

    threads = [
        threading.Thread(target=_pump_stdin, name="mcp-glassbox-stdin", daemon=True),
        threading.Thread(target=_pump_stdout, name="mcp-glassbox-stdout", daemon=True),
        threading.Thread(target=_pump_stderr, name="mcp-glassbox-stderr", daemon=True),
    ]
    for t in threads:
        t.start()

    try:
        stop.arm()
        rc = proc.wait()
    except KeyboardInterrupt:
        # Stopped by the client (SIGTERM) or Ctrl-C: stop the server, keep the trace.
        proc.terminate()
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()
    finally:
        stop.restore()
    for t in threads[1:]:
        t.join(timeout=2.0)

    wire.close()
    if stderr_lines:
        recorder.session.environment["server_stderr_tail"] = stderr_lines[-20:]
    if rc != 0:
        tail = "; ".join(line for line in stderr_lines[-3:] if line.strip())
        recorder.check(
            "process_exit",
            "server_liveness",
            "Server Process Exit",
            "fail" if rc > 0 else "warn",
            f"Server exited with code {rc}" + (f": {tail}" if tail else ""),
            evidence={"returncode": rc, "stderr_tail": stderr_lines[-20:]},
        )
    html_path = recorder.finalize()
    uri = html_path.resolve().as_uri()
    print(f"[mcp-glassbox] HTML trace ready: {uri}", file=sys.stderr)
    if open_browser:
        webbrowser.open(uri)
    return rc
