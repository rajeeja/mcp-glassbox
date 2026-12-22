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
from urllib.parse import urlsplit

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


def _backfill_render_identity(data: dict[str, Any]) -> None:
    """Fill missing server/client/protocol/bridge fields from recorded wire steps.

    Handles older ``.jsonl`` traces recorded before ``server/discover`` extraction
    was added so re-rendered reports never show empty ``protocol=— · client=—``.
    """
    env = data.setdefault("environment", {})
    if not env.get("remote_bridge_url"):
        for tok in data.get("command") or []:
            if isinstance(tok, str) and tok.startswith(("https://", "http://")):
                env["remote_bridge_url"] = tok
                break

    for step in data.get("steps") or []:
        if not isinstance(step, dict):
            continue
        wreq = step.get("wire_request")
        wres = step.get("wire_response")
        params = wreq.get("params") if isinstance(wreq, dict) else None
        result = wres.get("result") if isinstance(wres, dict) else None
        p_meta = params.get("_meta") if isinstance(params, dict) else None
        r_meta = result.get("_meta") if isinstance(result, dict) else None

        if isinstance(p_meta, dict):
            ci = p_meta.get("io.modelcontextprotocol/clientInfo")
            if isinstance(ci, dict) and not data.get("client_name"):
                data["client_name"] = str(ci.get("name") or "")
                data["client_version"] = str(ci.get("version") or "")
            pv = p_meta.get("io.modelcontextprotocol/protocolVersion")
            if pv and not data.get("protocol_version"):
                data["protocol_version"] = str(pv)
        if isinstance(params, dict):
            ci = params.get("clientInfo")
            if isinstance(ci, dict) and not data.get("client_name"):
                data["client_name"] = str(ci.get("name") or "")
                data["client_version"] = str(ci.get("version") or "")
            if params.get("protocolVersion") and not data.get("protocol_version"):
                data["protocol_version"] = str(params["protocolVersion"])

        if isinstance(r_meta, dict):
            si = r_meta.get("io.modelcontextprotocol/serverInfo")
            if isinstance(si, dict):
                if si.get("name") and data.get("server_name") in ("", "MCP Server", "mcp-remote"):
                    data["server_name"] = str(si["name"])
                if si.get("version") and not data.get("server_version"):
                    data["server_version"] = str(si["version"])
        if isinstance(result, dict):
            sv = result.get("supportedVersions")
            if isinstance(sv, list) and sv and not data.get("protocol_version"):
                data["protocol_version"] = str(sv[0])
            if result.get("protocolVersion") and not data.get("protocol_version"):
                data["protocol_version"] = str(result["protocolVersion"])
            if result.get("instructions") and not data.get("instructions_preview"):
                inst = str(result["instructions"])
                data["instructions_preview"] = inst[:260] + ("…" if len(inst) > 260 else "")


def _bridge_host_label(data: dict[str, Any]) -> str:
    url = str((data.get("environment") or {}).get("remote_bridge_url") or "")
    if not url:
        return ""
    host = urlsplit(url).netloc
    return host or url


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
                    if k not in ("cloudId", "cloud_id", "tenantId", "orgId")
                    and isinstance(v, (str, int, float))
                    and len(str(v)) <= 48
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
  --bg: #f6f7f9;
  --panel: #ffffff;
  --panel-2: #f8fafc;
  --panel-3: #f1f5f9;
  --border: #e2e8f0;
  --border-strong: #cbd5e1;
  --text: #111827;
  --text-soft: #334155;
  --muted: #64748b;
  --spine: #d8e0ea;

  --blue: #4338ca;
  --blue-bg: #eef2ff;
  --blue-border: #c7d2fe;

  --teal: #0e7490;
  --teal-bg: #ecfeff;
  --teal-border: #a5f3fc;

  --purple: #6d28d9;
  --purple-bg: #f5f3ff;
  --purple-border: #ddd6fe;

  --green: #157f59;
  --green-bg: #ecfdf5;
  --green-border: #a7f3d0;

  --amber: #b45309;
  --amber-bg: #fffbeb;
  --amber-border: #fde68a;

  --red: #be123c;
  --red-bg: #fff1f2;
  --red-border: #fecdd3;

  --slate: #475569;
  --slate-bg: #f1f5f9;
  --slate-border: #cbd5e1;

  --code-bg: #0f172a;
  --code-text: #e2e8f0;
  --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.04);
  --shadow-md: 0 6px 20px rgba(15, 23, 42, 0.05);
  --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
}

@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0b1018;
    --panel: #121a26;
    --panel-2: #182232;
    --panel-3: #1e2a3d;
    --border: #243244;
    --border-strong: #33465e;
    --text: #f1f5f9;
    --text-soft: #cbd5e1;
    --muted: #94a3b8;
    --spine: #263549;

    --blue: #818cf8;
    --blue-bg: rgba(99, 102, 241, 0.14);
    --blue-border: rgba(129, 140, 248, 0.34);

    --teal: #22d3ee;
    --teal-bg: rgba(6, 182, 212, 0.13);
    --teal-border: rgba(34, 211, 238, 0.34);

    --purple: #c4b5fd;
    --purple-bg: rgba(139, 92, 246, 0.14);
    --purple-border: rgba(196, 181, 253, 0.34);

    --green: #34d399;
    --green-bg: rgba(16, 185, 129, 0.13);
    --green-border: rgba(52, 211, 153, 0.34);

    --amber: #fbbf24;
    --amber-bg: rgba(245, 158, 11, 0.13);
    --amber-border: rgba(251, 191, 36, 0.34);

    --red: #fb7185;
    --red-bg: rgba(244, 63, 94, 0.14);
    --red-border: rgba(251, 113, 133, 0.34);

    --slate: #94a3b8;
    --slate-bg: rgba(148, 163, 184, 0.11);
    --slate-border: rgba(148, 163, 184, 0.26);

    --code-bg: #080c12;
    --code-text: #dbe6f5;
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.25);
    --shadow-md: 0 6px 24px rgba(0, 0, 0, 0.32);
  }
}

