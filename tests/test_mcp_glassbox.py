"""End-to-end tests for mcp-trace schema, extractor, SDK, stdio proxy, and HTML output."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

from mcp_glassbox.cli import main
from mcp_glassbox.demo import create_demo_trace
from mcp_glassbox.history import HistoryStore
from mcp_glassbox.html_report import render_session_html
from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import load_session_jsonl, redact_session, summarize_payload


def test_summarize_and_redact_payloads(tmp_path: Path) -> None:
    summarized = summarize_payload(
        {
            "api_key": "sk-super-secret",
            "img": {"type": "image", "mimeType": "image/png", "data": "A" * 5000},
            "long_text": "x" * 1000,
            "big_list": list(range(50)),
        }
    )
    assert summarized["api_key"] == "<redacted>"
    assert summarized["img"] == {
        "type": "image",
        "mimeType": "image/png",
        "base64_chars": 5000,
    }
    assert "1000 chars" in summarized["long_text"]
    assert len(summarized["big_list"]) == 9

    _, _ = create_demo_trace(trace_dir=tmp_path)
    jsonl = next((tmp_path / "sessions").glob("*.jsonl"))
    sess = load_session_jsonl(jsonl)
    sess.command = ["/Users/alice/bin/uxarray-mcp", "serve"]
    redacted = redact_session(sess, redact_uuids=True)
    blob = json.dumps(redacted)
    assert "/Users/alice" not in blob
    assert "1a2b3c4d-0000-4000-8000-00000000c0de" not in blob
    assert "<HOME>" in blob
    assert "<UUID>" in blob


def test_recorder_sdk_remote_hop_and_otlp(tmp_path: Path) -> None:
    with TraceRecorder(
        server_name="UXarray MCP",
        server_version="2026.11.1",
        transport="stdio",
        trace_dir=tmp_path,
    ) as rec:
        rec.check("server_live", "server_liveness", "Server Live", "pass", "ready")
        rec.check("chrysalis_id", "compute_id", "Chrysalis Compute ID", "pass", "set")
        with rec.step("compute()", tool_name="compute", arguments={"statistic": "area"}) as s:
            s.note("Routing to Chrysalis because path matches /lcrc/.")
            with rec.remote_hop(
                venue="hpc:chrysalis",
                backend="globus_compute",
                endpoint_id="1a2b3c4d-0000-4000-8000-00000000c0de",
            ) as hop:
                hop.set_timing(queue_wait_ms=120.0, cold_start_ms=450.0, compute_ms=210.0)
                hop.set_result(status="ok", outcome="complete", result_summary={"n_face": 48})

    loaded = load_session_jsonl(rec.jsonl_path)
    assert len(loaded.preflight_checks) == 2
    assert len(loaded.steps) == 2
    assert loaded.steps[0].parent_id == loaded.steps[1].step_id or any(
        st.parent_id is not None for st in loaded.steps
    )
    otlp = loaded.to_otlp()
    assert len(otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]) == 2
    assert rec.html_path.exists()
    assert (tmp_path / "index.html").exists()


def test_html_escapes_script_close_tag(tmp_path: Path) -> None:
    with TraceRecorder(server_name="</script><script>alert(1)</script>", trace_dir=tmp_path) as rec:
        rec.check("xss", "custom", "Label", "info", "</script> payload")
    html_text = render_session_html(rec.session)
    assert "</script><script>alert(1)" not in html_text
    assert "<\\/script>" in html_text


def test_stdio_proxy_end_to_end_captures_checks_and_refusal_retry(tmp_path: Path) -> None:
    # Minimal mock stdio MCP server that speaks JSON-RPC and returns UXarray-style envelopes
    mock_server = tmp_path / "mock_mcp_server.py"
    mock_server.write_text(
        """
