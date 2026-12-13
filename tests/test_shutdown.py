from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcp_glassbox.schema import load_session_jsonl

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

SLEEPY_SERVER = "import sys, time\nfor line in sys.stdin:\n    pass\ntime.sleep(60)\n"


def _wait_for(pred, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def _session(trace_dir: Path):
    [jsonl] = (trace_dir / "sessions").glob("*.jsonl")
    return load_session_jsonl(jsonl)


def test_wrap_finalizes_trace_on_sigterm(tmp_path: Path) -> None:
    server = tmp_path / "sleepy.py"
    server.write_text(SLEEPY_SERVER, encoding="utf-8")
    trace = tmp_path / "t"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcp_glassbox.cli", "--trace-dir", str(trace), "wrap", "--"]
        + [sys.executable, str(server)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _wait_for(lambda: any((trace / "sessions").glob("*.jsonl")) if trace.exists() else False)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=15)
    s = _session(trace)
    assert s.ended_at, "trace was not finalized"
    assert (trace / "sessions" / f"{s.session_id}.html").is_file()


def test_http_proxy_finalizes_trace_on_sigterm(tmp_path: Path) -> None:
    trace = tmp_path / "t"
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcp_glassbox.cli", "--trace-dir", str(trace), "proxy-http"]
        + ["--upstream", "http://127.0.0.1:9", "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _wait_for(lambda: any((trace / "sessions").glob("*.jsonl")) if trace.exists() else False)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=15)
    assert proc.returncode == 0, err
    assert _session(trace).ended_at
    assert "Traceback" not in err