* { box-sizing: border-box; }
body {
  margin: 0;
  font-family: var(--sans);
  background: var(--bg);
  color: var(--text);
  line-height: 1.55;
  font-size: 14px;
  -webkit-font-smoothing: antialiased;
}
code {
  font-family: var(--mono);
  font-size: 0.9em;
  background: var(--panel-3);
  padding: 1px 5px;
  border-radius: 5px;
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
  box-shadow: var(--shadow-sm);
}
.brand { display: flex; align-items: center; gap: 12px; }
.live-badge {
  color: #fff; background: #e11d48; border-radius: 999px; padding: 3px 10px;
  font-size: 11.5px; font-weight: 700; letter-spacing: .04em; align-self: center;
  animation: live-pulse 1.6s ease-in-out infinite;
}
@keyframes live-pulse { 50% { opacity: .55; } }
.brand-badge {
  background: linear-gradient(135deg, #4338ca, #0e7490);
  color: #fff;
  font-weight: 700;
  font-family: var(--mono);
  font-size: 11.5px;
  padding: 5px 10px;
  border-radius: 8px;
  letter-spacing: .02em;
}
.brand-title { font-weight: 700; font-size: 15.5px; letter-spacing: -0.01em; }
.brand-sub {
  color: var(--muted);
  font-size: 12px;
  font-family: var(--mono);
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  margin-top: 2px;
}
.meta-chip {
  background: var(--panel-2);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 1px 6px;
  font-size: 11.5px;
  color: var(--text-soft);
}

.actions { display: flex; gap: 8px; flex-wrap: wrap; }
button, .btn {
  background: var(--panel);
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 12px;
  font-size: 12.5px;
  font-weight: 550;
  cursor: pointer;
  text-decoration: none;
  font-family: var(--sans);
  display: inline-flex;
  align-items: center;
  gap: 5px;
  transition: border-color .14s, color .14s, background .14s;
}
button:hover, .btn:hover { border-color: var(--blue); color: var(--blue); background: var(--blue-bg); }

.container {
  max-width: 1100px;
  margin: 0 auto;
  padding: 24px 20px 72px;
}

/* Semantic Pills */
.pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 650;
  font-family: var(--mono);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.pill-blue, .pill-llm { background: var(--blue-bg); color: var(--blue); border: 1px solid var(--blue-border); }
.pill-teal, .pill-remote { background: var(--teal-bg); color: var(--teal); border: 1px solid var(--teal-border); }
.pill-purple, .pill-refusal { background: var(--purple-bg); color: var(--purple); border: 1px solid var(--purple-border); }
.pill-green, .pill-pass, .pill-ok { background: var(--green-bg); color: var(--green); border: 1px solid var(--green-border); }
.pill-amber, .pill-warn, .pill-warning { background: var(--amber-bg); color: var(--amber); border: 1px solid var(--amber-border); }
.pill-red, .pill-fail, .pill-error { background: var(--red-bg); color: var(--red); border: 1px solid var(--red-border); }
.pill-slate, .pill-info { background: var(--slate-bg); color: var(--slate); border: 1px solid var(--slate-border); }

/* 1. Hero Goal & Summary Banner */
.hero {
  background: var(--panel);
  border: 1px solid var(--border);
  border-top: 4px solid var(--blue);
  border-radius: 14px;
  padding: 20px 24px;
  box-shadow: var(--shadow-md);
}
.hero-kicker {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}
.hero-headline {
  font-size: 20px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.35;
  margin: 0 0 6px;
  color: var(--text);
}
.hero-prompt {
  font-size: 14.5px;
  font-weight: 500;
  line-height: 1.5;
  margin: 0;
  color: var(--text-soft);
}
.hero-note {
  font-size: 12px;
  color: var(--muted);
  margin-top: 8px;
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(205px, 1fr));
  gap: 10px;
  margin-top: 16px;
}
.kpi-card {
  background: var(--panel-2);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 11px 13px;
}
.kpi-label {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: .05em;
  color: var(--muted);
}
.kpi-val {
  font-size: 17px;
  font-weight: 700;
  font-family: var(--mono);
  font-variant-numeric: tabular-nums;
  margin-top: 3px;
  color: var(--text);
}
.kpi-sub {
  font-size: 12px;
  color: var(--muted);
  margin-top: 2px;
}
.outcome-banner {
  margin-top: 14px;
  padding: 10px 14px;
  border-radius: 10px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 13px;
  font-weight: 550;
}
.outcome-banner.tone-green { background: var(--green-bg); border: 1px solid var(--green-border); color: var(--green); }
.outcome-banner.tone-amber { background: var(--amber-bg); border: 1px solid var(--amber-border); color: var(--amber); }
.outcome-banner.tone-red { background: var(--red-bg); border: 1px solid var(--red-border); color: var(--red); }

.answer-box {
  margin: 12px 0 4px; padding: 12px 14px; border-radius: 10px;
  background: var(--blue-bg); border: 1px solid var(--blue-border);
}
.answer-kicker { font-size: 11px; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; color: var(--blue); margin-bottom: 4px; }
.answer-text { white-space: pre-wrap; font-size: 14px; line-height: 1.5; color: var(--text); }

/* Under-the-Hood Educational MCP Primer */
.primer-card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 14px 18px;
  box-shadow: var(--shadow-sm);
}
.primer-card summary {
  font-size: 14px;
  font-weight: 700;
  color: var(--text);
  cursor: pointer;
  list-style: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.primer-card summary::-webkit-details-marker { display: none; }
.primer-intro {
  font-size: 13px;
  color: var(--text-soft);
  margin: 10px 0 12px;
}
.flow-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
}
.flow-stage {
  background: var(--panel-2);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px 13px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.flow-stage-head {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 700;
  font-size: 13px;
}
.stage-num {
  width: 22px;
  height: 22px;
  border-radius: 6px;
  background: var(--blue-bg);
  color: var(--blue);
  border: 1px solid var(--blue-border);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-family: var(--mono);
  font-size: 11.5px;
  font-weight: 700;
  flex-shrink: 0;
}
.flow-desc { font-size: 12.5px; color: var(--text-soft); line-height: 1.48; }
.flow-obs {
  margin-top: auto;
  padding-top: 6px;
  border-top: 1px dashed var(--border);
  font-family: var(--mono);
  font-size: 11.5px;
  color: var(--muted);
}
.legend-strip {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 12px;
  color: var(--muted);
}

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
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: .06em;
  font-weight: 700;
  color: var(--muted);
  margin: 0;
}

/* 2. Security & Preflight Checklist */
.security-panel {
  background: var(--panel);
  border: 1px solid var(--border);
  border-left: 4px solid var(--green);
  border-radius: 12px;
  padding: 14px 16px;
  margin-bottom: 12px;
  box-shadow: var(--shadow-sm);
}
.security-panel.status-warn { border-left-color: var(--amber); }
.security-panel.status-fail { border-left-color: var(--red); }
.sec-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.sec-title { font-weight: 700; font-size: 14px; display: flex; align-items: center; gap: 8px; }
.sec-detail { font-size: 13px; color: var(--text-soft); margin-top: 4px; }
.rule-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}
.rule-chip {
  font-size: 11.5px;
  padding: 3px 9px;
  border-radius: 7px;
  background: var(--panel-2);
  border: 1px solid var(--border);
  color: var(--text-soft);
}
.rule-chip.ok { border-color: var(--green-border); background: var(--green-bg); color: var(--green); }
.rule-chip.hit { border-color: var(--red-border); background: var(--red-bg); color: var(--red); font-weight: 650; }
.findings-table {
  margin-top: 10px;
  border: 1px solid var(--amber-border);
  border-radius: 9px;
  overflow-x: auto;
}

.check-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 10px;
}
.check-tile {
  background: var(--panel);
  border: 1px solid var(--border);
  border-left: 3px solid var(--slate);
  border-radius: 10px;
  padding: 11px 13px;
  box-shadow: var(--shadow-sm);
}
.check-tile.status-pass { border-left-color: var(--green); }
.check-tile.status-warn { border-left-color: var(--amber); background: var(--amber-bg); }
.check-tile.status-fail { border-left-color: var(--red); background: var(--red-bg); }
.check-tile.status-info { border-left-color: var(--blue); }
.check-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.check-name { font-weight: 650; font-size: 13px; }
.check-detail { font-size: 12.5px; color: var(--muted); margin-top: 4px; word-break: break-word; }

/* Filter toolbar */
.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  align-items: center;
  margin-bottom: 14px;
}
.filter-btn.active, .tab-btn.active, .cat-btn.active {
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
  border-radius: 8px;
  padding: 7px 12px;
  font-size: 13px;
}

