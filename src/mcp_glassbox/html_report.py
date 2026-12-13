"""Self-contained interactive HTML Glassbox debugger and searchable history archive.

Zero external CSS/JS/CDN dependencies: every generated ``.html`` file opens
directly via ``file://`` or through ``mcp-glassbox ui`` on any machine,
including air-gapped HPC environments.
"""

from __future__ import annotations

import base64
import html
import json
import time
from pathlib import Path
from typing import Any

from mcp_glassbox.history import HistoryStore
from mcp_glassbox.schema import TraceSession, TraceStep, redact_session


def externalize_artifacts(session: TraceSession, trace_dir: Path) -> int:
    """Save inline base64 image artifacts to ``<trace_dir>/artifacts/<session_id>/``.

    Replaces large ``data_uri`` strings in ``step.artifacts`` with relative paths
    (``src: "../artifacts/<session_id>/..."``) so both ``.jsonl`` and ``.html``
    remain fast and lightweight even for plot-heavy sessions.
    """
    return sum(
        externalize_step_artifacts(step, session.session_id, trace_dir) for step in session.steps
    )


def externalize_step_artifacts(step: TraceStep, session_id: str, trace_dir: Path) -> int:
    """Externalize the inline image artifacts of a single step (see ``externalize_artifacts``)."""
    written = 0
    art_dir = trace_dir / "artifacts" / session_id
    for idx, art in enumerate(step.artifacts):
        if art.get("type") != "image":
            continue
        data_uri = art.get("data_uri")
        if not isinstance(data_uri, str) or ";base64," not in data_uri:
            continue
        header, b64 = data_uri.split(";base64,", 1)
        mime = art.get("mime_type") or header.replace("data:", "") or "image/png"
        ext = "png" if "png" in mime else ("jpg" if "jpeg" in mime or "jpg" in mime else "bin")
        fname = f"{step.step_id}_{idx}.{ext}"
        try:
            art_dir.mkdir(parents=True, exist_ok=True)
            (art_dir / fname).write_bytes(base64.b64decode(b64))
        except Exception:
            continue
        rel = f"artifacts/{session_id}/{fname}"
        art["artifact_rel"] = rel
        art["src"] = f"../{rel}"
        art.pop("data_uri", None)
        written += 1
    return written


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for embedding inside an HTML ``<script>`` tag."""
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _infer_goal_text(session: TraceSession) -> str:
    """Build an honest plain-English session goal from observed MCP tool calls."""
    tool_steps = [s for s in session.steps if s.kind == "tool_call"]
    if not tool_steps:
        return (
            f"Connected to {session.server_name} over {session.transport} and completed "
            f"startup / tool discovery (no tool calls recorded)."
        )

    parts: list[str] = []
    seen: set[str] = set()
    for s in tool_steps:
        name = s.tool_name or s.title
        args = s.arguments or {}
        if name == "endpoint":
            action = args.get("action", "status")
            ep = args.get("endpoint")
            phrase = f"checked remote endpoint {ep or 'status'} ({action})"
        elif name == "compute":
            stat = args.get("statistic", "statistic")
            grid = args.get("grid_path") or args.get("data_path")
            phrase = f"computed `{stat}`" + (f" on `{grid}`" if grid else "")
        else:
            key_hint = next(
                (
                    f"{k}={v}"
                    for k, v in args.items()
                    if isinstance(v, (str, int, float)) and len(str(v)) <= 48
                ),
                "",
            )
            phrase = f"called `{name}`" + (f" ({key_hint})" if key_hint else "")
        if phrase not in seen:
            seen.add(phrase)
            parts.append(phrase)

    joined = ", then ".join(parts[:4])
    if len(parts) > 4:
        joined += f", plus {len(parts) - 4} more step(s)"
    return f"Using {session.server_name}, the AI {joined}."


_CSS = """
:root {
  --bg: #f4f7fb;
  --panel: #ffffff;
  --panel-2: #f8fafc;
  --border: #dce3ec;
  --text: #141c26;
  --muted: #5b6878;
  --spine: #cfd9e6;

  --blue: #1d6fe2;
  --blue-bg: #eef5ff;
  --blue-border: #bfd8ff;

  --teal: #0b8793;
  --teal-bg: #ebfafb;
  --teal-border: #9fe3e8;

  --purple: #7c3aed;
  --purple-bg: #f5f0ff;
  --purple-border: #d5c2ff;

  --green: #15803d;
  --green-bg: #ecfdf3;
  --green-border: #a7e8c0;

  --amber: #b45309;
  --amber-bg: #fff8eb;
  --amber-border: #fbd38d;

  --red: #c81e1e;
  --red-bg: #fef2f2;
  --red-border: #fecaca;

  --slate: #475569;
  --slate-bg: #f1f5f9;
  --slate-border: #cbd5e1;

  --code-bg: #0f172a;
  --code-text: #e2e8f0;
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}

@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b1017;
    --panel: #131a24;
    --panel-2: #192230;
    --border: #263244;
    --text: #e8eef6;
    --muted: #93a4b8;
    --spine: #2a394e;

    --blue: #60a5fa;
    --blue-bg: rgba(59, 130, 246, 0.14);
    --blue-border: rgba(96, 165, 250, 0.36);

    --teal: #2dd4bf;
    --teal-bg: rgba(20, 184, 166, 0.14);
    --teal-border: rgba(45, 212, 191, 0.36);

    --purple: #c084fc;
    --purple-bg: rgba(168, 85, 247, 0.15);
    --purple-border: rgba(192, 132, 252, 0.38);

    --green: #4ade80;
    --green-bg: rgba(34, 197, 94, 0.14);
    --green-border: rgba(74, 222, 128, 0.36);

    --amber: #fbbf24;
    --amber-bg: rgba(245, 158, 11, 0.14);
    --amber-border: rgba(251, 191, 36, 0.38);

    --red: #f87171;
    --red-bg: rgba(239, 68, 68, 0.15);
    --red-border: rgba(248, 113, 113, 0.38);

    --slate: #94a3b8;
    --slate-bg: rgba(148, 163, 184, 0.12);
    --slate-border: rgba(148, 163, 184, 0.28);

    --code-bg: #090d13;
    --code-text: #dbe6f5;
  }
}

* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: var(--sans);
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
  font-size: 14.5px;
}

.topbar {
  background: var(--panel);
  border-bottom: 1px solid var(--border);
  padding: 12px 24px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  position: sticky;
  top: 0;
  z-index: 20;
}
.brand { display: flex; align-items: center; gap: 10px; }
.live-badge {
  color: #fff; background: #d33; border-radius: 999px; padding: 3px 10px;
  font-size: 12px; font-weight: 700; letter-spacing: .04em; align-self: center;
  animation: live-pulse 1.6s ease-in-out infinite;
}
@keyframes live-pulse { 50% { opacity: .55; } }
.brand-badge {
  background: linear-gradient(135deg, var(--blue), var(--purple));
  color: #fff;
  font-weight: 700;
  font-family: var(--mono);
  font-size: 12px;
  padding: 4px 10px;
  border-radius: 7px;
  letter-spacing: .02em;
}
.brand-title { font-weight: 700; font-size: 16px; }
.brand-sub { color: var(--muted); font-size: 12px; font-family: var(--mono); }

.actions { display: flex; gap: 8px; flex-wrap: wrap; }
button, .btn {
  background: var(--panel-2);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 6px 12px;
  font-size: 12.5px;
  font-weight: 550;
  cursor: pointer;
  text-decoration: none;
  font-family: var(--sans);
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
button:hover, .btn:hover { border-color: var(--blue); color: var(--blue); }

.container {
  max-width: 1040px;
  margin: 0 auto;
  padding: 22px 20px 64px;
}

/* Semantic Pills */
.pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 650;
  font-family: var(--mono);
  white-space: nowrap;
}
.pill-blue, .pill-llm { background: var(--blue-bg); color: var(--blue); border: 1px solid var(--blue-border); }
.pill-teal, .pill-remote { background: var(--teal-bg); color: var(--teal); border: 1px solid var(--teal-border); }
.pill-purple, .pill-refusal { background: var(--purple-bg); color: var(--purple); border: 1px solid var(--purple-border); }
.pill-green, .pill-pass, .pill-ok { background: var(--green-bg); color: var(--green); border: 1px solid var(--green-border); }
.pill-amber, .pill-warn, .pill-warning { background: var(--amber-bg); color: var(--amber); border: 1px solid var(--amber-border); }
.pill-red, .pill-fail, .pill-error { background: var(--red-bg); color: var(--red); border: 1px solid var(--red-border); }
.pill-slate, .pill-info { background: var(--slate-bg); color: var(--slate); border: 1px solid var(--slate-border); }

