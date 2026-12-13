from __future__ import annotations

import json
import sys
from pathlib import Path

from mcp_glassbox.cli import main
from mcp_glassbox.probe import run_probe
from mcp_glassbox.schema import load_session_jsonl

SERVER = r"""
import json, sys
BAD = sys.argv[1] == "bad"
if BAD:
    print("starting up")  # log on stdout: corrupts the protocol channel
    sys.stdout.flush()
s = {"type": "string"}
TOOLS = [
    {"name": "lookup", "description": "Look up a record.",
     "inputSchema": {"type": "object", "properties": {"key": s}, "required": ["key"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "fetch", "description": "Fetch a page.",
     "inputSchema": {"type": "object", "properties": {"url": s}, "required": ["url"]}},
    {"name": "shot", "description": "Screenshot.",
     "inputSchema": {"type": "object",
                     "properties": {"scale": {"type": "string", "default": "css"}},
                     "required": ["scale"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "stats", "description": "Counts.",
     "inputSchema": {"type": "object", "properties": {}},
     "outputSchema": {"type": "object", "properties": {"n": {"type": "integer"}},
                      "required": ["n"]},
     "annotations": {"readOnlyHint": True}},
]
def send(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def text(t, err=False):
    return {"content": [{"type": "text", "text": t}], "isError": err}
for raw in sys.stdin:
    m = json.loads(raw)
    rid, meth, p = m.get("id"), m.get("method"), m.get("params") or {}
    if rid is None:
        if BAD and meth == "notifications/glassbox_unknown":
            send({"jsonrpc": "2.0", "id": None, "result": {}})
        continue
    out = {"jsonrpc": "2.0", "id": rid}
    if meth == "initialize":
        out["result"] = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}},
                         "serverInfo": {"name": "probe-fixture", "version": "1"}}
    elif meth == "ping":
        out["result"] = {}
    elif meth == "tools/list":
        if p.get("cursor"):
            out["error"] = {"code": -32602, "message": "bad cursor"}
        else:
            out["result"] = {"tools": TOOLS}
    elif meth == "tools/call":
        name, a = p.get("name"), p.get("arguments") or {}
        if name == "lookup":
            if BAD:
                out["result"] = text("Internal error", True)
            elif not isinstance(a.get("key"), str):
                out["result"] = text("key: required string", True)
            else:
                out["result"] = text("found")
        elif name == "fetch":
            if BAD:
                out["result"] = text('{"status": 401, "message": "unauthorized"}')
            elif "url" not in a:
                out["result"] = text("url is required", True)
            else:
                out["result"] = text("ok")
        elif name == "shot":
            out["result"] = text("png")
        elif name == "stats":
            n = "seven" if BAD else 7
            out["result"] = {**text(json.dumps({"n": n})), "structuredContent": {"n": n}}
        else:
            out["result" if BAD else "error"] = (
                text("ok") if BAD else {"code": -32602, "message": f"Unknown tool {name}"})
    else:
        out["error"] = {"code": -32603 if BAD else -32601, "message": "Method not found"}
    send(out)
"""


def _fixture(tmp_path: Path) -> Path:
    path = tmp_path / "fixture_server.py"
    path.write_text(SERVER)
    return path


def test_clean_server_has_only_the_schema_note(tmp_path: Path) -> None:
    report = run_probe(
        [sys.executable, str(_fixture(tmp_path)), "good"], trace_dir=tmp_path / "gb", timeout=10
    )
    assert report.server["name"] == "probe-fixture"
    assert report.tools == 4
    ids = sorted(f.id for f in report.findings)
    assert ids == ["schema_required_default_shot"], ids


def test_broken_server_findings_and_recorded_session(tmp_path: Path) -> None:
    report = run_probe(
        [sys.executable, str(_fixture(tmp_path)), "bad"], trace_dir=tmp_path / "gb", timeout=10
    )
    ids = {f.id for f in report.findings}
    expected = {
        "stdout_pollution",
        "unknown_method_code",
        "notification_reply",
        "unknown_tool_ok",
        "missing_vague_lookup",
        "wrong_type_vague_lookup",
        "error_as_success_fetch",
        "structured_mismatch_stats",
        "schema_required_default_shot",
    }
    assert expected <= ids, expected - ids
    assert report.count("bug") >= 5

    # Findings are part of the recorded session, so check/export carry them.
    assert report.session_jsonl and report.session_html
    session = load_session_jsonl(Path(report.session_jsonl))
    probe_checks = {c.id for c in session.preflight_checks if c.category == "probe"}
    assert "probe_error_as_success_fetch" in probe_checks
    assert (
        Path(report.session_html).read_text(encoding="utf-8").count("Failure reported as success")
    )


