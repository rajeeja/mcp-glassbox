from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

from mcp_glassbox.cli import main
from mcp_glassbox.schema import load_session_jsonl
from mcp_glassbox.wire import Cassette, read_wire, serve_replay, to_har, wire_path_for

SERVER = """
import json, sys
for raw in sys.stdin:
    msg = json.loads(raw)
    rid = msg.get("id")
    if rid is None:
        continue
    m = msg.get("method")
    if m == "initialize":
        res = {"protocolVersion": "2025-11-25", "serverInfo": {"name": "calc", "version": "1"},
               "capabilities": {"tools": {}}}
    elif m == "tools/list":
        res = {"tools": [{"name": "add", "description": "Add two numbers.",
                          "inputSchema": {"type": "object"}}]}
    elif m == "tools/call":
        a = msg["params"]["arguments"]
        if a.get("a") == "boom":
            out = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "boom"}}
            sys.stdout.write(json.dumps(out) + "\\n"); sys.stdout.flush(); continue
        tok = (msg["params"].get("_meta") or {}).get("progressToken")
        if tok is not None:
            note = {"jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": tok, "progress": 1, "total": 1}}
            sys.stdout.write(json.dumps(note) + "\\n")
        res = {"content": [{"type": "text", "text": str(a["a"] + a["b"])}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\\n")
    sys.stdout.flush()
"""


def _call(i: int, a, b, token=None) -> dict:
    params: dict = {"name": "add", "arguments": {"a": a, "b": b, "api_key": "sk-WIRE-SECRET"}}
    if token is not None:
        params["_meta"] = {"progressToken": token}
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params}


def _record(tmp_path: Path, calls: list[dict]) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    server = tmp_path / "calc.py"
    server.write_text(SERVER, encoding="utf-8")
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        *calls,
    ]
    trace_dir = tmp_path / "traces"
    subprocess.run(
        [sys.executable, "-m", "mcp_glassbox.cli", "--trace-dir", str(trace_dir), "wrap", "--"]
        + [sys.executable, str(server)],
        input="".join(json.dumps(m) + "\n" for m in msgs),
        text=True,
        capture_output=True,
        timeout=60,
        check=True,
    )
    [jsonl] = (trace_dir / "sessions").glob("*.jsonl")
    return jsonl


def test_wire_log_is_exact_scrubbed_and_ignored_by_history(tmp_path: Path) -> None:
    jsonl = _record(tmp_path, [_call(3, 2, 3, token="p1")])
    wire = wire_path_for(jsonl)
    assert wire.name.endswith(".wire.ndjson")
    raw = wire.read_text(encoding="utf-8")
    assert "sk-WIRE-SECRET" not in raw
    recs = read_wire(wire)
    dirs = [(r["dir"], r["msg"].get("method") or r["msg"].get("id")) for r in recs]
    assert ("c2s", "notifications/initialized") in dirs
    assert ("s2c", "notifications/progress") in dirs
    assert recs[-1]["msg"]["result"]["content"][0]["text"] == "5"
    assert all(isinstance(r["t"], float) for r in recs)
    # The history index must not try to read the wire log as a session.
    assert main(["--trace-dir", str(jsonl.parent.parent), "list"]) == 0
    assert sum(1 for p in jsonl.parent.iterdir() if p.suffix == ".jsonl") == 1