/* 1. Hero Goal / Prompt Banner */
.hero {
  background: linear-gradient(135deg, var(--blue-bg), var(--panel) 65%);
  border: 1.5px solid var(--blue-border);
  border-radius: 14px;
  padding: 20px 22px;
  box-shadow: 0 4px 18px rgba(0, 0, 0, 0.04);
}
.hero-kicker {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}
.answer-box {
  margin: 12px 0 4px; padding: 12px 14px; border-radius: 10px;
  background: #eff6ff; border: 1px solid #bfdbfe;
}
.answer-kicker { font-size: 11px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; color: #1d4ed8; margin-bottom: 4px; }
.answer-text { white-space: pre-wrap; font-size: 14px; line-height: 1.5; color: #0f172a; }
.hero-prompt {
  font-size: 18px;
  font-weight: 650;
  line-height: 1.45;
  margin: 0;
  color: var(--text);
}
.hero-note {
  font-size: 12px;
  color: var(--muted);
  margin-top: 6px;
}
.outcome-banner {
  margin-top: 14px;
  padding: 10px 14px;
  border-radius: 9px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 13.5px;
  font-weight: 550;
}
.outcome-banner.tone-green { background: var(--green-bg); border: 1px solid var(--green-border); color: var(--green); }
.outcome-banner.tone-amber { background: var(--amber-bg); border: 1px solid var(--amber-border); color: var(--amber); }
.outcome-banner.tone-red { background: var(--red-bg); border: 1px solid var(--red-border); color: var(--red); }

/* Section headers */
.block { margin-top: 24px; }
.block-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 10px;
}
.block-title {
  font-size: 12.5px;
  text-transform: uppercase;
  letter-spacing: .06em;
  font-weight: 700;
  color: var(--muted);
  margin: 0;
}

/* 2. Preflight Checklist */
.check-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 10px;
}
.check-tile {
  background: var(--panel);
  border: 1px solid var(--border);
  border-left: 4px solid var(--slate);
  border-radius: 10px;
  padding: 11px 13px;
}
.check-tile.status-pass { border-left-color: var(--green); background: linear-gradient(90deg, var(--green-bg), var(--panel) 32%); }
.check-tile.status-warn { border-left-color: var(--amber); background: linear-gradient(90deg, var(--amber-bg), var(--panel) 32%); }
.check-tile.status-fail { border-left-color: var(--red); background: linear-gradient(90deg, var(--red-bg), var(--panel) 32%); }
.check-tile.status-info { border-left-color: var(--blue); }
.check-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.check-name { font-weight: 650; font-size: 13.5px; }
.check-detail { font-size: 12.5px; color: var(--muted); margin-top: 4px; word-break: break-word; }

/* Filter toolbar */
.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  align-items: center;
  margin-bottom: 14px;
}
.filter-btn.active, .tab-btn.active {
  background: var(--blue);
  border-color: var(--blue);
  color: #fff;
}
.search {
  flex: 1;
  min-width: 190px;
  background: var(--panel);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 7px 12px;
  font-size: 13px;
}

/* 3. Top-Down Story Spine */
.timeline {
  position: relative;
  padding-left: 38px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.timeline::before {
  content: "";
  position: absolute;
  left: 14px;
  top: 14px;
  bottom: 14px;
  width: 3px;
  background: var(--spine);
  border-radius: 99px;
}

.story-node {
  position: relative;
  scroll-margin-top: 76px;
}
.node-dot {
  position: absolute;
  left: -38px;
  top: 14px;
  width: 30px;
  height: 30px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-family: var(--mono);
  font-size: 12.5px;
  font-weight: 700;
  color: #fff;
  box-shadow: 0 0 0 4px var(--bg);
}
.tone-slate .node-dot { background: var(--slate); }
.tone-blue .node-dot { background: var(--blue); }
.tone-teal .node-dot { background: var(--teal); }
.tone-purple .node-dot { background: var(--purple); }
.tone-green .node-dot { background: var(--green); }
.tone-amber .node-dot { background: var(--amber); }
.tone-red .node-dot { background: var(--red); }

.step-card {
  background: var(--panel);
  border: 1.5px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
  transition: box-shadow .15s, border-color .15s;
}
.story-node.highlight .step-card {
  border-color: var(--blue);
  box-shadow: 0 0 0 3px var(--blue-bg);
}
.tone-teal .step-card { border-color: var(--teal-border); }
.tone-purple .step-card { border-color: var(--purple-border); }
.tone-green .step-card { border-color: var(--green-border); }
.tone-amber .step-card { border-color: var(--amber-border); }
.tone-red .step-card { border-color: var(--red-border); }

.step-banner {
  padding: 11px 16px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  border-bottom: 1px solid var(--border);
  cursor: pointer;
  user-select: none;
}
.step-card.collapsed .step-banner {
  border-bottom: none;
}
.step-card.collapsed .step-body {
  display: none;
}
.chevron {
  display: inline-block;
  font-size: 11px;
  color: var(--muted);
  transition: transform .15s;
  margin-right: 4px;
}
.step-card.collapsed .chevron {
  transform: rotate(-90deg);
}
.collapsed-preview {
  display: none;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--muted);
  font-family: var(--mono);
  margin-left: 6px;
}
.step-card.collapsed .collapsed-preview {
  display: inline;
}
.lat-wrap {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--mono);
  font-size: 12px;
}
.lat-track {
  width: 68px;
  height: 7px;
  background: rgba(100, 116, 139, 0.16);
  border-radius: 99px;
  overflow: hidden;
  display: inline-block;
}
.lat-fill {
  height: 100%;
  border-radius: 99px;
  background: var(--blue);
}
.lat-fill.hot { background: var(--amber); }
.lat-fill.err { background: var(--red); }
.lat-fill.remote { background: var(--teal); }
.compare-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 14px;
  margin-bottom: 14px;
}
.compare-bar select {
  padding: 6px 10px;
  border-radius: 7px;
  border: 1px solid var(--border);
  background: var(--panel-2);
  color: var(--text);
  font-family: var(--mono);
  font-size: 12.5px;
}
.compare-panel {
  background: var(--panel);
  border: 1.5px solid var(--blue-border);
  border-radius: 12px;
  padding: 16px;
  margin-bottom: 18px;
}
.tone-slate .step-banner { background: var(--slate-bg); }
.tone-blue .step-banner { background: var(--blue-bg); }
.tone-teal .step-banner { background: var(--teal-bg); }
.tone-purple .step-banner { background: var(--purple-bg); }
.tone-green .step-banner { background: var(--green-bg); }
.tone-amber .step-banner { background: var(--amber-bg); }
.tone-red .step-banner { background: var(--red-bg); }

.step-headline {
  font-weight: 700;
  font-size: 14.5px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.step-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-family: var(--mono);
  font-size: 12px;
  color: var(--muted);
}

.step-body { padding: 14px 16px; }
.human-lead {
  font-size: 14.5px;
  margin: 0 0 12px;
  color: var(--text);
}

/* Two-pane comparison inside each tool call card */
.two-col {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px;
}
@media (max-width: 780px) {
  .two-col { grid-template-columns: 1fr; }
}
.mini-box {
  border-radius: 9px;
  padding: 11px 13px;
  border: 1px solid var(--border);
  background: var(--panel-2);
}
.mini-box.box-ai { border-top: 3px solid var(--blue); }
.mini-box.box-srv { border-top: 3px solid var(--green); }
.mini-box.box-remote { border-top: 3px solid var(--teal); }
.mini-box.box-refusal { border-top: 3px solid var(--purple); }
.mini-title {
  font-size: 11.5px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: .04em;
  margin-bottom: 6px;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.box-ai .mini-title { color: var(--blue); }
.box-srv .mini-title { color: var(--green); }
.box-remote .mini-title { color: var(--teal); }
.box-refusal .mini-title { color: var(--purple); }

.arg-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.arg-chip {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 3px 8px;
  font-family: var(--mono);
  font-size: 12px;
  word-break: break-all;
}
.arg-chip strong { color: var(--blue); }

.out-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.out-chip {
  background: var(--panel);
  border: 1px solid var(--green-border);
  border-radius: 6px;
  padding: 3px 8px;
  font-family: var(--mono);
  font-size: 12px;
  word-break: break-all;
}
.out-chip strong { color: var(--green); }
.box-remote .out-chip { border-color: var(--teal-border); }
.box-remote .out-chip strong { color: var(--teal); }
.box-refusal .out-chip { border-color: var(--purple-border); }
.box-refusal .out-chip strong { color: var(--purple); }

.warn-callout {
  margin-top: 8px;
  background: var(--amber-bg);
  border: 1px solid var(--amber-border);
  border-radius: 7px;
  padding: 7px 10px;
  font-size: 12.5px;
  color: var(--amber);
  font-weight: 600;
}

.artifact-img {
  margin-top: 10px;
  border-radius: 9px;
  border: 1px solid var(--border);
  max-width: 100%;
  max-height: 320px;
  display: block;
  background: #fff;
}

/* Compact clickable Step Map for long sessions */
.step-map {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px 12px;
  margin-bottom: 14px;
}
.map-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  font-family: var(--mono);
  text-decoration: none;
  border: 1px solid var(--border);
  background: var(--panel-2);
  color: var(--text);
  cursor: pointer;
}
.map-chip:hover { border-color: var(--blue); color: var(--blue); }
.map-chip.tone-green { background: var(--green-bg); border-color: var(--green-border); color: var(--green); }
.map-chip.tone-teal { background: var(--teal-bg); border-color: var(--teal-border); color: var(--teal); }
.map-chip.tone-purple { background: var(--purple-bg); border-color: var(--purple-border); color: var(--purple); }
.map-chip.tone-amber { background: var(--amber-bg); border-color: var(--amber-border); color: var(--amber); }
.map-chip.tone-red { background: var(--red-bg); border-color: var(--red-border); color: var(--red); }