def test_startup_crash_and_missing_config_are_told_apart(tmp_path: Path) -> None:
    crash = tmp_path / "crash.py"
    crash.write_text("raise AttributeError(\"'Server' object has no attribute 'x'\")\n")
    needs_key = tmp_path / "key.py"
    needs_key.write_text(
        "import sys\nprint('Error: an API key is required via FOO_API_KEY', file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    r1 = run_probe([sys.executable, str(crash)], trace_dir=tmp_path / "gb", startup_timeout=20)
    r2 = run_probe([sys.executable, str(needs_key)], trace_dir=tmp_path / "gb", startup_timeout=20)
    assert [(f.id, f.severity) for f in r1.findings] == [("startup_crash", "bug")]
    assert "AttributeError" in r1.findings[0].detail
    assert [(f.id, f.severity) for f in r2.findings] == [("startup_config", "note")]


def test_cli_exit_codes_and_json(tmp_path: Path, capsys) -> None:
    server = str(_fixture(tmp_path))
    gb = str(tmp_path / "gb")
    base = ["--trace-dir", gb, "probe", "--timeout", "10"]
    assert main([*base, "--", sys.executable, server, "good"]) == 0
    assert main([*base, "--fail-on", "weak", "--", sys.executable, server, "good"]) == 1
    capsys.readouterr()
    assert main([*base, "--json", "--", sys.executable, server, "bad"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["summary"]["bug"] >= 5
    assert main([*base, "--fail-on", "never", "--", sys.executable, server, "bad"]) == 0


def test_wrap_keeps_exit_code_when_server_exits_first(tmp_path: Path) -> None:
    # The server quits while the client still holds stdin open; wrap used to
    # abort with "_enter_buffered_busy" (rc 134) instead of passing rc through.
    import subprocess

    server = tmp_path / "quit.py"
    server.write_text("import sys\nsys.stdin.readline()\nsys.exit(3)\n")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "mcp_glassbox.cli",
            "--trace-dir",
            str(tmp_path / "gb"),
            "wrap",
            "--",
            sys.executable,
            str(server),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    proc.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
    proc.stdin.flush()
    # Wait with stdin still open: closing it first would hide the original abort.
    rc = proc.wait(timeout=60)
    assert proc.stderr is not None
    err = proc.stderr.read()
    proc.stdin.close()
    assert rc == 3, err.decode()
    assert b"Fatal Python error" not in err


def test_launcher_failure_is_not_blamed_on_the_server(tmp_path: Path) -> None:
    launcher = tmp_path / "uvx_fail.py"
    launcher.write_text(
        "import sys\nprint('  x No solution found when resolving tool dependencies:', "
        "file=sys.stderr)\nsys.exit(1)\n"
    )
    report = run_probe([sys.executable, str(launcher)], trace_dir=tmp_path / "gb")
    assert [(f.id, f.severity) for f in report.findings] == [("launch_failed", "note")]


def test_unions_and_malformed_results(tmp_path: Path) -> None:
    from mcp_glassbox.probe import _matches, _wrong_value

    assert _wrong_value({"type": ["string", "integer"]}) == 3.5
    assert _wrong_value({"type": ["string", "null"]}) is None
    assert _wrong_value({"anyOf": [{"type": "string"}, {}]}) is None
    assert _matches(None, {"type": ["string", "null"]})
    assert not _matches(5, {"anyOf": [{"type": "string"}, {"type": "null"}]})

    server = tmp_path / "shape.py"
    server.write_text(
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    m = json.loads(raw)\n"
        "    if 'id' in m:\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': True}), flush=True)\n"
    )
    report = run_probe([sys.executable, str(server)], trace_dir=tmp_path / "gb", timeout=5)
    assert [f.id for f in report.findings] == ["initialize_shape"]
    assert report.session_jsonl


def test_secret_keys_are_redacted_in_evidence() -> None:
    from mcp_glassbox.probe import Finding

    check = Finding("x", "bug", "t", "d", response={"api_key": "sk-123", "ok": 1}).to_check()
    assert check.evidence["response"] == {"api_key": "<redacted>", "ok": 1}