import json, sys

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    if req_id is None:
        continue
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2025-11-25",
                "serverInfo": {"name": "UXarray MCP", "version": "2026.11.1"},
                "capabilities": {"tools": {}},
            },
        }
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": [{"name": "endpoint"}, {"name": "compute"}]},
        }
    elif method == "tools/call":
        name = msg["params"]["name"]
        args = msg["params"].get("arguments") or {}
        if name == "endpoint":
            payload = {
                "status": "complete",
                "outcome": "complete",
                "default_endpoint": "chrysalis",
                "endpoints": [
                    {"endpoint": "chrysalis", "status": "online", "uuid": "1a2b3c4d-0000-4000-8000-00000000c0de"}
                ],
                "worker": {"status": "active", "endpoint": "chrysalis", "node": "chr-01", "round_trip_seconds": 0.42},
                "_provenance": {"venue": "local", "uxarray_version": "2026.11.0", "python_version": "3.12.10"},
            }
        elif name == "compute" and "sphere_radius" not in args:
            payload = {
                "status": "refusal",
                "outcome": "input_required",
                "preconditions": {"checks": [{"id": "radius_known", "passed": False, "detail": "missing", "repair": "Pass sphere_radius=6371000"}]},
                "refusal": {"failed_checks": ["radius_known"], "repairs": ["Pass sphere_radius=6371000"]},
                "_provenance": {"venue": "hpc:chrysalis", "uxarray_version": "2026.11.0"},
            }
        else:
            payload = {
                "status": "complete",
                "outcome": "complete",
                "n_face": 48,
                "preconditions": {"checks": [{"id": "radius_known", "passed": True, "detail": "argument"}]},
                "_provenance": {"venue": "hpc:chrysalis", "uxarray_version": "2026.11.0"},
            }
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False},
        }
    else:
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""".strip(),
        encoding="utf-8",
    )

    trace_dir = tmp_path / "traces"
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "pytest-client", "version": "1.0"}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "endpoint", "arguments": {"action": "validate"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "compute", "arguments": {"statistic": "area"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "compute",
                "arguments": {"statistic": "area", "sphere_radius": 6371000.0},
            },
        },
    ]
    stdin_payload = "\n".join(json.dumps(m) for m in messages) + "\n"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mcp_glassbox.cli",
            "--trace-dir",
            str(trace_dir),
            "wrap",
            "--",
            sys.executable,
            str(mock_server),
        ],
        input=stdin_payload,
        text=True,
        capture_output=True,
        check=True,
    )

    # Every line on stdout MUST be clean relayed JSON-RPC (never contaminated by mcp-glassbox)
    responses = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5]
    assert "[mcp-glassbox] HTML trace ready: file://" in proc.stderr

    jsonl_files = list((trace_dir / "sessions").glob("*.jsonl"))
    assert len(jsonl_files) == 1
    session = load_session_jsonl(jsonl_files[0])
    assert session.server_name == "UXarray MCP"
    assert session.server_version == "2026.11.1"
    check_ids = {c.id for c in session.preflight_checks}
    assert {
        "process_spawn",
        "server_live",
        "server_version",
        "tools_discovered",
        "runtime_versions",
        "endpoint_chrysalis",
        "compute_id_chrysalis",
        "worker_probe_chrysalis",
    } <= check_ids

    compute_steps = [s for s in session.steps if s.tool_name == "compute"]
    assert len(compute_steps) == 2
    assert compute_steps[0].status == "refusal"
    assert compute_steps[1].status == "ok"
    assert compute_steps[1].caused_by_step_id == compute_steps[0].step_id
    # Verify LLM decision attribution & retry argument diff
    assert compute_steps[1].llm_decision["arg_diff"]["added"] == {"sphere_radius": 6371000.0}
    assert compute_steps[1].llm_decision["available_tools_count"] == 2

    # Verify SQLite HistoryStore indexed the queries for cross-session search
    store = HistoryStore(trace_dir)
    hits = store.search_queries(query="sphere_radius")
    assert len(hits) == 2  # both the refusal mentioning sphere_radius repair and the retry
    ok_hits = store.search_queries(query="sphere_radius", status="ok")
    assert len(ok_hits) == 1
    assert ok_hits[0]["tool_name"] == "compute"
    assert ok_hits[0]["html_href"].endswith(f"#{compute_steps[1].step_id}")

    html_file = jsonl_files[0].with_suffix(".html")
    assert html_file.exists()
    html_text = html_file.read_text(encoding="utf-8")
    assert "Chrysalis" in html_text or "chrysalis" in html_text
    assert "What the AI Asked For" in html_text
    assert "What the MCP Server Returned" in html_text
    assert "How MCP Works Under the Hood" in html_text
    assert "Tool Usage &amp; Catalog Explorer" in html_text
    assert "Final Result" in html_text
    assert "window.__MCP_GLASSBOX_GOAL__" in html_text
    assert (trace_dir / "index.html").exists()


def test_cli_demo_security_and_nested_json_title_extraction(tmp_path: Path, capsys) -> None:
    assert main(["--trace-dir", str(tmp_path), "demo", "security"]) == 0
    out = capsys.readouterr().out
    assert "file://" in out
    jsonl = next((tmp_path / "sessions").glob("*.jsonl"))
    sess = load_session_jsonl(jsonl)
    by_id = {c.id: c for c in sess.preflight_checks}
    assert by_id["lint_tool_poisoning"].status == "warn"
    assert by_id["lint_server_instructions"].status == "warn"
    assert by_id["lint_tool_drift"].status == "warn"
    list_step = next(s for s in sess.steps if s.tool_name == "list_docs")
    assert list_step.reasoning  # "What the MCP Server Returned" is never empty
    assert list_step.result_summary.get("totalSize") == 2
    assert list_step.routing.get("response_bytes", 0) > 0
    html_text = jsonl.with_suffix(".html").read_text(encoding="utf-8")
    assert "Security &amp; Tool Poisoning Scan" in html_text
    assert "security-audit-demo" in html_text


def test_cli_demo_list_history_and_export(tmp_path: Path, capsys) -> None:
    assert main(["--trace-dir", str(tmp_path), "demo", "hpc"]) == 0
    out = capsys.readouterr().out
    assert "file://" in out

    assert main(["--trace-dir", str(tmp_path), "list"]) == 0
    list_out = capsys.readouterr().out
    assert "UXarray MCP" in list_out

    assert main(["--trace-dir", str(tmp_path), "history", "--search", "chrysalis"]) == 0
    hist_out = capsys.readouterr().out
    assert "compute()" in hist_out
    assert "#" in hist_out

    jsonl = next((tmp_path / "sessions").glob("*.jsonl"))
    bundle = tmp_path / "bundle.json"
    assert main(["export-bundle", str(jsonl), "--redact", "-o", str(bundle)]) == 0
    data = json.loads(bundle.read_text(encoding="utf-8"))
    assert data["redacted"] is True


def test_preflight_probes_detect_chrysalis_compute_id(tmp_path: Path) -> None:
    from mcp_glassbox.probes import parse_endpoints_yaml, run_preflight_probes

    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
default_endpoint: chrysalis
endpoints:
  chrysalis:
    endpoint_id: "1a2b3c4d-0000-4000-8000-00000000c0de"
    path_prefixes:
      - /lcrc/
  improv:
    endpoint_id: ""
    path_prefixes: [/gpfs/]
""".strip(),
        encoding="utf-8",
    )
    parsed = parse_endpoints_yaml(cfg.read_text(encoding="utf-8"))
    assert parsed["chrysalis"]["endpoint_id"] == "1a2b3c4d-0000-4000-8000-00000000c0de"
    assert parsed["chrysalis"]["path_prefixes"] == ["/lcrc/"]
    assert parsed["improv"]["endpoint_id"] == ""
    assert parsed["improv"]["path_prefixes"] == ["/gpfs/"]

    with TraceRecorder(server_name="UXarray MCP", trace_dir=tmp_path) as rec:
        checks = run_preflight_probes(rec, extra_config_paths=[cfg])
    by_id = {c.id: c for c in checks}
    assert by_id["compute_id_chrysalis"].status == "pass"
    assert by_id["compute_id_improv"].status == "fail"
    assert by_id["host_runtime"].status == "pass"


