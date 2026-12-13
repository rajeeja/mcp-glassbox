"""mcp-glassbox: Local-first HTML Glassbox debugger & query history for MCP servers."""

from __future__ import annotations

from mcp_glassbox.diff import diff_sessions, render_diff_html
from mcp_glassbox.history import HistoryStore
from mcp_glassbox.html_report import render_index_html, render_session_html
from mcp_glassbox.recorder import TraceRecorder, default_trace_dir
from mcp_glassbox.schema import (
    CheckRecord,
    TimingBreakdown,
    TraceSession,
    TraceStep,
    redact_session,
    summarize_payload,
)

__version__ = "0.1.0"

__all__ = [
    "CheckRecord",
    "HistoryStore",
    "TimingBreakdown",
    "TraceRecorder",
    "TraceSession",
    "TraceStep",
    "__version__",
    "default_trace_dir",
    "diff_sessions",
    "redact_session",
    "render_diff_html",
    "render_index_html",
    "render_session_html",
    "summarize_payload",
]