/* 3. Top-Down Story Spine */
.timeline {
  position: relative;
  padding-left: 38px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.timeline::before {
  content: "";
  position: absolute;
  left: 14px;
  top: 14px;
  bottom: 14px;
  width: 2px;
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
  top: 13px;
  width: 28px;
  height: 28px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-family: var(--mono);
  font-size: 12px;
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
  border: 1px solid var(--border);
  border-left: 4px solid var(--border-strong);
  border-radius: 12px;
  overflow: hidden;
  box-shadow: var(--shadow-sm);
  transition: box-shadow .15s, border-color .15s;
}
.story-node.highlight .step-card {
  border-color: var(--blue);
  box-shadow: 0 0 0 3px var(--blue-bg);
}
.tone-slate .step-card { border-left-color: var(--slate); }
.tone-blue .step-card { border-left-color: var(--blue); }
.tone-teal .step-card { border-left-color: var(--teal); }
.tone-purple .step-card { border-left-color: var(--purple); }
.tone-green .step-card { border-left-color: var(--green); }
.tone-amber .step-card { border-left-color: var(--amber); }
.tone-red .step-card { border-left-color: var(--red); }

.step-banner {
  padding: 11px 16px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  background: var(--panel-2);
  border-bottom: 1px solid var(--border);
  cursor: pointer;
  user-select: none;
}
.tone-red .step-banner { background: var(--red-bg); }
.tone-amber .step-banner { background: var(--amber-bg); }
.tone-purple .step-banner { background: var(--purple-bg); }
.step-card.collapsed .step-banner { border-bottom: none; }
.step-card.collapsed .step-body { display: none; }
.chevron {
  display: inline-block;
  font-size: 10px;
  color: var(--muted);
  transition: transform .15s;
  margin-right: 4px;
}
.step-card.collapsed .chevron { transform: rotate(-90deg); }
.collapsed-preview {
  display: none;
  font-size: 12px;
  font-weight: 500;
  color: var(--muted);
  font-family: var(--mono);
  margin-left: 6px;
}
.step-card.collapsed .collapsed-preview { display: inline; }

.lat-wrap {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-family: var(--mono);
  font-variant-numeric: tabular-nums;
  font-size: 11.5px;
}
.lat-track {
  width: 60px;
  height: 6px;
  background: rgba(100, 116, 139, 0.16);
  border-radius: 99px;
  overflow: hidden;
  display: inline-block;
}
.lat-fill { height: 100%; border-radius: 99px; background: var(--blue); }
.lat-fill.hot { background: var(--amber); }
.lat-fill.err { background: var(--red); }
.lat-fill.remote { background: var(--teal); }

.step-headline {
  font-weight: 650;
  font-size: 14px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
}
.step-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-family: var(--mono);
  font-size: 11.5px;
  color: var(--muted);
}

.step-body { padding: 14px 16px; }
.human-lead {
  font-size: 13.5px;
  margin: 0 0 12px;
  color: var(--text-soft);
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
  border-radius: 10px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  background: var(--panel-2);
}
.mini-box.box-ai { border-top: 3px solid var(--blue); }
.mini-box.box-srv { border-top: 3px solid var(--green); }
.mini-box.box-remote { border-top: 3px solid var(--teal); }
.mini-box.box-refusal { border-top: 3px solid var(--purple); }
.mini-box.box-err { border-top: 3px solid var(--red); }
.mini-title {
  font-size: 11px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: .05em;
  margin-bottom: 8px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
}
.box-ai .mini-title { color: var(--blue); }
.box-srv .mini-title { color: var(--green); }
.box-remote .mini-title { color: var(--teal); }
.box-refusal .mini-title { color: var(--purple); }
.box-err .mini-title { color: var(--red); }

.resp-stats {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}
.arg-chips, .out-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.arg-chip, .out-chip {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 3px 8px;
  font-family: var(--mono);
  font-size: 11.5px;
  word-break: break-all;
}
.arg-chip strong { color: var(--blue); }
.out-chip { border-color: var(--green-border); }
.out-chip strong { color: var(--green); }
.box-remote .out-chip { border-color: var(--teal-border); }
.box-remote .out-chip strong { color: var(--teal); }
.box-refusal .out-chip { border-color: var(--purple-border); }
.box-refusal .out-chip strong { color: var(--purple); }

.preview-snippet {
  margin-top: 8px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 8px 10px;
  font-family: var(--mono);
  font-size: 11.5px;
  color: var(--text-soft);
  max-height: 150px;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
}
.error-box {
  margin-top: 6px;
  background: var(--red-bg);
  color: var(--red);
  border: 1px solid var(--red-border);
  border-radius: 8px;
  padding: 9px 11px;
  font-family: var(--mono);
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}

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

/* Compact clickable Step Map */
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
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
  font-family: var(--mono);
  text-decoration: none;
  border: 1px solid var(--border);
  background: var(--panel-2);
  color: var(--text-soft);
  cursor: pointer;
}
.map-chip:hover { border-color: var(--blue); color: var(--blue); }
.map-chip.tone-green { background: var(--green-bg); border-color: var(--green-border); color: var(--green); }
.map-chip.tone-teal { background: var(--teal-bg); border-color: var(--teal-border); color: var(--teal); }
.map-chip.tone-purple { background: var(--purple-bg); border-color: var(--purple-border); color: var(--purple); }
.map-chip.tone-amber { background: var(--amber-bg); border-color: var(--amber-border); color: var(--amber); }
.map-chip.tone-red { background: var(--red-bg); border-color: var(--red-border); color: var(--red); }

.setup-strip {
  background: var(--panel);
  border: 1px solid var(--green-border);
  border-left: 4px solid var(--green);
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
  font-size: 12.5px;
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

.bullet-list { margin: 4px 0 0; padding-left: 18px; font-size: 13px; color: var(--text-soft); }
.bullet-list li { margin-bottom: 4px; }
.check-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }

/* Stacked timing bar */
.timing-wrap { margin-top: 10px; }
.timing-bar {
  height: 8px;
  border-radius: 99px;
  background: var(--slate-bg);
  overflow: hidden;
  display: flex;
  margin-bottom: 5px;
}
.t-dispatch { background: #64748b; }
.t-queue { background: #f59e0b; }
.t-cold { background: #8b5cf6; }
.t-compute { background: #10b981; }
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
.drawer-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 6px;
}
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
  background: var(--panel);
  border: 1.5px solid var(--green-border);
  border-left: 4px solid var(--green);
  border-radius: 14px;
  padding: 18px 20px;
  box-shadow: var(--shadow-sm);
}
.result-card.tone-red { border-color: var(--red-border); border-left-color: var(--red); }
.result-card.tone-purple { border-color: var(--purple-border); border-left-color: var(--purple); }
.metric-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(185px, 1fr));
  gap: 10px;
  margin-top: 12px;
}
.metric-tile {
  background: var(--panel-2);
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 10px 12px;
}
.metric-label { font-size: 11px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
.metric-val { font-size: 15px; font-weight: 700; font-family: var(--mono); margin-top: 3px; word-break: break-word; }

/* Tool Catalog Explorer */
.catalog-shell {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 16px 18px;
  box-shadow: var(--shadow-sm);
}
.usage-meter-wrap {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin: 10px 0 12px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--panel-2);
  border: 1px solid var(--border);
}
.usage-bar {
  width: 180px;
  height: 8px;
  background: var(--border);
  border-radius: 99px;
  overflow: hidden;
}
.usage-bar-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--blue), var(--teal));
  border-radius: 99px;
}
.tool-jump-btn {
  padding: 2px 8px;
  font-size: 11px;
  font-family: var(--mono);
  border-radius: 999px;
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
.stat-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .04em; }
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
th { color: var(--muted); font-weight: 700; font-size: 11px; text-transform: uppercase; letter-spacing: .04em; background: var(--panel-2); }
tr:last-child td { border-bottom: none; }
tr:hover td { background: var(--panel-2); }
.hint { font-size: 12px; color: var(--muted); font-family: var(--mono); }
.empty { color: var(--muted); padding: 24px; text-align: center; }
"""

_SESSION_JS = r"""
const DATA = window.__MCP_GLASSBOX__;
const REDACTED = window.__MCP_GLASSBOX_REDACTED__;
const INFERRED_GOAL = window.__MCP_GLASSBOX_GOAL__;