.setup-strip {
  background: var(--green-bg);
  border: 1px solid var(--green-border);
  border-radius: 10px;
  padding: 9px 14px;
  margin-bottom: 14px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 13px;
}

.diff-callout {
  margin-top: 8px;
  background: var(--green-bg);
  border: 1px solid var(--green-border);
  border-radius: 7px;
  padding: 7px 10px;
  font-family: var(--mono);
  font-size: 12px;
}
.diff-add { color: var(--green); font-weight: 700; }
.diff-chg { color: var(--amber); font-weight: 700; }
.diff-rem { color: var(--red); font-weight: 700; }

.repair-callout {
  margin-top: 8px;
  background: var(--purple-bg);
  border: 1px solid var(--purple-border);
  border-radius: 7px;
  padding: 8px 11px;
  font-size: 13px;
  color: var(--text);
}
.route-callout {
  margin-top: 8px;
  background: var(--teal-bg);
  border: 1px solid var(--teal-border);
  border-radius: 7px;
  padding: 7px 10px;
  font-size: 12.5px;
}

.bullet-list { margin: 4px 0 0; padding-left: 18px; font-size: 13.5px; }
.bullet-list li { margin-bottom: 4px; }

.check-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}

/* Stacked timing bar */
.timing-wrap { margin-top: 10px; }
.timing-bar {
  height: 10px;
  border-radius: 99px;
  background: var(--slate-bg);
  overflow: hidden;
  display: flex;
  margin-bottom: 5px;
}
.t-dispatch { background: #64748b; }
.t-queue { background: #f59e0b; }
.t-cold { background: #a855f7; }
.t-compute { background: #22c55e; }
.t-serial { background: #3b82f6; }
.timing-labels {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  font-size: 11.5px;
  font-family: var(--mono);
  color: var(--muted);
}
.dot { width: 8px; height: 8px; border-radius: 2px; display: inline-block; margin-right: 4px; }

/* Collapsible technical drawer */
details {
  margin-top: 10px;
  border-top: 1px dashed var(--border);
  padding-top: 8px;
}
details summary {
  cursor: pointer;
  color: var(--muted);
  font-size: 12.5px;
  font-weight: 600;
  user-select: none;
}
details summary:hover { color: var(--blue); }
pre {
  background: var(--code-bg);
  color: var(--code-text);
  border-radius: 8px;
  padding: 10px 12px;
  overflow-x: auto;
  font-family: var(--mono);
  font-size: 11.5px;
  margin: 6px 0 0;
  white-space: pre-wrap;
  word-break: break-word;
}

/* 4. Final Result Card */
.result-card {
  background: linear-gradient(135deg, var(--green-bg), var(--panel) 55%);
  border: 2px solid var(--green-border);
  border-radius: 14px;
  padding: 18px 20px;
}
.result-card.tone-red {
  background: linear-gradient(135deg, var(--red-bg), var(--panel) 55%);
  border-color: var(--red-border);
}
.result-card.tone-purple {
  background: linear-gradient(135deg, var(--purple-bg), var(--panel) 55%);
  border-color: var(--purple-border);
}
.metric-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(185px, 1fr));
  gap: 10px;
  margin-top: 12px;
}
.metric-tile {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 10px 12px;
}
.metric-label {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: .04em;
  color: var(--muted);
}
.metric-val {
  font-size: 16px;
  font-weight: 700;
  font-family: var(--mono);
  margin-top: 3px;
  word-break: break-word;
}

/* Index / History Archive tables */
.stats-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}
.stat-card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-top: 3px solid var(--blue);
  border-radius: 10px;
  padding: 12px 14px;
}
.stat-card.c-teal { border-top-color: var(--teal); }
.stat-card.c-purple { border-top-color: var(--purple); }
.stat-card.c-green { border-top-color: var(--green); }
.stat-label { font-size: 11.5px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
.stat-value { font-size: 22px; font-weight: 700; font-family: var(--mono); margin-top: 2px; }

.table-card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow-x: auto;
}
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td {
  text-align: left;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}
th { color: var(--muted); font-weight: 700; font-size: 11px; text-transform: uppercase; background: var(--panel-2); }
tr:hover td { background: var(--blue-bg); }
.hint { font-size: 12px; color: var(--muted); font-family: var(--mono); }
.empty { color: var(--muted); padding: 28px; text-align: center; }
"""

_SESSION_JS = r"""
const DATA = window.__MCP_GLASSBOX__;
const REDACTED = window.__MCP_GLASSBOX_REDACTED__;
const INFERRED_GOAL = window.__MCP_GLASSBOX_GOAL__;

let activeFilter = "all";
let searchQuery = "";
let showSetup = false;
const collapsedSteps = new Set();

function initAccordionDefaults() {
  const toolSteps = (DATA.steps || []).filter(s => s.kind === "tool_call");
  if (toolSteps.length <= 5) return;
  const lastId = toolSteps[toolSteps.length - 1].step_id;
  const hashId = (window.location.hash || "").replace(/^#/, "");
  const totalMs = Math.max(1, (DATA.summary && DATA.summary.total_duration_ms) || 1);
  for (const s of toolSteps) {
    const hasImg = (s.artifacts || []).some(a => a.type === "image");
    const isImportant =
      s.step_id === lastId ||
      s.step_id === hashId ||
      s.status !== "ok" ||
      Boolean(s.caused_by_step_id) ||
      (s.venue && s.venue !== "local") ||
      hasImg ||
      ((s.duration_ms || 0) / totalMs) >= 0.25;
    if (!isImportant) {
      collapsedSteps.add(s.step_id);
    }
  }
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtMs(ms) {
  if (ms == null || isNaN(ms)) return "—";
  if (ms >= 1000) return (ms / 1000).toFixed(2) + " s";
  return Number(ms).toFixed(1) + " ms";
}

function shortPath(s) {
  const str = String(s ?? "");
  if (str.includes("/") && str.length > 42) {
    const parts = str.split("/").filter(Boolean);
    if (parts.length >= 2) return `…/${parts[parts.length - 2]}/${parts[parts.length - 1]}`;
  }
  return str;
}

function fmtValue(v) {
  if (typeof v === "boolean") return v ? "Yes" : "No";
  if (typeof v === "number") {
    if (Math.abs(v) >= 1e7 || (Math.abs(v) > 0 && Math.abs(v) < 1e-3)) {
      return v.toExponential(4);
    }
    return Number.isInteger(v) ? v.toLocaleString() : Number(v.toFixed(4)).toString();
  }
  if (v && typeof v === "object") return JSON.stringify(v);
  return shortPath(v ?? "—");
}

function humanKey(k) {
  return String(k).replace(/_/g, " ").replace(/\b\w/g, c => c.toUpperCase());
}

function statusPill(status) {
  const s = (status || "info").toLowerCase();
  const labelMap = {
    ok: "succeeded",
    pass: "passed",
    warn: "warning",
    warning: "warning",
    fail: "failed",
    error: "error",
    refusal: "guardrail refusal",
  };
  return `<span class="pill pill-${esc(s)}">${esc(labelMap[s] || s)}</span>`;
}

function stepTone(s) {
  if (s.status === "error") return "red";
  if (s.status === "refusal") return "purple";
  if (s.status === "warning") return "amber";
  if (["handshake", "discovery", "preflight"].includes(s.phase) && s.kind !== "tool_call") return "slate";
  if (s.venue && s.venue !== "local") return "teal";
  if (s.kind === "tool_call") return "green";
  return "blue";
}

function renderHero() {
  const host = document.getElementById("hero-box");
  const summary = DATA.summary || {};
  const hasPrompt = Boolean((DATA.user_prompt || "").trim());
  const promptText = hasPrompt ? DATA.user_prompt : INFERRED_GOAL;
  const kickerBadge = hasPrompt
    ? `<span class="pill pill-blue">User Prompt</span>`
    : `<span class="pill pill-blue">Session Goal (inferred from MCP calls)</span>`;
  const note = hasPrompt
    ? ""
    : `<div class="hero-note">Standard MCP servers do not receive your raw chat prompt; Glassbox summarizes what happened from the actual tool calls (pass <code>MCP_GLASSBOX_PROMPT</code> or <code>rec.set_prompt()</code> to record the verbatim prompt).</div>`;

  const venues = (summary.venues || []).filter(v => v && v !== "local");
  const venueNote = venues.length ? `Ran remotely on <strong>${esc(venues.join(", "))}</strong>` : "Ran locally";
  const refusalNote = summary.refusals
    ? ` · <strong>${summary.refusals}</strong> scientific guardrail triggered &amp; handled`
    : "";
  const errNote = summary.errors ? ` · <strong>${summary.errors}</strong> error(s)` : "";
  const tone = summary.errors ? "tone-red" : (summary.warnings ? "tone-amber" : "tone-green");
  const leadWord = summary.errors ? "Finished with errors" : "Completed";

  host.innerHTML = `
    <div class="hero-kicker">
      ${kickerBadge}
      <span class="hint">${esc(DATA.server_name)} ${esc(DATA.server_version || "")} · ${esc(DATA.transport)} · ${esc(DATA.created_at)}</span>
    </div>
    <p class="hero-prompt">${esc(promptText)}</p>
    ${note}
    <div class="outcome-banner ${tone}">
      <span>${leadWord} in <strong>${fmtMs(summary.total_duration_ms)}</strong> across ${summary.total_steps || 0} steps · ${venueNote}${refusalNote}${errNote}</span>
      <span class="hint" style="color:inherit;">${summary.checks_passed || 0} checks passed${summary.checks_warned ? ` · ${summary.checks_warned} warning` : ""}${summary.checks_failed ? ` · ${summary.checks_failed} failed` : ""}</span>
    </div>
  `;
}

function renderPreflight() {
  const host = document.getElementById("preflight-grid");
  const checks = DATA.preflight_checks || [];
  if (!checks.length) {
    host.innerHTML = `<div class="empty">No preflight checks recorded.</div>`;
    return;
  }
  host.innerHTML = checks.map(c => `
    <div class="check-tile status-${esc(c.status)}">
      <div class="check-top">
        <span class="check-name">${esc(c.label || c.id)}</span>
        ${statusPill(c.status)}
      </div>
      <div class="check-detail">${esc(c.detail || c.category)}</div>
      ${c.repair ? `<div style="margin-top:5px;font-size:12px;color:var(--amber);"><strong>Fix:</strong> ${esc(c.repair)}</div>` : ""}
      ${c.evidence && Object.keys(c.evidence).length ? `
        <details>
          <summary>View evidence</summary>
          <pre>${esc(JSON.stringify(c.evidence, null, 2))}</pre>
        </details>` : ""}
    </div>
  `).join("");
}

function timingHtml(step) {
  const t = step.timing || {};
  const segs = [
    ["Dispatch", "t-dispatch", t.dispatch_ms],
    ["Queue Wait", "t-queue", t.queue_wait_ms],
    ["Cold Start", "t-cold", t.cold_start_ms],
    ["Compute", "t-compute", t.compute_ms],
    ["Serialization", "t-serial", t.serialization_ms],
  ].filter(([, , v]) => typeof v === "number" && v > 0);
  if (!segs.length) return "";
  const sum = segs.reduce((a, [, , v]) => a + v, 0);
  return `
    <div class="timing-wrap">
      <div class="timing-bar">
        ${segs.map(([lbl, cls, v]) => `<div class="${cls}" style="width:${Math.max(3, (v / sum) * 100)}%" title="${lbl}: ${fmtMs(v)}"></div>`).join("")}
      </div>
      <div class="timing-labels">
        ${segs.map(([lbl, cls, v]) => `<span><span class="dot ${cls}"></span>${lbl} ${fmtMs(v)}</span>`).join("")}
      </div>
    </div>
  `;
}

function renderArgChips(args) {
  const entries = Object.entries(args || {});
  if (!entries.length) return `<div class="hint">No arguments passed.</div>`;
  return `<div class="arg-chips">${entries.map(([k, v]) =>
    `<span class="arg-chip" title="${esc(String(v ?? ""))}"><strong>${esc(k)}</strong> = ${esc(fmtValue(v))}</span>`
  ).join("")}</div>`;
}

function renderKeyOutputs(step) {
  const res = step.result_summary || {};
  const skip = new Set([
    "status",
    "outcome",
    "top_level_keys",
    "physically_interpretable",
    "operation",
    "error_code",
    "area_units",
    "units",
    "image_delivery",
    "truncated",
  ]);
  const priority = [
    "total_area",
    "zonal_mean_values",
    "lat_bins",
    "value",
    "mean",
    "min",
    "max",
    "mean_area",
    "mean_face_area",
    "n_face_retained",
    "n_face_source",
    "target_n_face",
    "n_face",
    "n_node",
    "n_edge",
    "total_files",
    "output_path",
    "artifact_path",
    "render_mode",
    "format",
    "default_endpoint",
  ];
  const rank = k => {
    const idx = priority.indexOf(k);
    return idx === -1 ? 999 : idx;
  };
  const units = res.area_units || res.units || "";
  const items = [];
  for (const [k, v] of Object.entries(res).sort(([a], [b]) => rank(a) - rank(b))) {
    if (skip.has(k) || v == null || typeof v === "object") continue;
    let display = fmtValue(v);
    if (k.includes("area") && units && !k.includes("units")) {
      display = `${display} ${units}`;
    }
    items.push([k, display, String(v)]);
  }
  if (!items.length) return "";
  return `
    <div style="font-size:11px;text-transform:uppercase;color:var(--muted);margin-top:9px;font-weight:700;">Key Output</div>
    <div class="out-grid">
      ${items.slice(0, 6).map(([k, disp, raw]) =>
        `<span class="out-chip" title="${esc(raw)}"><strong>${esc(humanKey(k))}</strong>: ${esc(disp)}</span>`
      ).join("")}
    </div>
  `;
}

function renderArtifacts(step) {
  const arts = step.artifacts || [];
  if (!arts.length) return "";
  return arts.map(a => {
    const imgSrc = a.src || a.data_uri;
    if (a.type === "image" && imgSrc) {
      return `<img class="artifact-img" src="${esc(imgSrc)}" alt="${esc(a.title || "Tool output plot")}" title="${esc(a.title || "")}" />`;
    }
    return "";
  }).join("");
}

function stepInlinePreview(step) {
  const res = step.result_summary || {};
  const units = res.area_units || res.units || "";
  if (res.total_area != null) return `total_area=${fmtValue(res.total_area)}${units ? " " + units : ""}`;
  if (res.zonal_mean_values != null) return String(res.zonal_mean_values);
  if (res.n_face_retained != null && res.n_face_source != null) {
    return `${fmtValue(res.n_face_retained)}/${fmtValue(res.n_face_source)} faces retained`;
  }
  if (res.mean != null) return `mean=${fmtValue(res.mean)}`;
  if (res.output_path) return shortPath(res.output_path);
  if (res.total_files != null) return `${res.total_files} files`;
  if (res.n_face != null) return `${fmtValue(res.n_face)} faces`;
  if (res.default_endpoint) return `default=${res.default_endpoint}`;
  return "";
}

function renderSetupStrip() {
  const host = document.getElementById("setup-strip-host");
  const setupSteps = (DATA.steps || []).filter(
    s => ["handshake", "discovery", "preflight"].includes(s.phase) && s.kind !== "tool_call"
  );
  if (!setupSteps.length) {
    host.innerHTML = "";
    return;
  }
  const setupMs = setupSteps.reduce((acc, s) => acc + (s.duration_ms || 0), 0);
  const toolCount = (DATA.available_tools || []).length || (DATA.tool_catalog || []).length;
  host.innerHTML = `
    <div class="setup-strip">
      <span><strong>✓ Startup &amp; Handshake Ready:</strong> ${esc(DATA.server_name)} ${esc(DATA.server_version || "")} live · ${toolCount} tools loaded in ${fmtMs(setupMs)} (${setupSteps.length} setup steps)</span>
      <button id="btn-toggle-setup-inline">${showSetup ? "Hide setup steps" : `Show ${setupSteps.length} setup steps`}</button>
    </div>
  `;
  const btn = document.getElementById("btn-toggle-setup-inline");
  if (btn) {
    btn.addEventListener("click", () => {
      showSetup = !showSetup;
      const chk = document.getElementById("toggle-setup");
      if (chk) chk.checked = showSetup;
      renderSetupStrip();
      renderTimeline();
    });
  }
}

function renderStepMap() {
  const host = document.getElementById("step-map-host");
  const toolSteps = (DATA.steps || []).filter(s => s.kind === "tool_call");
  if (toolSteps.length < 2) {
    host.innerHTML = "";
    return;
  }
  const iconFor = s => {
    if (s.status === "error") return "✗";
    if (s.status === "refusal") return "⊘";
    if (s.status === "warning") return "⚠";
    if ((s.artifacts || []).some(a => a.type === "image")) return "🖼";
    if (s.caused_by_step_id) return "↻✓";
    return "✓";
  };
  host.innerHTML = `
    <div class="step-map">
      <span class="hint" style="margin-right:4px;">Jump to step:</span>
      ${toolSteps.map(s => `
        <a class="map-chip tone-${stepTone(s)}" href="#${esc(s.step_id)}" title="${esc(s.summary || s.title)}">
          #${esc(s.seq)} ${esc(s.title)} ${iconFor(s)}
        </a>
      `).join("")}
      <a class="map-chip tone-green" href="#final-deliverables">✓ Final Summary</a>
    </div>
  `;
}

function renderArgDiff(diff) {
  if (!diff) return "";
  const lines = [];
  for (const [k, v] of Object.entries(diff.added || {})) {
    lines.push(`<div class="diff-add">+ Added ${esc(k)} = ${esc(fmtValue(v))}</div>`);
  }
  for (const [k, pair] of Object.entries(diff.changed || {})) {
    lines.push(`<div class="diff-chg">~ Changed ${esc(k)}: ${esc(fmtValue(pair.before))} → ${esc(fmtValue(pair.after))}</div>`);
  }
  for (const k of (diff.removed || [])) {
    lines.push(`<div class="diff-rem">- Removed ${esc(k)}</div>`);
  }
  if (!lines.length) return "";
  return `<div class="diff-callout"><div style="font-size:11px;text-transform:uppercase;color:var(--muted);margin-bottom:3px;">What the AI changed on retry</div>${lines.join("")}</div>`;
}

function filteredSteps() {
  const steps = DATA.steps || [];
  const q = searchQuery.trim().toLowerCase();
  return steps.filter(s => {
    const isSetup = ["handshake", "discovery", "preflight"].includes(s.phase) && s.kind !== "tool_call";
    if (!showSetup && isSetup && activeFilter === "all") return false;
    if (activeFilter === "tools" && s.kind !== "tool_call") return false;
    if (activeFilter === "remote" && !(s.venue && s.venue !== "local")) return false;
    if (activeFilter === "issues" && !["refusal", "warning", "error"].includes(s.status)) return false;
    if (q && !JSON.stringify(s).toLowerCase().includes(q)) return false;
    return true;
  });
}

function renderTimeline() {
  const host = document.getElementById("timeline");
  const steps = filteredSteps();
  const seqById = Object.fromEntries((DATA.steps || []).map(s => [s.step_id, s.seq]));
  const hashId = (window.location.hash || "").replace(/^#/, "");

  if (!steps.length) {
    host.innerHTML = `<div class="empty">No steps match this filter.</div>`;
    return;
  }

  const allToolSteps = (DATA.steps || []).filter(s => s.kind === "tool_call");
  const maxStepMs = Math.max(1, ...allToolSteps.map(s => Number(s.duration_ms || 0)));
  const totalSessionMs = Math.max(1, Number((DATA.summary && DATA.summary.total_duration_ms) || 1));

  const cardsHtml = steps.map(s => {
    const tone = stepTone(s);
    const isSetup = ["handshake", "discovery", "preflight"].includes(s.phase) && s.kind !== "tool_call";
    const llm = s.llm_decision || {};
    const isRemote = s.venue && s.venue !== "local";
    const venueBadge = isRemote
      ? `<span class="pill pill-teal">REMOTE · ${esc(s.venue)}</span>`
      : `<span class="pill pill-slate">LOCAL</span>`;
    const retryBadge = s.caused_by_step_id
      ? `<span class="pill pill-purple">↻ Retry of Step #${esc(seqById[s.caused_by_step_id] || "?")}</span>`
      : "";
    const durMs = Number(s.duration_ms || 0);
    const sharePct = Math.round((durMs / totalSessionMs) * 100);
    const barPct = Math.max(3, Math.round((durMs / maxStepMs) * 100));
    const isHot = !isSetup && sharePct >= 25 && durMs >= 500;
    const hotBadge = isHot
      ? `<span class="pill pill-amber" title="Consumed ${sharePct}% of total session latency">⏱ ${sharePct}% of time</span>`
      : "";
    const fillCls = s.status === "error" ? "err" : (isHot ? "hot" : (isRemote ? "remote" : ""));
    const latWidget = `
      <span class="lat-wrap" title="${fmtMs(durMs)} (${sharePct}% of total session)">
        <span class="lat-track"><span class="lat-fill ${fillCls}" style="width:${barPct}%"></span></span>
        <span>${fmtMs(durMs)}</span>
      </span>
    `;
    const isCollapsed = collapsedSteps.has(s.step_id);
    const preview = stepInlinePreview(s);

    const checksHtml = (s.checks || []).length
      ? `<div class="check-pills">${s.checks.map(c => {
          const icon = c.status === "pass" ? "✓" : (c.status === "fail" ? "✗" : "!");
          return `<span class="pill pill-${esc(c.status)}" title="${esc(c.detail || "")}">${icon} ${esc(c.label || c.id)}</span>`;
        }).join("")}</div>`
      : "";

    const routingHtml = Object.keys(s.routing || {}).length && isRemote
      ? `<div class="route-callout"><strong>Routing:</strong> Sent to <strong>${esc(s.routing.venue || s.venue)}</strong>${s.routing.backend ? ` via ${esc(s.routing.backend)}` : ""}${s.routing.reason ? ` — ${esc(s.routing.reason)}` : ""}</div>`
      : "";

    const refusalHtml = s.refusal
      ? `<div class="repair-callout"><strong>Why it stopped &amp; how to fix it:</strong> ${esc((s.refusal.repairs || []).join(" · ") || "Precondition check failed.")}</div>`
      : "";

    const warnHtml = (s.warning_codes || []).length
      ? `<div class="warn-callout">⚠ Warning: ${esc(s.warning_codes.join(", "))}</div>`
      : "";

    const srvBoxClass = s.status === "refusal" ? "box-refusal" : (isRemote ? "box-remote" : "box-srv");
    const aiText = llm.intent || llm.summary || `Called ${s.title}`;

    const cleanReasoning = (s.reasoning || []).filter(
      r => r !== "Executed locally on the MCP server host." || (s.reasoning || []).length === 1
    );

    const detailsBody = {
      wire_request: s.wire_request || { method: s.method, params: s.arguments },
      wire_response: s.wire_response || s.raw_result_excerpt || s.result_summary,
      ...(Object.keys(s.remote_meta || {}).length ? { remote_hpc: s.remote_meta } : {}),
      ...(s.provenance ? { provenance: s.provenance } : {}),
      ...(s.checks && s.checks.length ? { checks: s.checks } : {}),
    };

    const innerContent = isSetup
      ? `
        <p class="human-lead">${esc(s.summary || s.title)}</p>
        ${cleanReasoning.length ? `<ul class="bullet-list">${cleanReasoning.map(r => `<li>${esc(r)}</li>`).join("")}</ul>` : ""}
        ${checksHtml}
      `
      : `
        <p class="human-lead">${esc(s.summary || s.title)}</p>
        <div class="two-col">
          <div class="mini-box box-ai">
            <div class="mini-title"><span>What the AI Asked For</span><span class="pill pill-blue">${esc(s.tool_name || s.method || "call")}</span></div>
            <div style="font-size:13.5px;">${esc(aiText)}</div>
            ${renderArgChips(s.arguments)}
            ${renderArgDiff(llm.arg_diff)}
          </div>
          <div class="mini-box ${srvBoxClass}">
            <div class="mini-title"><span>What the MCP Server Did</span>${venueBadge}</div>
            ${cleanReasoning.length ? `<ul class="bullet-list">${cleanReasoning.map(r => `<li>${esc(r)}</li>`).join("")}</ul>` : ""}
            ${routingHtml}
            ${warnHtml}
            ${refusalHtml}
            ${s.error ? `<pre style="background:var(--red-bg);color:var(--red);border:1px solid var(--red-border);">${esc(s.error)}</pre>` : ""}
            ${checksHtml}
            ${renderKeyOutputs(s)}
            ${renderArtifacts(s)}
            ${timingHtml(s)}
          </div>
        </div>
      `;

    return `
      <article id="${esc(s.step_id)}" class="story-node tone-${tone} ${hashId === s.step_id ? "highlight" : ""}">
        <div class="node-dot">${esc(s.seq)}</div>
        <div class="step-card ${isCollapsed ? "collapsed" : ""}" data-step-id="${esc(s.step_id)}">
          <div class="step-banner" data-toggle-step="${esc(s.step_id)}" title="Click to expand / collapse">
            <div class="step-headline">
              <span class="chevron">▼</span>
              <span>${esc(s.title)}</span>
              ${retryBadge}
              ${hotBadge}
              ${preview ? `<span class="collapsed-preview">→ ${esc(preview)}</span>` : ""}
            </div>
            <div class="step-meta">
              ${venueBadge}
              ${statusPill(s.status)}
              ${latWidget}
            </div>
          </div>
          <div class="step-body">
            ${innerContent}
            <details>
              <summary>Technical &amp; Wire JSON-RPC Details</summary>
              <pre>${esc(JSON.stringify(detailsBody, null, 2))}</pre>
            </details>
          </div>
        </div>
      </article>
    `;
  }).join("");

  host.innerHTML = cardsHtml + renderFinalResultNode();

  host.querySelectorAll("[data-toggle-step]").forEach(el => {
    el.addEventListener("click", () => {
      const id = el.getAttribute("data-toggle-step");
      if (collapsedSteps.has(id)) collapsedSteps.delete(id);
      else collapsedSteps.add(id);
      const card = el.closest(".step-card");
      if (card) card.classList.toggle("collapsed");
    });
  });

  if (hashId) {
    collapsedSteps.delete(hashId);
    const card = document.querySelector(`.step-card[data-step-id="${hashId}"]`);
    if (card) card.classList.remove("collapsed");
    const target = document.getElementById(hashId);
    if (target) {
      setTimeout(() => target.scrollIntoView({ behavior: "smooth", block: "center" }), 60);
    }
  }
}

function renderFinalResultNode() {
  const toolSteps = (DATA.steps || []).filter(s => s.kind === "tool_call");
  if (!toolSteps.length) return "";
  const okSteps = toolSteps.filter(s => s.status === "ok" || s.status === "warning");
  const errSteps = toolSteps.filter(s => s.status === "error");
  const warnSteps = toolSteps.filter(s => s.status === "warning");
  const refusalSteps = toolSteps.filter(s => s.status === "refusal");
  const finalStep = toolSteps[toolSteps.length - 1];
  const tone = finalStep.status === "error" ? "red" : (finalStep.status === "refusal" ? "purple" : "green");
  const badgeIcon = tone === "green" ? "✓" : "!";

  // Aggregate meaningful deliverables across ALL successful steps so multi-step runs don't lose earlier answers
  const tiles = [];
  const seenKeys = new Set();
  const images = [];
  for (const st of [...okSteps].reverse()) {
    const res = st.result_summary || {};
    const units = res.area_units || res.units || "";
    const interesting = [
      ["total_area", "Total Area"],
      ["n_face", "Mesh Faces"],
      ["n_face_retained", "Subset Faces Retained"],
      ["output_path", "Exported File"],
      ["artifact_path", "Saved Artifact"],
      ["render_mode", "Plot Render Mode"],
      ["default_endpoint", "Default Endpoint"],
    ];
    for (const [k, label] of interesting) {
      if (res[k] != null && !seenKeys.has(label)) {
        seenKeys.add(label);
        let val = fmtValue(res[k]);
        if (k === "total_area" && units) val = `${val} ${units}`;
        tiles.push([label, val, String(res[k])]);
      }
    }
    for (const a of (st.artifacts || [])) {
      if (a.type === "image" && (a.src || a.data_uri)) images.push(a);
    }
  }
  const venues = [...new Set(toolSteps.map(s => s.venue).filter(Boolean))];
  if (venues.length) tiles.push(["Venues Used", venues.join(", "), venues.join(", ")]);
  const versions = (DATA.environment && DATA.environment.versions) || {};
  for (const [k, v] of Object.entries(versions).slice(0, 2)) {
    const lbl = k.replace(/_version$/, "").replace(/_/g, " ");
    tiles.push([`${lbl} version`, String(v), String(v)]);
  }
  if (tiles.length <= (venues.length ? 1 : 0)) {
    // Generic servers: surface the last successful step's headline values.
    const last = okSteps[okSteps.length - 1];
    for (const [k, v] of Object.entries((last && last.result_summary) || {})) {
      if (tiles.length >= 6) break;
      if (v == null || typeof v === "object" || k === "text" || k === "lines") continue;
      tiles.unshift([k.replace(/_/g, " "), fmtValue(v), String(v)]);
    }
  }

  const tilesHtml = tiles.length
    ? `<div class="metric-grid">${tiles.slice(0, 8).map(([lbl, val, raw]) => `
        <div class="metric-tile" title="${esc(raw)}">
          <div class="metric-label">${esc(lbl)}</div>
          <div class="metric-val">${esc(val)}</div>
        </div>`).join("")}</div>`
    : "";

  const imgsHtml = images.length
    ? `<div style="margin-top:12px;">${images.map(im => `<img class="artifact-img" src="${esc(im.src || im.data_uri)}" alt="${esc(im.title || "Plot")}" />`).join("")}</div>`
    : "";

  const answer = (DATA.final_answer || "").trim();
  const answerHtml = answer
    ? `<div class="answer-box"><div class="answer-kicker">Assistant's answer to the user</div><div class="answer-text">${esc(answer)}</div></div>`
    : "";

  const headline = toolSteps.length > 1
    ? `Final Session Summary (${okSteps.length}/${toolSteps.length} tool calls succeeded)`
    : `Final Result — ${finalStep.title}`;
  const notes = [];
  if (refusalSteps.length) notes.push(`${refusalSteps.length} scientific guardrail refusal(s) caught`);
  if (warnSteps.length) notes.push(`${warnSteps.length} warning(s) flagged`);
  if (errSteps.length) notes.push(`${errSteps.length} error(s) encountered`);

  return `
    <article id="final-deliverables" class="story-node tone-${tone}">
      <div class="node-dot">${badgeIcon}</div>
      <div class="result-card tone-${tone}">
        <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
          <strong style="font-size:16px;">${esc(headline)}</strong>
          ${statusPill(finalStep.status)}
        </div>
        <p style="margin:6px 0 0;font-size:14px;">${esc(notes.length ? notes.join(" · ") : (finalStep.summary || ""))}</p>
        ${answerHtml}
        ${tilesHtml}
        ${imgsHtml}
        <details>
          <summary>View final step raw JSON (${esc(finalStep.title)})</summary>
          <pre>${esc(JSON.stringify(finalStep.raw_result_excerpt || finalStep.result_summary || {}, null, 2))}</pre>
        </details>
      </div>
    </article>
  `;
}

function renderAppendix() {
  const host = document.getElementById("appendix-body");
  const called = new Set((DATA.steps || []).filter(s => s.tool_name).map(s => s.tool_name));
  const catalog = DATA.tool_catalog || [];
  const catHtml = catalog.length
    ? `<div class="table-card" style="margin-top:8px;"><table><thead><tr><th>Tool</th><th>Used?</th><th>Required Args</th><th>Purpose</th></tr></thead><tbody>` +
      catalog.map(t => `
        <tr>
          <td><strong>${esc(t.name)}</strong></td>
          <td>${called.has(t.name) ? `<span class="pill pill-green">called</span>` : `<span class="pill pill-slate">unused</span>`}</td>
          <td class="hint">${esc((t.required_params || []).join(", ") || "—")}</td>
          <td>${esc(t.description || "")}</td>
        </tr>`).join("") + `</tbody></table></div>`
    : `<div class="hint">Advertised tools: ${esc((DATA.available_tools || []).join(", ") || "none captured")}</div>`;

  host.innerHTML = `
    <div style="margin-top:8px;"><strong>Tools Available to the AI (${catalog.length || (DATA.available_tools || []).length})</strong></div>
    ${catHtml}
    <div style="margin-top:14px;"><strong>Captured Environment &amp; Command</strong></div>
    <pre>${esc(JSON.stringify({ command: DATA.command, environment: DATA.environment }, null, 2))}</pre>
  `;
}

function downloadJson(obj, filename) {
  const blob = new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

document.getElementById("btn-export-redacted").addEventListener("click", () => {
  downloadJson(REDACTED, `${DATA.session_id || "mcp-glassbox"}-redacted.json`);
});
document.getElementById("btn-export-raw").addEventListener("click", () => {
  downloadJson(DATA, `${DATA.session_id || "mcp-glassbox"}.json`);
});

document.querySelectorAll(".filter-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    activeFilter = btn.dataset.filter;
    document.querySelectorAll(".filter-btn").forEach(b => b.classList.toggle("active", b === btn));
    renderTimeline();
  });
});

document.getElementById("toggle-setup").addEventListener("change", e => {
  showSetup = e.target.checked;
  renderSetupStrip();
  renderTimeline();
});

document.getElementById("search-input").addEventListener("input", e => {
  searchQuery = e.target.value;
  renderTimeline();
});

// Live sessions: the proxy rewrites this file as traffic arrives, and file://
// pages cannot fetch themselves, so reload while keeping the reader's place.
const LIVE_KEY = `glassbox-live-${DATA.session_id}`;
// A crashed proxy never writes ended_at; stop once the page stops changing.
const RENDERED_AT = window.__MCP_GLASSBOX_RENDERED_AT__ || 0;
const IS_LIVE = !DATA.ended_at && Date.now() - RENDERED_AT * 1000 < 10 * 60 * 1000;
let liveRestored = false;
try {
  const saved = JSON.parse(sessionStorage.getItem(LIVE_KEY) || "null");
  if (saved) {
    activeFilter = saved.filter || "all";
    searchQuery = saved.search || "";
    showSetup = Boolean(saved.setup);
    for (const id of saved.collapsed || []) collapsedSteps.add(id);
    document.getElementById("search-input").value = searchQuery;
    document.getElementById("toggle-setup").checked = showSetup;
    document.querySelectorAll(".filter-btn").forEach(
      b => b.classList.toggle("active", b.dataset.filter === activeFilter));
    liveRestored = true;
    window.__glassboxScroll = saved.scroll || 0;
    window.__glassboxFollow = saved.follow;
  }
} catch (e) { /* storage unavailable: start fresh */ }

renderHero();
renderPreflight();
renderSetupStrip();
renderStepMap();
if (!liveRestored) initAccordionDefaults();
renderTimeline();
renderAppendix();

if (liveRestored) {
  const atEnd = window.__glassboxFollow;
  window.scrollTo(0, atEnd ? document.body.scrollHeight : window.__glassboxScroll);
}
if (IS_LIVE) {
  const badge = document.getElementById("live-badge");
  if (badge) badge.hidden = false;
  setInterval(() => {
    const active = document.activeElement;
    if (active && active.id === "search-input" && Date.now() - (window.__glassboxTyped || 0) < 1500) return;
    if (document.querySelector("details[open].keep-open-while-live")) return;
    const follow = window.innerHeight + window.scrollY >= document.body.scrollHeight - 40;
    sessionStorage.setItem(LIVE_KEY, JSON.stringify({
      filter: activeFilter, search: searchQuery, setup: showSetup,
      collapsed: [...collapsedSteps], scroll: window.scrollY, follow,
    }));
    location.reload();
  }, 2000);
  document.getElementById("search-input").addEventListener(
    "input", () => { window.__glassboxTyped = Date.now(); });
} else {
  try { sessionStorage.removeItem(LIVE_KEY); } catch (e) { /* ignore */ }
}
"""

_INDEX_JS = r"""
const SESSIONS = window.__GLASSBOX_SESSIONS__ || [];
const QUERIES = window.__GLASSBOX_QUERIES__ || [];

let activeTab = "queries";
let statusFilter = "all";
let searchQ = "";

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtMs(ms) {
  if (ms == null || isNaN(ms)) return "—";
  if (ms >= 1000) return (ms / 1000).toFixed(2) + " s";
  return Number(ms).toFixed(1) + " ms";
}

function statusPill(status) {
  const s = (status || "info").toLowerCase();
  return `<span class="pill pill-${esc(s)}">${esc(s)}</span>`;
}

function matchesStatus(item) {
  if (statusFilter === "all") return true;
  if (statusFilter === "refusal") return item.status === "refusal" || item.refusals > 0;
  if (statusFilter === "error") return item.status === "error" || item.errors > 0;
  if (statusFilter === "remote") {
    return (item.venue && item.venue !== "local") || (item.venues || []).some(v => v !== "local");
  }
  return true;
}

function renderQueries() {
  const host = document.getElementById("history-body");
  const q = searchQ.trim().toLowerCase();
  const rows = QUERIES.filter(item => {
    if (!matchesStatus(item)) return false;
    if (q && !JSON.stringify(item).toLowerCase().includes(q)) return false;
    return true;
  });
  document.getElementById("count-label").textContent = `${rows.length} of ${QUERIES.length} recorded queries`;
  if (!rows.length) {
    host.innerHTML = `<div class="empty">No matching queries found. Run <code>mcp-glassbox wrap -- &lt;server&gt;</code> or <code>mcp-glassbox demo</code>.</div>`;
    return;
  }
  host.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Open</th>
          <th>What Was Asked</th>
          <th>Where It Ran</th>
          <th>Outcome</th>
          <th>Time</th>
        </tr>
      </thead>
      <tbody>
        ${rows.map(r => {
          const argPairs = Object.entries(r.arguments || {}).slice(0, 4)
            .map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`)
            .join(", ");
          const retryTag = r.caused_by_step_id ? ` <span class="pill pill-purple">↻ retry</span>` : "";
          const isRemote = r.venue && r.venue !== "local";
          return `
            <tr>
              <td><a class="btn" href="${esc(r.html_href)}">Step #${esc(r.seq)} →</a></td>
              <td>
                <strong>${esc(r.tool_name)}()</strong>${retryTag}
                <div style="margin-top:2px;">${esc(r.intent || r.summary || "")}</div>
                <div class="hint">${esc(argPairs || "(no arguments)")}</div>
              </td>
              <td>
                <div style="font-weight:600;">${esc(r.server_name)}</div>
                <span class="pill ${isRemote ? "pill-teal" : "pill-slate"}">${esc(isRemote ? `REMOTE · ${r.venue}` : "LOCAL")}</span>
              </td>
              <td>${statusPill(r.status)}</td>
              <td class="hint">${fmtMs(r.duration_ms)}<br/>${esc((r.started_at || "").replace("T", " ").replace("Z", " UTC"))}</td>
            </tr>
          `;
        }).join("")}
      </tbody>
    </table>
  `;
}

function renderSessions() {
  const host = document.getElementById("history-body");
  const q = searchQ.trim().toLowerCase();
  const rows = SESSIONS.filter(item => {
    if (!matchesStatus(item)) return false;
    if (q && !JSON.stringify(item).toLowerCase().includes(q)) return false;
    return true;
  });
  document.getElementById("count-label").textContent = `${rows.length} of ${SESSIONS.length} sessions`;
  if (!rows.length) {
    host.innerHTML = `<div class="empty">No matching sessions found.</div>`;
    return;
  }
  host.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Session</th>
          <th>Server</th>
          <th>Tools Used</th>
          <th>Venues</th>
          <th>Health</th>
          <th>Elapsed</th>
        </tr>
      </thead>
      <tbody>
        ${rows.map(item => {
          const pills = [];
          if (item.errors) pills.push(`<span class="pill pill-red">${item.errors} err</span>`);
          if (item.refusals) pills.push(`<span class="pill pill-purple">${item.refusals} refusal</span>`);
          if (item.warnings) pills.push(`<span class="pill pill-amber">${item.warnings} warn</span>`);
          if (!pills.length) pills.push(`<span class="pill pill-green">clean</span>`);
          return `
            <tr>
              <td><a class="btn" href="${esc(item.html_rel)}">${esc(item.session_id)} →</a>
                ${item.user_prompt ? `<div class="hint" style="max-width:360px;margin-top:4px;">“${esc(item.user_prompt.length > 140 ? item.user_prompt.slice(0, 140) + "…" : item.user_prompt)}”</div>` : ""}</td>
              <td>
                <strong>${esc(item.server_name)}</strong> <span class="hint">${esc(item.server_version || "")}</span>
                <div><span class="pill pill-slate">${esc(item.transport || "stdio")}</span></div>
              </td>
              <td class="hint">${esc((item.tools_used || []).join(", ") || "—")}</td>
              <td>${(item.venues || ["local"]).map(v => `<span class="pill ${v !== "local" ? "pill-teal" : "pill-slate"}">${esc(v)}</span>`).join(" ")}</td>
              <td>${pills.join(" ")}</td>
              <td class="hint">${fmtMs(item.total_duration_ms)}<br/>${esc((item.created_at || "").replace("T", " ").replace("Z", " UTC"))}</td>
            </tr>
          `;
        }).join("")}
      </tbody>
    </table>
  `;
}

function renderActive() {
  if (activeTab === "queries") renderQueries();
  else renderSessions();
}

document.querySelectorAll(".tab-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    activeTab = btn.dataset.tab;
    document.querySelectorAll(".tab-btn").forEach(b => b.classList.toggle("active", b === btn));
    renderActive();
  });
});

document.querySelectorAll(".filter-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    statusFilter = btn.dataset.filter;
    document.querySelectorAll(".filter-btn").forEach(b => b.classList.toggle("active", b === btn));
    renderActive();
  });
});

document.getElementById("history-search").addEventListener("input", e => {
  searchQ = e.target.value;
  renderActive();
});

renderActive();
"""


def render_session_html(
    session: TraceSession,
    *,
    index_href: str | None = "../index.html",
) -> str:
    """Render one ``TraceSession`` into a self-contained top-down HTML Glassbox story."""
    data = session.to_dict()
    redacted = redact_session(session, redact_uuids=False)
    inferred_goal = _infer_goal_text(session)
    title = f"MCP Glassbox — {session.server_name} ({session.session_id})"
    back_btn = (
        f'<a class="btn" href="{html.escape(index_href)}">← All History</a>' if index_href else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)}</title>
  <style>{_CSS}</style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <span class="brand-badge">MCP Glassbox</span>
      <div>
        <div class="brand-title">{html.escape(session.server_name)} {html.escape(session.server_version)}</div>
        <div class="brand-sub">session={html.escape(session.session_id)} · protocol={html.escape(session.protocol_version or "—")} · client={html.escape((session.client_name + " " + session.client_version).strip() or "—")}</div>
      </div>
    </div>
    <div class="actions">
      <span id="live-badge" class="live-badge" hidden title="Session still running; this page refreshes itself">● LIVE</span>
      {back_btn}
      <button id="btn-export-redacted" title="Home paths and secrets stripped — safe for GitHub issues">Export Redacted JSON</button>
      <button id="btn-export-raw">Raw JSON</button>
    </div>
  </header>

  <main class="container">
    <section id="hero-box" class="hero"></section>

    <section class="block">
      <div class="block-head">
        <h2 class="block-title">Preflight &amp; System Checks (Server Live · Versions · Compute IDs · Endpoints)</h2>
      </div>
      <div id="preflight-grid" class="check-grid"></div>
    </section>

    <section class="block">
      <div class="block-head">
        <h2 class="block-title">Step-by-Step Story — From Prompt to Final Result</h2>
        <label style="font-size:12.5px;color:var(--muted);display:flex;align-items:center;gap:6px;cursor:pointer;">
          <input id="toggle-setup" type="checkbox" /> Show startup &amp; discovery steps
        </label>
      </div>
      <div id="setup-strip-host"></div>
      <div id="step-map-host"></div>
      <div class="toolbar">
        <button class="filter-btn active" data-filter="all">All Steps</button>
        <button class="filter-btn" data-filter="tools">AI Tool Calls</button>
        <button class="filter-btn" data-filter="remote">Remote HPC</button>
        <button class="filter-btn" data-filter="issues">Refusals / Errors</button>
        <input id="search-input" class="search" type="search" placeholder="Filter steps by tool, argument, Chrysalis, check…" />
      </div>
      <div id="timeline" class="timeline"></div>
    </section>

    <section class="block">
      <details style="background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:12px 16px;">
        <summary style="color:var(--text);font-size:13.5px;">Appendix: Full Tool Catalog &amp; Runtime Environment</summary>
        <div id="appendix-body"></div>
      </details>
    </section>
  </main>

  <script>
    window.__MCP_GLASSBOX__ = {_safe_json_for_script(data)};
    window.__MCP_GLASSBOX_REDACTED__ = {_safe_json_for_script(redacted)};
    window.__MCP_GLASSBOX_GOAL__ = {_safe_json_for_script(inferred_goal)};
    window.__MCP_GLASSBOX_RENDERED_AT__ = {time.time():.0f};
    {_SESSION_JS}
  </script>
</body>
</html>
"""


def render_index_html(
    sessions: list[dict[str, Any]],
    queries: list[dict[str, Any]] | None = None,
) -> str:
    """Render the searchable local Glassbox History Archive (Queries + Sessions)."""
    query_rows = queries or []
    total_calls = sum(int(s.get("tool_calls", 0)) for s in sessions)
    total_refusals = sum(int(s.get("refusals", 0)) for s in sessions)
    total_remote = sum(int(s.get("remote_hops", 0)) for s in sessions)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>MCP Glassbox — Query &amp; Session History</title>
  <style>{_CSS}</style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <span class="brand-badge">MCP Glassbox</span>
      <div>
        <div class="brand-title">Local Query &amp; Session History</div>
        <div class="brand-sub">Click any past analysis to trace what happened from prompt to final result</div>
      </div>
    </div>
  </header>

  <main class="container">
    <section class="stats-strip">
      <div class="stat-card"><div class="stat-label">Sessions</div><div class="stat-value">{len(sessions)}</div></div>
      <div class="stat-card c-green"><div class="stat-label">Tool Queries</div><div class="stat-value">{total_calls}</div></div>
      <div class="stat-card c-purple"><div class="stat-label">Guardrail Refusals</div><div class="stat-value">{total_refusals}</div></div>
      <div class="stat-card c-teal"><div class="stat-label">Remote HPC Hops</div><div class="stat-value">{total_remote}</div></div>
    </section>

    <div class="toolbar">
      <button class="tab-btn active" data-tab="queries">Query History ({len(query_rows)})</button>
      <button class="tab-btn" data-tab="sessions">Sessions ({len(sessions)})</button>
      <span style="width:10px;"></span>
      <button class="filter-btn active" data-filter="all">All</button>
      <button class="filter-btn" data-filter="refusal">Refusals</button>
      <button class="filter-btn" data-filter="remote">Remote HPC</button>
      <button class="filter-btn" data-filter="error">Errors</button>
      <input id="history-search" class="search" type="search" placeholder="Search past queries, tools, Chrysalis, datasets, errors…" />
    </div>

    <div class="block-head"><span id="count-label" class="block-title"></span></div>
    <div id="history-body" class="table-card"></div>
  </main>

  <script>
    window.__GLASSBOX_SESSIONS__ = {_safe_json_for_script(sessions)};
    window.__GLASSBOX_QUERIES__ = {_safe_json_for_script(query_rows)};
    {_INDEX_JS}
  </script>
</body>
</html>
"""


def write_session_report(session: TraceSession, trace_dir: Path) -> tuple[Path, Path]:
    """Write ``<trace_dir>/sessions/<id>.html``, update SQLite history, and rebuild ``index.html``."""
    sessions_dir = trace_dir / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    html_path = sessions_dir / f"{session.session_id}.html"
    externalize_artifacts(session, trace_dir)
    html_path.write_text(
        render_session_html(session, index_href="../index.html"),
        encoding="utf-8",
    )
    store = HistoryStore(trace_dir)
    store.upsert_session(session)
    index_path = rebuild_index(trace_dir, sync_jsonl=False)
    return html_path, index_path


def rebuild_index(trace_dir: Path, *, sync_jsonl: bool = True) -> Path:
    """Regenerate ``<trace_dir>/index.html`` from SQLite history (+ any new JSONL files)."""
    store = HistoryStore(trace_dir)
    if sync_jsonl:
        store.sync_from_jsonl()
    else:
        store.prune_missing()
    sessions = store.list_sessions(limit=500)
    queries = store.search_queries(limit=1000)
    index_path = trace_dir / "index.html"
    index_path.write_text(render_index_html(sessions, queries), encoding="utf-8")
    return index_path