def test_replay_answers_offline_with_new_ids_and_tokens(tmp_path: Path) -> None:
    jsonl = _record(tmp_path, [_call(3, 2, 3, token="p1"), _call(4, 10, 1)])
    records = read_wire(wire_path_for(jsonl))
    client = [
        {"jsonrpc": "2.0", "id": "a", "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": "b", "method": "tools/list", "params": {}},
        # Secrets are scrubbed in the recording, so match against the scrubbed form.
        {
            "jsonrpc": "2.0",
            "id": "c",
            "method": "tools/call",
            "params": {
                "name": "add",
                "arguments": {"a": 10, "b": 1, "api_key": "<redacted>"},
                "_meta": {"progressToken": 99},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": "e",
            "method": "tools/call",
            "params": {
                "name": "add",
                "arguments": {"a": 2, "b": 3, "api_key": "<redacted>"},
                "_meta": {"progressToken": "mine"},
            },
        },
        {"jsonrpc": "2.0", "id": "d", "method": "tools/call", "params": {"name": "nope"}},
    ]
    out = io.StringIO()
    serve_replay(records, io.StringIO("".join(json.dumps(m) + "\n" for m in client)), out)
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    by_id = {m.get("id"): m for m in lines if "id" in m}
    assert by_id["a"]["result"]["serverInfo"]["name"] == "calc"
    assert by_id["b"]["result"]["tools"][0]["name"] == "add"
    assert by_id["c"]["result"]["content"][0]["text"] == "11"
    assert by_id["d"]["error"]["code"] == -32601
    assert "no recorded response" in by_id["d"]["error"]["message"]
    progress = [m for m in lines if m.get("method") == "notifications/progress"]
    # Requests were pipelined, so progress for call 3 arrived after call 4 opened;
    # it must stay with call 3 (matched by token), not the most recent request.
    assert [p["params"]["progressToken"] for p in progress] == ["mine"]
    assert by_id["e"]["result"]["content"][0]["text"] == "5"
    assert len(lines) == 6  # 5 replies + 1 progress; the client notification got no reply


def test_cassette_attaches_progress_and_rewrites_token() -> None:
    records = [
        {"t": 0.0, "dir": "c2s", "msg": _call(7, 1, 1, token="orig")},
        {
            "t": 0.1,
            "dir": "s2c",
            "msg": {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {"progressToken": "orig", "progress": 1},
            },
        },
        {"t": 0.2, "dir": "s2c", "msg": {"jsonrpc": "2.0", "id": 7, "result": {"content": []}}},
    ]
    notes, resp = Cassette(records).answer(_call(42, 1, 1, token="new"))
    assert resp["id"] == 42
    assert notes[0]["params"]["progressToken"] == "new"
    assert records[1]["msg"]["params"]["progressToken"] == "orig"  # recording untouched
    notes, _ = Cassette(records).answer(_call(43, 1, 1))
    assert notes == []  # no token requested, so no stale progress


def test_har_export(tmp_path: Path, capsys) -> None:
    jsonl = _record(tmp_path, [_call(3, 2, 3), _call(4, "boom", 0)])
    har = to_har(load_session_jsonl(jsonl), read_wire(wire_path_for(jsonl)))
    entries = har["log"]["entries"]
    assert har["log"]["version"] == "1.2"
    assert [e["comment"] for e in entries] == [
        "initialize",
        "tools/list",
        "tools/call add",
        "tools/call add",
    ]
    assert entries[2]["response"]["status"] == 200
    assert entries[3]["response"]["status"] == 500
    assert all(e["time"] >= 0 for e in entries)

    out = tmp_path / "s.har"
    root = str(jsonl.parent.parent)
    assert main(["--trace-dir", root, "export-bundle", "latest", "--har", "-o", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["log"]["entries"]
    assert "sk-WIRE-SECRET" not in out.read_text(encoding="utf-8")


def test_check_command_gates_ci(tmp_path: Path, capsys) -> None:
    good = _record(tmp_path / "g", [_call(3, 2, 3)])
    bad = _record(tmp_path / "b", [_call(3, "boom", 0)])
    assert main(["check", str(good)]) == 0
    assert main(["check", str(bad)]) == 1
    assert "FAIL step" in capsys.readouterr().out
    assert main(["check", str(tmp_path / "missing.jsonl")]) == 2


def test_cassette_matches_progress_by_token_not_recency() -> None:
    def note(tok):
        return {
            "t": 0.0,
            "dir": "s2c",
            "msg": {"method": "notifications/progress", "params": {"progressToken": tok}},
        }

    records = [
        {"t": 0.0, "dir": "c2s", "msg": _call(1, 1, 1, token="one")},
        {"t": 0.0, "dir": "c2s", "msg": _call(2, 2, 2, token="two")},
        note("one"),
        {"t": 0.0, "dir": "s2c", "msg": {"id": 1, "result": {"content": []}}},
        {"t": 0.0, "dir": "s2c", "msg": {"id": 2, "result": {"content": []}}},
    ]
    cas = Cassette(records)
    assert len(cas.answer(_call(9, 1, 1, token="x"))[0]) == 1
    assert cas.answer(_call(9, 2, 2, token="y"))[0] == []


def test_default_demo_is_a_real_recording_with_findings(tmp_path: Path, capsys) -> None:
    assert main(["--trace-dir", str(tmp_path), "demo"]) == 0
    [jsonl] = (tmp_path / "sessions").glob("*.jsonl")
    s = load_session_jsonl(jsonl)
    assert s.user_prompt and s.final_answer and s.server_name == "notes-demo"
    checks = {c.id: c.status for c in s.preflight_checks}
    assert checks["lint_tool_poisoning"] == "warn" and checks["lint_tool_drift"] == "warn"
    assert any(st.caused_by_step_id for st in s.steps)
    assert wire_path_for(jsonl).is_file()
    assert main(["--trace-dir", str(tmp_path), "check", "latest"]) == 1