let activeFilter = "all";
let searchQuery = "";
let showSetup = false;
let catalogFilter = "used";
let catalogSearch = "";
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

function fmtBytes(n) {
  if (n == null || isNaN(n) || n <= 0) return "";
  if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
  return `${Math.round(n)} B`;
}

function shortPath(s) {
  const str = String(s ?? "");
  if (str.includes("/") && str.length > 44) {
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

function bridgeHost() {
  const url = (DATA.environment && DATA.environment.remote_bridge_url) || "";
  if (!url) return "";
  try { return new URL(url).host; } catch (e) { return url; }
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

function computeToolStats() {
  const toolSteps = (DATA.steps || []).filter(s => s.kind === "tool_call");
  const stats = {};
  for (const s of toolSteps) {
    const name = s.tool_name || s.title;
    if (!stats[name]) {
      stats[name] = { calls: 0, ok: 0, errors: 0, warnings: 0, refusals: 0, totalMs: 0, steps: [] };
    }
    const st = stats[name];
    st.calls += 1;
    if (s.status === "error") st.errors += 1;
    else if (s.status === "refusal") st.refusals += 1;
    else if (s.status === "warning") st.warnings += 1;
    else st.ok += 1;
    st.totalMs += Number(s.duration_ms || 0);
    st.steps.push(s.step_id);
  }
  return stats;
}

function renderHero() {
  const host = document.getElementById("hero-box");
  const summary = DATA.summary || {};
  const toolSteps = (DATA.steps || []).filter(s => s.kind === "tool_call");
  const okCalls = toolSteps.filter(s => s.status === "ok" || s.status === "warning").length;
  const errCalls = toolSteps.filter(s => s.status === "error").length;
  const distinctUsed = new Set(toolSteps.map(s => s.tool_name).filter(Boolean)).size;
  const catalogCount = (DATA.tool_catalog || []).length || (DATA.available_tools || []).length;
  const avgMs = toolSteps.length
    ? toolSteps.reduce((a, s) => a + Number(s.duration_ms || 0), 0) / toolSteps.length
    : 0;
  const slowest = toolSteps.reduce(
    (best, s) => (!best || Number(s.duration_ms || 0) > Number(best.duration_ms || 0) ? s : best),
    null
  );

  const hasPrompt = Boolean((DATA.user_prompt || "").trim());
  const promptText = hasPrompt ? DATA.user_prompt : INFERRED_GOAL;
  const kickerBadge = hasPrompt
    ? `<span class="pill pill-blue">User Prompt</span>`
    : `<span class="pill pill-blue">Session Overview</span>`;

  const headline = toolSteps.length
    ? `This session made ${toolSteps.length} tool call${toolSteps.length === 1 ? "" : "s"} across ${distinctUsed} distinct tool${distinctUsed === 1 ? "" : "s"}${catalogCount ? ` (${catalogCount} available)` : ""}`
    : `Connected to ${DATA.server_name} — ${catalogCount} tool${catalogCount === 1 ? "" : "s"} discovered, no tool calls recorded yet`;

  const note = hasPrompt
    ? ""
    : `<div class="hero-note">MCP servers do not receive your raw chat prompt; Glassbox summarizes what happened directly from the JSON-RPC wire traffic (pass <code>MCP_GLASSBOX_PROMPT</code> or <code>mcp-glassbox annotate</code> to attach the verbatim prompt).</div>`;

  const venues = (summary.venues || []).filter(v => v && v !== "local");
  const bHost = bridgeHost();
  const connLabel = bHost
    ? `${DATA.transport} → ${bHost}`
    : (venues.length ? `${DATA.transport} · ${venues.join(", ")}` : `${DATA.transport} (local)`);
  const clientStr = `${DATA.client_name || ""} ${DATA.client_version || ""}`.trim() || "unknown client";
  const protoStr = DATA.protocol_version ? `MCP ${DATA.protocol_version}` : "protocol not observed";

  const poisonChk = (DATA.preflight_checks || []).find(c => c.id === "lint_tool_poisoning");
  const secBadge = poisonChk
    ? (poisonChk.status === "pass" ? "Clean (passed)" : "Flagged (review)")
    : `${summary.checks_passed || 0} checks passed`;

  const tone = summary.errors ? "tone-red" : (summary.warnings || summary.checks_warned ? "tone-amber" : "tone-green");
  const leadWord = summary.errors ? "Finished with errors" : (summary.warnings ? "Completed with warnings" : "Completed cleanly");
  const refusalNote = summary.refusals ? ` · ${summary.refusals} guardrail refusal(s)` : "";
  const errNote = errCalls ? ` · ${errCalls} failed call(s)` : "";

  host.innerHTML = `
    <div class="hero-kicker">
      ${kickerBadge}
      <span class="hint">${esc(DATA.server_name)} ${esc(DATA.server_version || "")} · ${esc(DATA.created_at)}</span>
    </div>
    <h1 class="hero-headline">${esc(headline)}</h1>
    <p class="hero-prompt">${esc(promptText)}</p>
    ${note}
    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label">Tool Calls</div>
        <div class="kpi-val">${toolSteps.length}</div>
        <div class="kpi-sub">${okCalls} succeeded${errCalls ? ` · ${errCalls} error${errCalls === 1 ? "" : "s"}` : ""}${catalogCount ? ` · ${distinctUsed}/${catalogCount} tools used` : ""}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Total Elapsed</div>
        <div class="kpi-val">${fmtMs(summary.total_duration_ms)}</div>
        <div class="kpi-sub">${toolSteps.length ? `avg ${fmtMs(avgMs)} / call` + (slowest ? ` · slowest: ${esc(slowest.tool_name || slowest.title)}` : "") : "setup & discovery only"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Tool Poisoning &amp; Checks</div>
        <div class="kpi-val">${esc(secBadge)}</div>
        <div class="kpi-sub">${summary.checks_passed || 0} passed${summary.checks_warned ? ` · ${summary.checks_warned} warn` : ""}${summary.checks_failed ? ` · ${summary.checks_failed} fail` : ""}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">MCP Transport &amp; Client</div>
        <div class="kpi-val" style="font-size:14px;">${esc(connLabel)}</div>
        <div class="kpi-sub">${esc(protoStr)} · ${esc(clientStr)}</div>
      </div>
    </div>
    <div class="outcome-banner ${tone}">
      <span>${leadWord} across ${summary.total_steps || 0} recorded steps${refusalNote}${errNote}</span>
      <span class="hint" style="color:inherit;">Click any step below to inspect JSON-RPC wire payloads</span>
    </div>
  `;
}

function renderMcpPrimer() {
  const host = document.getElementById("primer-host");
  const steps = DATA.steps || [];
  const spawnStep = steps.find(s => s.kind === "process");
  const hsStep = steps.find(s => s.method === "initialize" || s.method === "server/discover");
  const listStep = steps.find(s => s.method === "tools/list");
  const toolSteps = steps.filter(s => s.kind === "tool_call");
  const errSteps = toolSteps.filter(s => s.status === "error");
  const retries = toolSteps.filter(s => Boolean(s.caused_by_step_id));
  const bHost = bridgeHost();

  const schemaBytes = listStep && listStep.result_summary ? Number(listStep.result_summary.schema_bytes || 0) : 0;
  const approxTokens = schemaBytes ? Math.round(schemaBytes / 4) : 0;
  const toolCount = (DATA.tool_catalog || []).length || (DATA.available_tools || []).length;
  const totalRespBytes = toolSteps.reduce(
    (acc, s) => acc + Number((s.routing && s.routing.response_bytes) || 0), 0
  );

  const transportObs = bHost
    ? `Spawned ${DATA.transport} bridge to ${bHost}` + (spawnStep ? ` in ${fmtMs(spawnStep.duration_ms)}` : "")
    : (spawnStep ? `Spawned child process on stdio in ${fmtMs(spawnStep.duration_ms)}` : `Transport: ${DATA.transport}`);

  const hsObs = hsStep
    ? `${hsStep.method} → ${DATA.server_name} ${DATA.server_version || ""} (MCP ${DATA.protocol_version || "?"}) in ${fmtMs(hsStep.duration_ms)}`
    : `Protocol: ${DATA.protocol_version || "not captured in this trace"}`;

  const listObs = listStep
    ? `tools/list returned ${toolCount} tools (${fmtBytes(schemaBytes) || "schema"}, ~${approxTokens.toLocaleString()} context tokens) in ${fmtMs(listStep.duration_ms)}`
    : `${toolCount} tool(s) recorded`;

  const callObs = toolSteps.length
    ? `${toolSteps.length} tools/call exchanges · ${errSteps.length} error(s) · ${retries.length} retry(s)` + (totalRespBytes ? ` · ${fmtBytes(totalRespBytes)} returned` : "")
    : `No tools/call messages recorded yet`;

  host.innerHTML = `
    <details class="primer-card" open>
      <summary>
        <span>How MCP Works Under the Hood — Traced From This Session's Logs</span>
        <span class="pill pill-blue">JSON-RPC 2.0 Lifecycle</span>
      </summary>
      <p class="primer-intro">
        The <strong>Model Context Protocol (MCP)</strong> connects an AI host (here <code>${esc(DATA.client_name || "MCP client")}</code>) to an external tool server (<code>${esc(DATA.server_name)}</code>) using structured <strong>JSON-RPC 2.0</strong> request/response messages. Every step below is a real message captured off the wire by Glassbox:
      </p>
      <div class="flow-grid">
        <div class="flow-stage">
          <div class="flow-stage-head"><span class="stage-num">1</span><span>Transport &amp; Launch</span></div>
          <div class="flow-desc">The AI host opens a bidirectional JSON-RPC channel (local <code>stdio</code> pipes, a remote bridge like <code>mcp-remote</code>, or Streamable HTTP). Every line on <code>stdout</code>/<code>stdin</code> is a JSON object with an <code>id</code> and <code>method</code>.</div>
          <div class="flow-obs">${esc(transportObs)}</div>
        </div>
        <div class="flow-stage">
          <div class="flow-stage-head"><span class="stage-num">2</span><span>Handshake &amp; Capabilities</span></div>
          <div class="flow-desc">Client and server exchange <code>initialize</code> or <code>server/discover</code> to agree on the MCP protocol revision, identify themselves, declare capabilities (tools, resources), and share server-level instructions.</div>
          <div class="flow-obs">${esc(hsObs)}</div>
        </div>
        <div class="flow-stage">
          <div class="flow-stage-head"><span class="stage-num">3</span><span>Tool Discovery &amp; Security Scan</span></div>
          <div class="flow-desc">The client calls <code>tools/list</code> and injects every tool's name, description, and JSON Schema into the LLM's context. Glassbox scans all descriptions and parameters for <strong>tool poisoning</strong> (hidden prompts or key theft) before trusting them.</div>
          <div class="flow-obs">${esc(listObs)}</div>
        </div>
        <div class="flow-stage">
          <div class="flow-stage-head"><span class="stage-num">4</span><span>Tool Execution Loop</span></div>
          <div class="flow-desc">For each action, the AI picks a tool + arguments and sends <code>tools/call</code>. The server runs the operation (API, DB, HPC, or local code) and returns <code>content</code> blocks plus an <code>isError</code> flag so the AI can iterate or recover.</div>
          <div class="flow-obs">${esc(callObs)}</div>
        </div>
      </div>
      <div class="legend-strip">
        <strong>Color guide:</strong>
        <span class="pill pill-green">Succeeded</span>
        <span class="pill pill-teal">Remote / Bridge</span>
        <span class="pill pill-amber">Warning / Security Alert</span>
        <span class="pill pill-red">Error</span>
        <span class="pill pill-purple">Guardrail Refusal / Retry</span>
        <span class="pill pill-slate">Setup / Handshake</span>
      </div>
    </details>
  `;
}

function renderSecurityPanel(checks) {
  const host = document.getElementById("security-host");
  const poison = checks.find(c => c.id === "lint_tool_poisoning");
  const inst = checks.find(c => c.id === "lint_server_instructions");
  const drift = checks.find(c => c.id === "lint_tool_drift");
  if (!poison && !inst && !drift) {
    host.innerHTML = "";
    return;
  }
  const primary = poison || inst || drift;
  const ev = (poison && poison.evidence) || {};
  const summary = ev.scan_summary || {};
  const findings = ev.findings || [];
  const rulesChecked = summary.rule_families_checked || [];
  const langs = summary.languages_covered || [];
  const byCat = summary.findings_by_category || {};
  const anyWarn = [poison, inst, drift].some(c => c && c.status !== "pass");

  const ruleChipsHtml = rulesChecked.length
    ? `<div class="rule-pills">${rulesChecked.map(r => {
        const lower = r.toLowerCase();
        const hit =
          (lower.includes("prompt injection") && byCat.prompt_injection) ||
          (lower.includes("secrecy") && byCat.secrecy) ||
          (lower.includes("private key") && (byCat.credential_theft || byCat.secret_leak)) ||
          (lower.includes("hidden xml") && byCat.hidden_markup) ||
          (lower.includes("unicode") && byCat.obfuscation) ||
          (lower.includes("base64") && findings.some(f => (f.signs || []).some(s => s.includes("base64")))) ||
          (lower.includes("cross-tool") && (byCat.tool_hijack || byCat.exfiltration)) ||
          (lower.includes("oversized") && (byCat.oversized || (drift && drift.status === "warn")));
        return `<span class="rule-chip ${hit ? "hit" : "ok"}">${hit ? "!" : "✓"} ${esc(r)}</span>`;
      }).join("")}</div>`
    : "";

  const findingsRows = [];
  for (const f of findings) {
    const matches = (f.matches && f.matches.length)
      ? f.matches
      : (f.signs || []).map(s => ({ rule: s, category: "security", severity: f.severity || "high", field: "schema", snippet: "" }));
    for (const m of matches) {
      findingsRows.push(`
        <tr>
          <td><strong>${esc(f.tool)}</strong></td>
          <td class="hint">${esc(m.field || "description")}</td>
          <td><span class="pill ${m.severity === "high" ? "pill-red" : "pill-amber"}">${esc(m.severity || "warn")}</span></td>
          <td>${esc(m.rule)}</td>
          <td class="hint" style="max-width:340px;">${esc(m.snippet || "—")}</td>
        </tr>
      `);
    }
  }
  if (inst && inst.status === "warn" && inst.evidence && inst.evidence.matches) {
    for (const m of inst.evidence.matches) {
      findingsRows.push(`
        <tr>
          <td><strong>server.instructions</strong></td>
          <td class="hint">${esc(m.field || "instructions")}</td>
          <td><span class="pill pill-red">${esc(m.severity || "high")}</span></td>
          <td>${esc(m.rule)}</td>
          <td class="hint" style="max-width:340px;">${esc(m.snippet || "—")}</td>
        </tr>
      `);
    }
  }

  const findingsHtml = findingsRows.length
    ? `<div class="findings-table"><table><thead><tr><th>Target</th><th>Field</th><th>Severity</th><th>Detected Signal</th><th>Matched Snippet</th></tr></thead><tbody>${findingsRows.join("")}</tbody></table></div>`
    : "";

  const extraNotes = [];
  if (inst) extraNotes.push(`Server instructions: ${inst.detail}`);
  if (drift) extraNotes.push(`Mid-session drift: ${drift.detail}`);

  host.innerHTML = `
    <div class="security-panel status-${anyWarn ? "warn" : "pass"}">
      <div class="sec-head">
        <div class="sec-title">
          <span>Security &amp; Tool Poisoning Scan</span>
          ${statusPill(anyWarn ? "warn" : "pass")}
          ${summary.tools_scanned ? `<span class="pill pill-slate">${summary.tools_scanned} tools · ${summary.fields_scanned || 0} fields</span>` : ""}
          ${langs.length ? `<span class="pill pill-blue">${langs.length} languages</span>` : ""}
        </div>
        ${langs.length ? `<span class="hint" title="${esc(langs.join(", "))}">Coverage: ${esc(langs.slice(0, 6).join(", "))}${langs.length > 6 ? ` +${langs.length - 6} more` : ""}</span>` : ""}
      </div>
      <div class="sec-detail">${esc(primary.detail || "")}</div>
      ${extraNotes.length ? `<div class="hint" style="margin-top:4px;">${esc(extraNotes.join(" · "))}</div>` : ""}
      ${ruleChipsHtml}
      ${findingsHtml}
      ${primary.repair ? `<div class="warn-callout" style="margin-top:10px;"><strong>Recommended action:</strong> ${esc(primary.repair)}</div>` : ""}
    </div>
  `;
}

function renderPreflight() {
  const host = document.getElementById("preflight-grid");
  const checks = DATA.preflight_checks || [];
  renderSecurityPanel(checks);
  const otherChecks = checks.filter(
    c => !["lint_tool_poisoning", "lint_server_instructions", "lint_tool_drift"].includes(c.id)
  );
  if (!otherChecks.length) {
    host.innerHTML = checks.length ? "" : `<div class="empty">No preflight checks recorded.</div>`;
    return;
  }
  host.innerHTML = otherChecks.map(c => `
    <div class="check-tile status-${esc(c.status)}">
      <div class="check-top">
        <span class="check-name">${esc(c.label || c.id)}</span>
        ${statusPill(c.status)}
      </div>
      <div class="check-detail">${esc(c.detail || c.category)}</div>
      ${c.repair ? `<div style="margin-top:5px;font-size:12px;color:var(--amber);"><strong>Fix:</strong> ${esc(c.repair)}</div>` : ""}
      ${c.evidence && Object.keys(c.evidence).length ? `
        <details>
          <summary>View check evidence</summary>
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
  if (!entries.length) return `<div class="hint" style="margin-top:6px;">No arguments passed.</div>`;
  return `<div class="arg-chips">${entries.map(([k, v]) =>
    `<span class="arg-chip" title="${esc(String(v ?? ""))}"><strong>${esc(k)}</strong> = ${esc(fmtValue(v))}</span>`
  ).join("")}</div>`;
}

function renderKeyOutputs(step) {
  const res = step.result_summary || {};
  const skip = new Set([
    "status", "outcome", "top_level_keys", "physically_interpretable",
    "operation", "error_code", "area_units", "units", "image_delivery", "truncated",
  ]);
  const priority = [
    "total_area", "zonal_mean_values", "lat_bins", "value", "mean", "min", "max",
    "mean_area", "mean_face_area", "n_face_retained", "n_face_source", "target_n_face",
    "n_face", "n_node", "n_edge", "total_files", "output_path", "artifact_path",
    "render_mode", "format", "default_endpoint", "title", "name", "results",
    "totalCount", "totalSize", "accountId", "url",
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
    <div style="font-size:11px;text-transform:uppercase;color:var(--muted);margin-top:9px;font-weight:700;">Extracted Output Fields</div>
    <div class="out-grid">
      ${items.slice(0, 8).map(([k, disp, raw]) =>
        `<span class="out-chip" title="${esc(raw)}"><strong>${esc(humanKey(k))}</strong>: ${esc(disp)}</span>`
      ).join("")}
    </div>
  `;
}

function renderServerFallbackPreview(step) {
  const raw = step.raw_result_excerpt || (step.wire_response && step.wire_response.result);
  if (!raw || (typeof raw === "object" && !Object.keys(raw).length)) return "";
  const text = typeof raw === "string" ? raw : JSON.stringify(raw, null, 2);
  if (!text || text === "{}") return "";
  const clipped = text.length > 650 ? text.slice(0, 650) + "\n…" : text;
  return `
    <div style="font-size:11px;text-transform:uppercase;color:var(--muted);margin-top:9px;font-weight:700;">Response Preview</div>
    <div class="preview-snippet">${esc(clipped)}</div>
  `;
}

function renderErrorBlock(errorStr) {
  if (!errorStr) return "";
  const text = String(errorStr);
  if (text.length <= 360) {
    return `<div class="error-box">${esc(text)}</div>`;
  }
  const head = text.slice(0, 260).replace(/\s+/g, " ").trim() + "…";
  return `
    <div class="error-box">${esc(head)}</div>
    <details>
      <summary>View full error payload (${fmtBytes(text.length)})</summary>
      <pre>${esc(text)}</pre>
    </details>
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
  if (res.title) return shortPath(res.title);
  if (res.results) return String(res.results);
  if (res.totalCount != null) return `${res.totalCount} matches`;
  if (res.totalSize != null) return `${res.totalSize} matches`;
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
  const bHost = bridgeHost();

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
      : (bHost
        ? `<span class="pill pill-teal">BRIDGE · ${esc(bHost)}</span>`
        : `<span class="pill pill-slate">${DATA.transport === "http" ? "HTTP SERVER" : "STDIO SERVER"}</span>`);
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
    const fillCls = s.status === "error" ? "err" : (isHot ? "hot" : (isRemote || bHost ? "remote" : ""));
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

    const srvBoxClass = s.status === "error"
      ? "box-err"
      : (s.status === "refusal" ? "box-refusal" : ((isRemote || bHost) ? "box-remote" : "box-srv"));
    const aiText = llm.intent || llm.summary || `Called ${s.title}`;

    const cleanReasoning = (s.reasoning || []).filter(
      r => r !== "Executed locally on the MCP server host." || (s.reasoning || []).length === 1
    );

    const r = s.routing || {};
    const statPills = [];
    if (r.result_kind) statPills.push(`<span class="pill pill-slate">${esc(String(r.result_kind).toUpperCase())}</span>`);
    if (r.response_bytes) statPills.push(`<span class="pill pill-slate">${esc(fmtBytes(r.response_bytes))}</span>`);
    if (r.approx_tokens) statPills.push(`<span class="pill pill-slate">~${Number(r.approx_tokens).toLocaleString()} tok</span>`);
    if (r.http_status) statPills.push(`<span class="pill pill-slate">HTTP ${esc(r.http_status)}</span>`);
    const statsRow = statPills.length ? `<div class="resp-stats">${statPills.join("")}</div>` : "";

    const keyOutHtml = renderKeyOutputs(s);
    const fallbackNote = (!cleanReasoning.length && !s.error && !refusalHtml && !keyOutHtml)
      ? `<div style="font-size:13px;color:var(--text-soft);">${esc(s.summary || `Completed ${s.tool_name || s.method || "request"} in ${fmtMs(durMs)}.`)}</div>`
      : "";
    const previewHtml = (!keyOutHtml && !s.error) ? renderServerFallbackPreview(s) : "";

    const detailsBody = {
      wire_request: s.wire_request || { method: s.method, params: s.arguments },
      wire_response: s.wire_response || s.raw_result_excerpt || s.result_summary,
      ...(Object.keys(s.remote_meta || {}).length ? { remote_hpc: s.remote_meta } : {}),
      ...(s.provenance ? { provenance: s.provenance } : {}),
      ...(s.checks && s.checks.length ? { checks: s.checks } : {}),
    };
    const detailsJson = JSON.stringify(detailsBody, null, 2);

    const innerContent = isSetup
      ? `
        <p class="human-lead">${esc(s.summary || s.title)}</p>
        ${cleanReasoning.length ? `<ul class="bullet-list">${cleanReasoning.map(item => `<li>${esc(item)}</li>`).join("")}</ul>` : ""}
        ${checksHtml}
      `
      : `
        <p class="human-lead">${esc(s.summary || s.title)}</p>
        <div class="two-col">
          <div class="mini-box box-ai">
            <div class="mini-title"><span>What the AI Asked For</span><span class="pill pill-blue">${esc(s.tool_name || s.method || "call")}</span></div>
            <div style="font-size:13px;color:var(--text-soft);">${esc(aiText)}</div>
            ${renderArgChips(s.arguments)}
            ${renderArgDiff(llm.arg_diff)}
          </div>
          <div class="mini-box ${srvBoxClass}">
            <div class="mini-title"><span>What the MCP Server Returned</span>${venueBadge}</div>
            ${statsRow}
            ${cleanReasoning.length ? `<ul class="bullet-list">${cleanReasoning.map(item => `<li>${esc(item)}</li>`).join("")}</ul>` : fallbackNote}
            ${routingHtml}
            ${warnHtml}
            ${refusalHtml}
            ${renderErrorBlock(s.error)}
            ${checksHtml}
            ${keyOutHtml}
            ${previewHtml}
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
              <div class="drawer-actions"><button type="button" class="copy-json-btn" data-copy-step="${esc(s.step_id)}">Copy JSON-RPC</button></div>
              <pre data-json-step="${esc(s.step_id)}">${esc(detailsJson)}</pre>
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

  host.querySelectorAll(".copy-json-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      const id = btn.getAttribute("data-copy-step");
      const pre = host.querySelector(`pre[data-json-step="${id}"]`);
      if (!pre || !navigator.clipboard) return;
      navigator.clipboard.writeText(pre.textContent || "").then(() => {
        const orig = btn.textContent;
        btn.textContent = "Copied ✓";
        setTimeout(() => { btn.textContent = orig; }, 1200);
      }).catch(() => {});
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
  const bHost = bridgeHost();
  const venues = [...new Set(toolSteps.map(s => s.venue).filter(Boolean))];
  if (bHost) tiles.push(["Upstream MCP", bHost, bHost]);
  else if (venues.length) tiles.push(["Venues Used", venues.join(", "), venues.join(", ")]);
  const versions = (DATA.environment && DATA.environment.versions) || {};
  for (const [k, v] of Object.entries(versions).slice(0, 2)) {
    const lbl = k.replace(/_version$/, "").replace(/_/g, " ");
    tiles.push([`${lbl} version`, String(v), String(v)]);
  }
  if (tiles.length <= 1) {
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
    ? `Final Result — Session Summary (${okSteps.length}/${toolSteps.length} tool calls succeeded)`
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
          <strong style="font-size:15.5px;">${esc(headline)}</strong>
          ${statusPill(finalStep.status)}
        </div>
        <p style="margin:6px 0 0;font-size:13.5px;color:var(--text-soft);">${esc(notes.length ? notes.join(" · ") : (finalStep.summary || ""))}</p>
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

function classifyToolAccess(t) {
  const n = (t.name || "").toLowerCase();
  if (t.destructive === true || /delete|destroy|remove|drop|destructive/.test(n)) {
    return { label: "destructive", cls: "pill-red", mutating: true };
  }
  if (t.read_only === true) {
    return { label: "read-only", cls: "pill-green", mutating: false };
  }
  if (t.read_only === false || /create|update|edit|add|write|transition|set|post/.test(n)) {
    return { label: "write", cls: "pill-amber", mutating: true };
  }
  return { label: "unspecified", cls: "pill-slate", mutating: false };
}

function renderAppendix() {
  const host = document.getElementById("appendix-body");
  const stats = computeToolStats();
  const rawCatalog = DATA.tool_catalog || [];
  const catalog = rawCatalog.length
    ? rawCatalog
    : (DATA.available_tools || []).map(name => ({ name, description: "", required_params: [], params: [] }));

  const enriched = catalog.map(t => {
    const st = stats[t.name] || { calls: 0, ok: 0, errors: 0, warnings: 0, refusals: 0, totalMs: 0, steps: [] };
    return { ...t, stats: st, access: classifyToolAccess(t) };
  });

  // Sort used tools first (by call count desc), then alphabetically.
  enriched.sort((a, b) => (b.stats.calls - a.stats.calls) || a.name.localeCompare(b.name));

  const usedCount = enriched.filter(t => t.stats.calls > 0).length;
  const errToolCount = enriched.filter(t => t.stats.errors > 0).length;
  const mutatingCount = enriched.filter(t => t.access.mutating).length;
  const totalCalls = enriched.reduce((a, t) => a + t.stats.calls, 0);
  const maxToolMs = Math.max(1, ...enriched.map(t => t.stats.totalMs));
  const listStep = (DATA.steps || []).find(s => s.method === "tools/list");
  const schemaBytes = listStep && listStep.result_summary ? Number(listStep.result_summary.schema_bytes || 0) : 0;
  const usagePct = enriched.length ? Math.round((usedCount / enriched.length) * 100) : 0;

  if (usedCount === 0 && catalogFilter === "used") catalogFilter = "all";

  const q = catalogSearch.trim().toLowerCase();
  const visible = enriched.filter(t => {
    if (catalogFilter === "used" && t.stats.calls === 0) return false;
    if (catalogFilter === "unused" && t.stats.calls > 0) return false;
    if (catalogFilter === "errors" && t.stats.errors === 0) return false;
    if (catalogFilter === "write" && !t.access.mutating) return false;
    if (q && !(t.name.toLowerCase().includes(q) || (t.description || "").toLowerCase().includes(q))) return false;
    return true;
  });

  const rowsHtml = visible.length
    ? visible.map(t => {
        const st = t.stats;
        const avgMs = st.calls ? st.totalMs / st.calls : 0;
        const barPct = st.calls ? Math.max(6, Math.round((st.totalMs / maxToolMs) * 100)) : 0;
        const req = t.required_params || [];
        const allParams = t.params || [];
        const optCount = Math.max(0, allParams.length - req.length);
        const activityCell = st.calls
          ? `<button type="button" class="tool-jump-btn" data-jump-tool="${esc(t.name)}" title="Filter timeline to ${esc(t.name)} calls">
               <strong>${st.calls}</strong> call${st.calls === 1 ? "" : "s"} · ${st.ok} ok${st.errors ? ` · <span style="color:var(--red);">${st.errors} err</span>` : ""}${st.warnings ? ` · ${st.warnings} warn` : ""} →
             </button>`
          : `<span class="hint">not called</span>`;
        const latencyCell = st.calls
          ? `<div class="lat-wrap"><span class="lat-track"><span class="lat-fill ${st.errors ? "err" : ""}" style="width:${barPct}%"></span></span><span>${fmtMs(st.totalMs)}</span></div>
             <div class="hint">avg ${fmtMs(avgMs)}</div>`
          : `<span class="hint">—</span>`;
        const paramsCell = req.length
          ? `<div class="hint"><strong>${esc(req.join(", "))}</strong></div>` + (optCount ? `<div class="hint">+${optCount} optional</div>` : "")
          : (allParams.length ? `<span class="hint">${allParams.length} optional</span>` : `<span class="hint">none</span>`);
        const sizeNote = t.schema_bytes ? `<div class="hint">${fmtBytes(t.schema_bytes)} schema</div>` : "";
        return `
          <tr>
            <td>
              <div style="font-weight:650;">${esc(t.name)}</div>
              <div style="margin-top:4px;"><span class="pill ${t.access.cls}">${esc(t.access.label)}</span></div>
            </td>
            <td>${activityCell}</td>
            <td>${latencyCell}</td>
            <td>${paramsCell}</td>
            <td style="color:var(--text-soft);">${esc(t.description || "—")}${sizeNote}</td>
          </tr>
        `;
      }).join("")
    : `<tr><td colspan="5" class="empty">No tools match this filter.</td></tr>`;

  host.innerHTML = `
    <div class="usage-meter-wrap">
      <div>
        <strong>${usedCount} of ${enriched.length} advertised tools used (${usagePct}%)</strong>
        <div class="hint">${totalCalls} total tool calls${schemaBytes ? ` · ${fmtBytes(schemaBytes)} (~${Math.round(schemaBytes / 4).toLocaleString()} tokens) of tool schemas loaded into context` : ""}</div>
      </div>
      <div style="display:flex;align-items:center;gap:10px;">
        <div class="usage-bar" title="${usagePct}% of advertised tools called"><div class="usage-bar-fill" style="width:${usagePct}%"></div></div>
        <span class="pill pill-blue">${usagePct}% utilized</span>
      </div>
    </div>

    <div class="toolbar" style="margin-bottom:10px;">
      <button type="button" class="cat-btn ${catalogFilter === "used" ? "active" : ""}" data-cat-filter="used">Used (${usedCount})</button>
      <button type="button" class="cat-btn ${catalogFilter === "all" ? "active" : ""}" data-cat-filter="all">All Tools (${enriched.length})</button>
      ${errToolCount ? `<button type="button" class="cat-btn ${catalogFilter === "errors" ? "active" : ""}" data-cat-filter="errors">With Errors (${errToolCount})</button>` : ""}
      <button type="button" class="cat-btn ${catalogFilter === "unused" ? "active" : ""}" data-cat-filter="unused">Unused (${enriched.length - usedCount})</button>
      ${mutatingCount ? `<button type="button" class="cat-btn ${catalogFilter === "write" ? "active" : ""}" data-cat-filter="write">Write / Destructive (${mutatingCount})</button>` : ""}
      <input id="catalog-search" class="search" type="search" value="${esc(catalogSearch)}" placeholder="Search tool names or descriptions…" />
    </div>

    <div class="table-card">
      <table>
        <thead>
          <tr>
            <th>Tool &amp; Access</th>
            <th>Session Activity</th>
            <th>Latency</th>
            <th>Parameters</th>
            <th>Purpose</th>
          </tr>
        </thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    </div>

    <details style="margin-top:14px;">
      <summary>Captured Server Command &amp; Runtime Environment</summary>
      <pre>${esc(JSON.stringify({ command: DATA.command, environment: DATA.environment }, null, 2))}</pre>
    </details>
  `;

  host.querySelectorAll("[data-cat-filter]").forEach(btn => {
    btn.addEventListener("click", () => {
      catalogFilter = btn.getAttribute("data-cat-filter") || "all";
      renderAppendix();
    });
  });

  const cs = document.getElementById("catalog-search");
  if (cs) {
    cs.addEventListener("input", e => {
      catalogSearch = e.target.value;
      renderAppendix();
      const restored = document.getElementById("catalog-search");
      if (restored) {
        restored.focus();
        restored.setSelectionRange(catalogSearch.length, catalogSearch.length);
      }
    });
  }

  host.querySelectorAll("[data-jump-tool]").forEach(btn => {
    btn.addEventListener("click", () => {
      const tool = btn.getAttribute("data-jump-tool") || "";
      activeFilter = "tools";
      searchQuery = tool;
      const si = document.getElementById("search-input");
      if (si) si.value = tool;
      document.querySelectorAll(".filter-btn").forEach(
        b => b.classList.toggle("active", b.dataset.filter === "tools")
      );
      renderTimeline();
      const tl = document.getElementById("timeline");
      if (tl) tl.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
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
renderMcpPrimer();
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
    if (active && (active.id === "search-input" || active.id === "catalog-search") && Date.now() - (window.__glassboxTyped || 0) < 1500) return;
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
    _backfill_render_identity(data)
    redacted = redact_session(session, redact_uuids=False)
    _backfill_render_identity(redacted)
    inferred_goal = _infer_goal_text(session)

    server_name = str(data.get("server_name") or session.server_name)
    server_version = str(data.get("server_version") or session.server_version)
    protocol_version = str(data.get("protocol_version") or session.protocol_version)
    client_label = (
        f"{data.get('client_name') or ''} {data.get('client_version') or ''}".strip() or "—"
    )
    bridge = _bridge_host_label(data)
    bridge_chip = f'<span class="meta-chip">bridge={html.escape(bridge)}</span>' if bridge else ""

    title = f"MCP Glassbox — {server_name} ({session.session_id})"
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
        <div class="brand-title">{html.escape(server_name)} {html.escape(server_version)}</div>
        <div class="brand-sub">
          <span class="meta-chip">session={html.escape(session.session_id)}</span>
          <span class="meta-chip">protocol={html.escape(protocol_version or "—")}</span>
          <span class="meta-chip">client={html.escape(client_label)}</span>
          {bridge_chip}
        </div>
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

    <section id="primer-host" class="block"></section>

    <section class="block">
      <div class="block-head">
        <h2 class="block-title">Security Scan &amp; System Preflight Checks</h2>
      </div>
      <div id="security-host"></div>
      <div id="preflight-grid" class="check-grid"></div>
    </section>

    <section class="block">
      <div class="block-head">
        <h2 class="block-title">Step-by-Step Execution Trace</h2>
        <label style="font-size:12.5px;color:var(--muted);display:flex;align-items:center;gap:6px;cursor:pointer;">
          <input id="toggle-setup" type="checkbox" /> Show startup &amp; discovery steps
        </label>
      </div>
      <div id="setup-strip-host"></div>
      <div id="step-map-host"></div>
      <div class="toolbar">
        <button class="filter-btn active" data-filter="all">All Steps</button>
        <button class="filter-btn" data-filter="tools">AI Tool Calls</button>
        <button class="filter-btn" data-filter="remote">Remote / HPC</button>
        <button class="filter-btn" data-filter="issues">Warnings &amp; Errors</button>
        <input id="search-input" class="search" type="search" placeholder="Filter steps by tool, argument, response, error, or check…" />
      </div>
      <div id="timeline" class="timeline"></div>
    </section>

    <section class="block">
      <div class="block-head">
        <h2 class="block-title">Tool Usage &amp; Catalog Explorer</h2>
      </div>
      <div id="appendix-body" class="catalog-shell"></div>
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
      <input id="history-search" class="search" type="search" placeholder="Search past queries, tools, errors, or sessions…" />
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
