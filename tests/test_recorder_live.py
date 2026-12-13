from __future__ import annotations

import json
import re
import time
from pathlib import Path

from mcp_glassbox.html_report import render_session_html
from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import TraceSession, redact_session


def _events(rec: TraceRecorder) -> list[dict]:
    return [json.loads(x) for x in rec.jsonl_path.read_text(encoding="utf-8").splitlines()]


def test_steps_do_not_block_on_rendering_and_meta_is_deduplicated(tmp_path: Path) -> None:
    rec = TraceRecorder(server_name="s", trace_dir=tmp_path, render_interval=0.05)
    t0 = time.perf_counter()
    for i in range(200):
        with rec.step(f"call {i}"):
            pass
    per_step_ms = (time.perf_counter() - t0) * 1000 / 200
    assert per_step_ms < 5, per_step_ms  # rendering inline took ~20 ms per step

    deadline = time.time() + 5
    while not rec.html_path.exists() and time.time() < deadline:
        time.sleep(0.02)
    assert rec.html_path.exists(), "background render never ran"

    rec.set_prompt("why")
    rec.set_prompt("why")  # unchanged meta must not be written twice
    rec.finalize()
    metas = [e for e in _events(rec) if e["event"] == "session_meta"]
    prompts = [m["data"].get("user_prompt") for m in metas]
    assert prompts.count("why") == 2  # once from set_prompt, once with ended_at at finalize
    assert len(metas) <= 3
    assert sum(1 for e in _events(rec) if e["event"] == "step") >= 200


def test_report_is_live_until_finalize(tmp_path: Path) -> None:
    rec = TraceRecorder(server_name="s", trace_dir=tmp_path, render_interval=0.01)
    before = time.time()
    live = render_session_html(rec.session)
    m = re.search(r"window.__MCP_GLASSBOX_RENDERED_AT__ = (\d+);", live)
    assert m and before - 2 <= int(m.group(1)) <= time.time() + 2
    assert 'id="live-badge"' in live and "!DATA.ended_at" in live
    with rec.step("one"):
        pass
    html_path = rec.finalize()
    final = html_path.read_text(encoding="utf-8")
    data = json.loads(re.search(r"window.__MCP_GLASSBOX__ = (\{.*?\});\n", final).group(1))
    assert data["ended_at"]  # the page script turns live mode off when this is set


def test_windows_home_paths_are_redacted(tmp_path: Path) -> None:
    session = TraceSession(session_id="s")
    session.environment["cwd"] = r"C:\Users\alice\work\grid.nc"
    session.environment["posix"] = "/home/bob/x"
    blob = json.dumps(redact_session(session))
    assert "alice" not in blob and "bob" not in blob
    assert "<HOME>" in blob