def test_http_proxy_sse_and_json_extraction() -> None:
    from mcp_glassbox.proxy_http import _extract_jsonrpc_from_response

    sse_body = (
        b"event: message\n"
        b'data: {"jsonrpc":"2.0","id":1,"result":{"serverInfo":{"name":"WebMCP","version":"1.2"}}}\n\n'
    )
    msgs = _extract_jsonrpc_from_response("text/event-stream; charset=utf-8", sse_body)
    assert len(msgs) == 1
    assert msgs[0]["result"]["serverInfo"]["name"] == "WebMCP"

    json_body = b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"ping"}]}}'
    msgs2 = _extract_jsonrpc_from_response("application/json", json_body)
    assert len(msgs2) == 1
    assert msgs2[0]["result"]["tools"][0]["name"] == "ping"


def test_stdio_proxy_records_notifications_cancel_and_server_requests(tmp_path: Path) -> None:
    import time

    mock = tmp_path / "chatty_server.py"
    mock.write_text(
        textwrap.dedent(
            """
            import json, sys

            def send(obj):
                sys.stdout.write(json.dumps(obj) + "\\n")
                sys.stdout.flush()

            for raw in sys.stdin:
                msg = json.loads(raw)
                method, req_id = msg.get("method"), msg.get("id")
                if method == "initialize":
                    send({"jsonrpc": "2.0", "id": req_id, "result": {
                        "protocolVersion": "2025-11-25",
                        "serverInfo": {"name": "chatty", "version": "1"},
                        "capabilities": {"tools": {}, "logging": {}}}})
                    send({"jsonrpc": "2.0", "id": "s1", "method": "roots/list"})
                elif method == "tools/call" and msg["params"]["name"] == "regrid":
                    token = msg["params"]["_meta"]["progressToken"]
                    for i in (1, 2):
                        send({"jsonrpc": "2.0", "method": "notifications/progress",
                              "params": {"progressToken": token, "progress": i,
                                         "total": 2, "message": f"block {i}"}})
                    send({"jsonrpc": "2.0", "method": "notifications/message",
                          "params": {"level": "warning", "data": "coarse grid"}})
                    send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
                    send({"jsonrpc": "2.0", "id": req_id, "result": {
                        "content": [{"type": "text", "text": "{\\"n_face\\": 12}"}]}})
                # the "slow" call is never answered; the client cancels it
            """
        ),
        encoding="utf-8",
    )
    first = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    ]
    rest = [
        {"jsonrpc": "2.0", "id": "s1", "result": {"roots": [{"uri": "file:///data"}]}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "regrid", "arguments": {}, "_meta": {"progressToken": "p7"}},
        },
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "slow"}},
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 3, "reason": "user pressed stop"},
        },
    ]
    trace_dir = tmp_path / "traces"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mcp_glassbox.cli",
            "--trace-dir",
            str(trace_dir),
            "wrap",
            "--",
            sys.executable,
            str(mock),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None
    proc.stdin.write("".join(json.dumps(m) + "\n" for m in first))
    proc.stdin.flush()
    time.sleep(1.0)  # let the server's roots/list request arrive first
    proc.stdin.write("".join(json.dumps(m) + "\n" for m in rest))
    proc.stdin.flush()
    time.sleep(1.0)
    proc.stdin.close()
    proc.wait(timeout=30)

    [jsonl] = list((trace_dir / "sessions").glob("*.jsonl"))
    steps = load_session_jsonl(jsonl).steps
    by_method = {s.method: s for s in steps}

    regrid = next(s for s in steps if s.tool_name == "regrid")
    assert [p["progress"] for p in regrid.routing["progress"]] == [1, 2]
    assert any("2 progress update(s), last 2/2: block 2" in r for r in regrid.reasoning)
    assert "notifications/progress" not in by_method  # folded into the call

    log = by_method["notifications/message"]
    assert log.lane == "server" and log.status == "warning"
    assert "coarse grid" in log.summary
    assert "tools list changed" in by_method["notifications/tools/list_changed"].summary

    roots = by_method["roots/list"]
    assert roots.lane == "client" and roots.status == "ok"
    assert roots.title == "server asks client: roots/list"

    cancel = by_method["notifications/cancelled"]
    assert cancel.title == "slow() cancelled" and cancel.status == "warning"
    assert "user pressed stop" in cancel.summary
    assert not [s for s in steps if s.tool_name == "slow" and s.kind == "tool_call"]
