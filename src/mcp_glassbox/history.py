"""SQLite-backed local history archive for sessions and individual LLM queries.

Zero external dependencies (uses Python stdlib ``sqlite3``). Keeps a fast
searchable history of every MCP session and every tool call / analysis ever
executed, synchronized with ``<trace_dir>/sessions/*.jsonl``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from mcp_glassbox.schema import TraceSession, default_home_dir, load_session_jsonl

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    ended_at TEXT,
    server_name TEXT NOT NULL,
    server_version TEXT,
    protocol_version TEXT,
    client_name TEXT,
    transport TEXT NOT NULL,
    total_steps INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    remote_hops INTEGER NOT NULL DEFAULT 0,
    refusals INTEGER NOT NULL DEFAULT 0,
    warnings INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    checks_passed INTEGER NOT NULL DEFAULT 0,
    checks_warned INTEGER NOT NULL DEFAULT 0,
    checks_failed INTEGER NOT NULL DEFAULT 0,
    total_duration_ms REAL NOT NULL DEFAULT 0.0,
    venues_json TEXT NOT NULL DEFAULT '[]',
    tools_used_json TEXT NOT NULL DEFAULT '[]',
    html_rel TEXT NOT NULL,
    user_prompt TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS queries (
    step_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    server_name TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    outcome TEXT,
    venue TEXT NOT NULL,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    intent TEXT,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '',
    caused_by_step_id TEXT,
    search_blob TEXT NOT NULL DEFAULT '',
    html_href TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sessions_created ON sessions(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_queries_started ON queries(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_queries_tool ON queries(tool_name);
CREATE INDEX IF NOT EXISTS idx_queries_status ON queries(status);
"""


class HistoryStore:
    """Persistent SQLite history of MCP sessions and individual tool queries."""

    def __init__(self, trace_dir: Path | str | None = None) -> None:
        self.trace_dir = Path(trace_dir) if trace_dir is not None else default_home_dir()
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.trace_dir / "history.sqlite"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
            if "user_prompt" not in cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN user_prompt TEXT NOT NULL DEFAULT ''")

    def upsert_session(self, session: TraceSession) -> None:
        """Index or update one session and all of its tool calls."""
        summary = session.recompute_summary()
        html_rel = f"sessions/{session.session_id}.html"
        tools_used = sorted({s.tool_name for s in session.steps if s.tool_name})

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO sessions (
                    session_id, created_at, ended_at, server_name, server_version,
                    protocol_version, client_name, transport, total_steps, tool_calls,
                    remote_hops, refusals, warnings, errors, checks_passed,
                    checks_warned, checks_failed, total_duration_ms,
                    venues_json, tools_used_json, html_rel, user_prompt
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.session_id,
                    session.created_at,
                    session.ended_at,
                    session.server_name,
                    session.server_version,
                    session.protocol_version,
                    session.client_name,
                    session.transport,
                    summary["total_steps"],
                    summary["tool_calls"],
                    summary["remote_hops"],
                    summary["refusals"],
                    summary["warnings"],
                    summary["errors"],
                    summary["checks_passed"],
                    summary["checks_warned"],
                    summary["checks_failed"],
                    summary["total_duration_ms"],
                    json.dumps(summary["venues"]),
                    json.dumps(tools_used),
                    html_rel,
                    session.user_prompt,
                ),
            )
            conn.execute("DELETE FROM queries WHERE session_id = ?", (session.session_id,))
            for step in session.steps:
                if step.kind != "tool_call" and not step.tool_name:
                    continue
                tool = step.tool_name or step.method or step.title
                intent = str((step.llm_decision or {}).get("intent") or "")
                args_json = json.dumps(step.arguments, sort_keys=True)
                search_blob = " ".join(
                    [
                        session.server_name,
                        session.user_prompt,
                        tool,
                        step.title,
                        step.status,
                        step.outcome or "",
                        step.venue,
                        intent,
                        step.summary,
                        args_json,
                        " ".join(step.warning_codes),
                        " ".join(step.reasoning),
                    ]
                ).lower()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO queries (
                        step_id, session_id, seq, started_at, server_name, tool_name,
                        title, status, outcome, venue, duration_ms, intent,
                        arguments_json, summary, caused_by_step_id, search_blob, html_href
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        step.step_id,
                        session.session_id,
                        step.seq,
                        step.started_at,
                        session.server_name,
                        tool,
                        step.title,
                        step.status,
                        step.outcome,
                        step.venue,
                        step.duration_ms,
                        intent,
                        args_json,
                        step.summary,
                        step.caused_by_step_id,
                        search_blob,
                        f"{html_rel}#{step.step_id}",
                    ),
                )

    def prune_missing(self) -> int:
        """Remove DB entries whose session HTML/JSONL files no longer exist on disk."""
        removed = 0
        with self._connect() as conn:
            rows = conn.execute("SELECT session_id, html_rel FROM sessions").fetchall()
            for row in rows:
                sid = row["session_id"]
                html_path = self.trace_dir / row["html_rel"]
                jsonl_path = self.trace_dir / "sessions" / f"{sid}.jsonl"
                if not html_path.exists() and not jsonl_path.exists():
                    conn.execute("DELETE FROM queries WHERE session_id = ?", (sid,))
                    conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
                    removed += 1
        return removed

    def sync_from_jsonl(self) -> int:
        """Scan ``<trace_dir>/sessions/*.jsonl`` and index any sessions."""
        self.prune_missing()
        sessions_dir = self.trace_dir / "sessions"
        if not sessions_dir.exists():
            return 0
        count = 0
        for jsonl in sorted(sessions_dir.glob("*.jsonl")):
            try:
                sess = load_session_jsonl(jsonl)
                self.upsert_session(sess)
                count += 1
            except Exception:
                continue
        return count

    def list_sessions(
        self,
        *,
        query: str | None = None,
        server: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM sessions WHERE 1=1"
        params: list[Any] = []
        if server:
            sql += " AND LOWER(server_name) LIKE ?"
            params.append(f"%{server.lower()}%")
        if query:
            q = f"%{query.lower()}%"
            sql += (
                " AND (LOWER(server_name) LIKE ? OR LOWER(session_id) LIKE ? "
                "OR LOWER(user_prompt) LIKE ? "
                "OR LOWER(tools_used_json) LIKE ? OR LOWER(venues_json) LIKE ? "
                "OR session_id IN (SELECT session_id FROM queries WHERE search_blob LIKE ?))"
            )
            params.extend([q, q, q, q, q, q])
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["venues"] = json.loads(item.pop("venues_json", "[]"))
            item["tools_used"] = json.loads(item.pop("tools_used_json", "[]"))
            out.append(item)
        return out

    def search_queries(
        self,
        *,
        query: str | None = None,
        tool: str | None = None,
        status: str | None = None,
        venue: str | None = None,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM queries WHERE 1=1"
        params: list[Any] = []
        if query:
            sql += " AND search_blob LIKE ?"
            params.append(f"%{query.lower()}%")
        if tool:
            sql += " AND LOWER(tool_name) = ?"
            params.append(tool.lower())
        if status:
            sql += " AND LOWER(status) = ?"
            params.append(status.lower())
        if venue:
            sql += " AND LOWER(venue) LIKE ?"
            params.append(f"%{venue.lower()}%")
        sql += " ORDER BY started_at DESC, seq DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["arguments"] = json.loads(item.pop("arguments_json", "{}"))
            item.pop("search_blob", None)
            out.append(item)
        return out
