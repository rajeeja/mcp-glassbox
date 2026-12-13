"""Session-to-session comparison for MCP Glassbox."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from mcp_glassbox.schema import TraceSession, TraceStep, load_session_jsonl


def _tool_steps(session: TraceSession) -> list[TraceStep]:
    return [s for s in session.steps if s.kind == "tool_call"]


def _arg_diff(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    added = {k: b[k] for k in sorted(set(b) - set(a))}
    removed = sorted(set(a) - set(b))
    changed = {
        k: {"before": a.get(k), "after": b.get(k)}
        for k in sorted(set(a) & set(b))
        if a.get(k) != b.get(k)
    }
    return {"added": added, "changed": changed, "removed": removed}


def diff_sessions(sess_a: TraceSession, sess_b: TraceSession) -> dict[str, Any]:
    """Compare two trace sessions (baseline ``sess_a`` vs target ``sess_b``)."""
    sum_a = sess_a.recompute_summary()
    sum_b = sess_b.recompute_summary()

    # Preflight check comparison
    pf_a = {c.id: c for c in sess_a.preflight_checks}
    pf_b = {c.id: c for c in sess_b.preflight_checks}
    preflight_changes: list[dict[str, Any]] = []
    for cid in sorted(set(pf_a) | set(pf_b)):
        ca = pf_a.get(cid)
        cb = pf_b.get(cid)
        if ca is None and cb is not None:
            preflight_changes.append(
                {
                    "id": cid,
                    "label": cb.label,
                    "change": "added",
                    "before": None,
                    "after": {"status": cb.status, "detail": cb.detail},
                }
            )
        elif cb is None and ca is not None:
            preflight_changes.append(
                {
                    "id": cid,
                    "label": ca.label,
                    "change": "removed",
                    "before": {"status": ca.status, "detail": ca.detail},
                    "after": None,
                }
            )
        elif ca is not None and cb is not None:
            if ca.status != cb.status or ca.detail != cb.detail:
                preflight_changes.append(
                    {
                        "id": cid,
                        "label": cb.label or ca.label,
                        "change": "status_changed" if ca.status != cb.status else "detail_changed",
                        "before": {"status": ca.status, "detail": ca.detail},
                        "after": {"status": cb.status, "detail": cb.detail},
                    }
                )

    # Tool step comparison (align by position, highlighting tool/status/latency/arg changes)
    steps_a = _tool_steps(sess_a)
    steps_b = _tool_steps(sess_b)
    n_max = max(len(steps_a), len(steps_b))
    step_diffs: list[dict[str, Any]] = []
    for i in range(n_max):
        sa = steps_a[i] if i < len(steps_a) else None
        sb = steps_b[i] if i < len(steps_b) else None
        if sa is None and sb is not None:
            step_diffs.append(
                {
                    "index": i + 1,
                    "change": "added",
                    "before": None,
                    "after": {
                        "seq": sb.seq,
                        "title": sb.title,
                        "tool_name": sb.tool_name,
                        "status": sb.status,
                        "venue": sb.venue,
                        "duration_ms": sb.duration_ms,
                        "summary": sb.summary,
                    },
                    "duration_delta_ms": sb.duration_ms,
                    "arg_diff": None,
                }
            )
        elif sb is None and sa is not None:
            step_diffs.append(
                {
                    "index": i + 1,
                    "change": "removed",
                    "before": {
                        "seq": sa.seq,
                        "title": sa.title,
                        "tool_name": sa.tool_name,
                        "status": sa.status,
                        "venue": sa.venue,
                        "duration_ms": sa.duration_ms,
                        "summary": sa.summary,
                    },
                    "after": None,
                    "duration_delta_ms": -sa.duration_ms,
                    "arg_diff": None,
                }
            )
        elif sa is not None and sb is not None:
            adiff = _arg_diff(sa.arguments, sb.arguments)
            has_arg_change = bool(adiff["added"] or adiff["changed"] or adiff["removed"])
            status_changed = sa.status != sb.status
            tool_changed = sa.tool_name != sb.tool_name
            venue_changed = sa.venue != sb.venue
            if tool_changed:
                kind = "tool_changed"
            elif status_changed:
                kind = "status_changed"
            elif venue_changed or has_arg_change:
                kind = "modified"
            else:
                kind = "same"
            step_diffs.append(
                {
                    "index": i + 1,
                    "change": kind,
                    "before": {
                        "seq": sa.seq,
                        "title": sa.title,
                        "tool_name": sa.tool_name,
                        "status": sa.status,
                        "venue": sa.venue,
                        "duration_ms": sa.duration_ms,
                        "summary": sa.summary,
                    },
                    "after": {
                        "seq": sb.seq,
                        "title": sb.title,
                        "tool_name": sb.tool_name,
                        "status": sb.status,
                        "venue": sb.venue,
                        "duration_ms": sb.duration_ms,
                        "summary": sb.summary,
                    },
                    "duration_delta_ms": round(sb.duration_ms - sa.duration_ms, 2),
                    "arg_diff": adiff if has_arg_change else None,
                }
            )

    return {
        "baseline": {
            "session_id": sess_a.session_id,
            "server_name": sess_a.server_name,
            "server_version": sess_a.server_version,
            "created_at": sess_a.created_at,
            "summary": sum_a,
        },
        "target": {
            "session_id": sess_b.session_id,
            "server_name": sess_b.server_name,
            "server_version": sess_b.server_version,
            "created_at": sess_b.created_at,
            "summary": sum_b,
        },
        "deltas": {
            "duration_ms": round(
                float(sum_b.get("total_duration_ms", 0.0))
                - float(sum_a.get("total_duration_ms", 0.0)),
                2,
            ),
            "tool_calls": int(sum_b.get("tool_calls", 0)) - int(sum_a.get("tool_calls", 0)),
            "errors": int(sum_b.get("errors", 0)) - int(sum_a.get("errors", 0)),
            "refusals": int(sum_b.get("refusals", 0)) - int(sum_a.get("refusals", 0)),
            "warnings": int(sum_b.get("warnings", 0)) - int(sum_a.get("warnings", 0)),
        },
        "preflight_changes": preflight_changes,
        "step_diffs": step_diffs,
    }


def resolve_session_input(ref: str, trace_dir: Path) -> TraceSession:
    """Load a session by file path or session_id from ``<trace_dir>/sessions/``."""
    p = Path(ref)
    if p.exists():
        return load_session_jsonl(p)
    cand = trace_dir / "sessions" / f"{ref}.jsonl"
    if cand.exists():
        return load_session_jsonl(cand)
    raise FileNotFoundError(f"Could not find session '{ref}' (checked {p} and {cand})")


def render_diff_html(diff: dict[str, Any]) -> str:
    """Render a standalone HTML session-to-session comparison report."""
    base = diff["baseline"]
    targ = diff["target"]
    deltas = diff["deltas"]

    def _pill(status: str) -> str:
        colors = {
            "ok": ("#ecfdf5", "#a7f3d0", "#059669"),
            "pass": ("#ecfdf5", "#a7f3d0", "#059669"),
            "refusal": ("#f5f3ff", "#ddd6fe", "#7c3aed"),
            "warning": ("#fffbeb", "#fde68a", "#d97706"),
            "warn": ("#fffbeb", "#fde68a", "#d97706"),
            "error": ("#fef2f2", "#fecaca", "#dc2626"),
            "fail": ("#fef2f2", "#fecaca", "#dc2626"),
        }
        bg, bd, fg = colors.get(status, ("#f1f5f9", "#cbd5e1", "#475569"))
        return (
            f'<span style="display:inline-block;padding:2px 8px;border-radius:999px;'
            f"font-size:11.5px;font-weight:700;background:{bg};border:1px solid {bd};"
            f'color:{fg};">{html.escape(status.upper())}</span>'
        )

    def _fmt_delta_ms(ms: float) -> str:
        sign = "+" if ms > 0 else ""
        if abs(ms) >= 1000:
            return f"{sign}{ms / 1000:.2f} s"
        return f"{sign}{ms:.1f} ms"

    pf_rows = ""
    for ch in diff["preflight_changes"]:
        bef = ch["before"]
        aft = ch["after"]
        b_cell = (
            f"{_pill(bef['status'])} {html.escape(bef['detail'])}" if bef else "<em>(absent)</em>"
        )
        a_cell = (
            f"{_pill(aft['status'])} {html.escape(aft['detail'])}" if aft else "<em>(removed)</em>"
        )
        pf_rows += (
            f"<tr><td><strong>{html.escape(ch['label'])}</strong></td>"
            f"<td>{b_cell}</td><td>{a_cell}</td></tr>"
        )

    step_rows = ""
    for sd in diff["step_diffs"]:
        bef = sd["before"]
        aft = sd["after"]
        row_bg = {
            "status_changed": "#fef2f2",
            "tool_changed": "#fffbeb",
            "added": "#ecfdf5",
            "removed": "#fef2f2",
            "modified": "#eff6ff",
        }.get(sd["change"], "#ffffff")
        b_txt = (
            f"<strong>{html.escape(bef['title'])}</strong> {_pill(bef['status'])}"
            f"<div class='meta'>{html.escape(bef['venue'])} · {bef['duration_ms']:.1f} ms</div>"
            if bef
            else "<em>—</em>"
        )
        a_txt = (
            f"<strong>{html.escape(aft['title'])}</strong> {_pill(aft['status'])}"
            f"<div class='meta'>{html.escape(aft['venue'])} · {aft['duration_ms']:.1f} ms</div>"
            if aft
            else "<em>—</em>"
        )
        adiff = sd.get("arg_diff")
        diff_html = ""
        if adiff:
            bits = []
            for k, v in adiff.get("added", {}).items():
                bits.append(f"<div class='add'>+ {html.escape(k)} = {html.escape(str(v))}</div>")
            for k, pair in adiff.get("changed", {}).items():
                bits.append(
                    f"<div class='chg'>~ {html.escape(k)}: {html.escape(str(pair['before']))} "
                    f"→ {html.escape(str(pair['after']))}</div>"
                )
            for k in adiff.get("removed", []):
                bits.append(f"<div class='rem'>- {html.escape(k)}</div>")
            diff_html = "".join(bits)
        step_rows += (
            f"<tr style='background:{row_bg};'>"
            f"<td>#{sd['index']}</td>"
            f"<td>{b_txt}</td>"
            f"<td>{a_txt}</td>"
            f"<td><strong>{_fmt_delta_ms(sd['duration_delta_ms'])}</strong>{diff_html}</td>"
            f"</tr>"
        )

    raw_json = html.escape(json.dumps(diff, indent=2))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>MCP Glassbox Diff — {html.escape(base["session_id"])} vs {html.escape(targ["session_id"])}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f8fafc; color: #0f172a; margin: 0; padding: 24px; }}
  .wrap {{ max-width: 1100px; margin: 0 auto; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 18px 20px; margin-bottom: 16px; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; margin-top: 12px; }}
  .kpi {{ background: #f1f5f9; border-radius: 10px; padding: 10px 12px; }}
  .kpi .lbl {{ font-size: 11px; text-transform: uppercase; color: #64748b; font-weight: 700; }}
  .kpi .val {{ font-size: 18px; font-weight: 800; margin-top: 2px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
  th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; vertical-align: top; }}
  th {{ font-size: 11.5px; text-transform: uppercase; color: #64748b; background: #f1f5f9; }}
  .meta {{ font-size: 12px; color: #64748b; margin-top: 3px; }}
  .add {{ color: #059669; font-family: ui-monospace, monospace; font-size: 12px; }}
  .chg {{ color: #d97706; font-family: ui-monospace, monospace; font-size: 12px; }}
  .rem {{ color: #dc2626; font-family: ui-monospace, monospace; font-size: 12px; }}
  pre {{ background: #f1f5f9; padding: 12px; border-radius: 8px; overflow: auto; font-size: 12px; }}
</style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1 style="margin:0 0 6px;font-size:20px;">Session Diff: {html.escape(base["session_id"])} → {html.escape(targ["session_id"])}</h1>
      <div class="meta">Baseline: {html.escape(base["server_name"])} {html.escape(base.get("server_version") or "")} ({html.escape(base["created_at"])}) · Target: {html.escape(targ["server_name"])} {html.escape(targ.get("server_version") or "")} ({html.escape(targ["created_at"])})</div>
      <div class="grid">
        <div class="kpi"><div class="lbl">Latency Delta</div><div class="val">{_fmt_delta_ms(deltas["duration_ms"])}</div></div>
        <div class="kpi"><div class="lbl">Tool Calls Delta</div><div class="val">{deltas["tool_calls"]:+d}</div></div>
        <div class="kpi"><div class="lbl">Errors Delta</div><div class="val">{deltas["errors"]:+d}</div></div>
        <div class="kpi"><div class="lbl">Refusals Delta</div><div class="val">{deltas["refusals"]:+d}</div></div>
        <div class="kpi"><div class="lbl">Warnings Delta</div><div class="val">{deltas["warnings"]:+d}</div></div>
      </div>
    </div>

    <div class="card">
      <h2 style="margin:0 0 10px;font-size:15px;">Preflight & Environment Changes ({len(diff["preflight_changes"])})</h2>
      {f"<table><thead><tr><th>Check</th><th>Baseline</th><th>Target</th></tr></thead><tbody>{pf_rows}</tbody></table>" if pf_rows else "<div class='meta'>No preflight differences detected.</div>"}
    </div>

    <div class="card">
      <h2 style="margin:0 0 10px;font-size:15px;">Tool Call Comparison ({len(diff["step_diffs"])})</h2>
      <table>
        <thead><tr><th>#</th><th>Baseline ({html.escape(base["session_id"])})</th><th>Target ({html.escape(targ["session_id"])})</th><th>Delta &amp; Arg Diff</th></tr></thead>
        <tbody>{step_rows}</tbody>
      </table>
    </div>

    <details class="card">
      <summary style="cursor:pointer;font-weight:700;">Raw Diff JSON</summary>
      <pre>{raw_json}</pre>
    </details>
  </div>
</body>
</html>
"""
