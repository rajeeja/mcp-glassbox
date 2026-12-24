"""Command-line interface for mcp-glassbox."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser
from pathlib import Path

from mcp_glassbox.demo import create_demo_trace
from mcp_glassbox.demo_generic import create_generic_demo, create_security_demo
from mcp_glassbox.diff import diff_sessions, render_diff_html, resolve_session_input
from mcp_glassbox.history import HistoryStore
from mcp_glassbox.html_report import rebuild_index, render_session_html, write_session_report
from mcp_glassbox.install import add_install_parser
from mcp_glassbox.proxy_http import run_http_proxy
from mcp_glassbox.proxy_stdio import run_stdio_proxy
from mcp_glassbox.schema import default_home_dir, load_session_jsonl, redact_session
from mcp_glassbox.viewer import serve_ui
from mcp_glassbox.wire import read_wire, serve_replay, to_har, wire_path_for


def _cmd_wrap(args: argparse.Namespace) -> int:
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        print("Usage: mcp-glassbox wrap [--open] -- <server command ...>", file=sys.stderr)
        return 2
    return run_stdio_proxy(cmd, trace_dir=args.trace_dir, open_browser=args.open)


def _cmd_proxy_http(args: argparse.Namespace) -> int:
    return run_http_proxy(
        args.upstream,
        host=args.host,
        port=args.port,
        trace_dir=args.trace_dir,
    )


def _cmd_render(args: argparse.Namespace) -> int:
    jsonl = Path(args.jsonl)
    session = load_session_jsonl(jsonl)
    out = Path(args.output) if args.output else jsonl.with_suffix(".html")
    out.write_text(render_session_html(session, index_href=None), encoding="utf-8")
    uri = out.resolve().as_uri()
    print(f"Rendered HTML trace: {out}")
    print(f"Open in browser:     {uri}")
    if args.open:
        webbrowser.open(uri)
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    return serve_ui(
        trace_dir=args.trace_dir,
        host=args.host,
        port=args.port,
        open_browser=args.open,
    )


def _session_path(ref: str, root: Path) -> Path | None:
    """A session ``.jsonl`` from a path, a session id, or ``latest``."""
    if ref == "latest":
        sessions = root / "sessions"
        found = [p for p in sessions.glob("*.jsonl")] if sessions.is_dir() else []
        return max(found, key=lambda p: p.stat().st_mtime) if found else None
    p = Path(ref)
    if p.is_file():
        return p
    cand = root / "sessions" / f"{ref}.jsonl"
    return cand if cand.is_file() else None


def _root(args: argparse.Namespace) -> Path:
    return Path(args.trace_dir) if args.trace_dir else default_home_dir()


def _cmd_export_bundle(args: argparse.Namespace) -> int:
    jsonl = _session_path(args.jsonl, _root(args))
    if jsonl is None:
        print(f"Session not found: {args.jsonl}", file=sys.stderr)
        return 2
    session = load_session_jsonl(jsonl)
    if args.har:
        wire = wire_path_for(jsonl)
        if not wire.is_file():
            print(f"No wire log for this session ({wire.name}); HAR needs one.", file=sys.stderr)
            return 2
        payload = to_har(session, read_wire(wire))
    elif args.otlp:
        payload = session.to_otlp()
    elif args.redact:
        payload = redact_session(session, redact_uuids=args.redact_uuids)
    else:
        payload = session.to_dict()
    text = json.dumps(payload, indent=2, sort_keys=True)
    if args.output:
        Path(args.output).write_text(text + "\n", encoding="utf-8")
        print(f"Wrote bundle to {args.output}")
    else:
        print(text)
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    jsonl = _session_path(args.session, _root(args))
    if jsonl is None:
        print(f"Session not found: {args.session}", file=sys.stderr)
        return 2
    wire = wire_path_for(jsonl)
    if not wire.is_file():
        print(f"No wire log for this session ({wire.name}); record it again.", file=sys.stderr)
        return 2
    return serve_replay(read_wire(wire))


_SEVERITY = {"error": 2, "warn": 1}


def _cmd_check(args: argparse.Namespace) -> int:
    """Exit non-zero when a recorded session has problems, for CI."""
    jsonl = _session_path(args.session, _root(args))
    if jsonl is None:
        print(f"Session not found: {args.session}", file=sys.stderr)
        return 2
    session = load_session_jsonl(jsonl)
    threshold = _SEVERITY[args.fail_on]
    problems: list[tuple[int, str]] = []
    for chk in session.preflight_checks:
        if chk.status == "fail":
            problems.append((2, f"check {chk.id}: {chk.detail}"))
        elif chk.status == "warn":
            problems.append((1, f"check {chk.id}: {chk.detail}"))
    for step in session.steps:
        if step.status == "error":
            problems.append((2, f"step {step.seq} {step.title}: {step.error or step.summary}"))
        elif step.status in ("warning", "refusal"):
            problems.append((1, f"step {step.seq} {step.title}: {step.status} {step.summary}"))
    bad = [msg for level, msg in problems if level >= threshold]
    if args.sarif:
        from mcp_glassbox.sarif import session_check_to_sarif

        sarif_text = (
            json.dumps(
                session_check_to_sarif(session, fail_on=args.fail_on, source_path=str(jsonl)),
                indent=2,
            )
            + "\n"
        )
        if args.output:
            Path(args.output).write_text(sarif_text, encoding="utf-8")
            print(f"Wrote SARIF report to {args.output}", file=sys.stderr)
        else:
            print(sarif_text, end="")
        return 1 if bad else 0
    for level, msg in problems:
        print(("FAIL " if level >= threshold else "note ") + msg[:300])
    print(
        f"{session.session_id}: {len(session.steps)} step(s), "
        f"{len(bad)} problem(s) at --fail-on {args.fail_on}"
    )
    return 1 if bad else 0


def _parse_headers(raw_headers: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in raw_headers or []:
        if ":" not in item:
            raise ValueError(f"Invalid header {item!r}; expected 'Name: Value'.")
        name, value = item.split(":", 1)
        headers[name.strip()] = value.strip()
    return headers


def _cmd_probe(args: argparse.Namespace) -> int:
    """Send a server the calls that usually break it; exit 1 on bugs (or on weak, if asked)."""
    from mcp_glassbox.probe import format_report, run_probe, run_probe_http

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if args.url and command:
        print("Pass either --url <URL> or `-- <server command>`, not both.", file=sys.stderr)
        return 2
    if not args.url and not command:
        print(
            "Usage: mcp-glassbox probe [--url <URL> | -- <server command>]",
            file=sys.stderr,
        )
        return 2
    if args.url:
        try:
            headers = _parse_headers(args.header)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        report = run_probe_http(
            args.url,
            headers=headers,
            trace_dir=args.trace_dir,
            timeout=args.timeout,
            startup_timeout=args.startup_timeout,
        )
    else:
        report = run_probe(
            command,
            trace_dir=args.trace_dir,
            timeout=args.timeout,
            startup_timeout=args.startup_timeout,
        )
    if args.sarif:
        from mcp_glassbox.sarif import probe_report_to_sarif

        sarif_text = json.dumps(probe_report_to_sarif(report), indent=2, default=str) + "\n"
        if args.output:
            Path(args.output).write_text(sarif_text, encoding="utf-8")
            print(f"Wrote SARIF report to {args.output}", file=sys.stderr)
        else:
            print(sarif_text, end="")
    elif args.json:
        json_text = json.dumps(report.to_dict(), indent=2, default=str) + "\n"
        if args.output:
            Path(args.output).write_text(json_text, encoding="utf-8")
            print(f"Wrote probe JSON to {args.output}", file=sys.stderr)
        else:
            print(json_text, end="")
    else:
        print(format_report(report))
    failing = ("bug",) if args.fail_on == "bug" else ("bug", "weak")
    if args.fail_on == "never":
        return 0
    return 1 if any(f.severity in failing for f in report.findings) else 0


def _cmd_demo(args: argparse.Namespace) -> int:
    if args.scenario == "hpc":
        jsonl, html_path = create_demo_trace(trace_dir=args.trace_dir)
    elif args.scenario == "security":
        jsonl, html_path = create_security_demo(trace_dir=args.trace_dir)
    else:
        jsonl, html_path = create_generic_demo(trace_dir=args.trace_dir)
    uri = html_path.resolve().as_uri()
    print(f"Demo flight log: {jsonl}")
    print(f"Demo HTML trace: {html_path}")
    print(f"Click to open:   {uri}")
    if args.open:
        webbrowser.open(uri)
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    root = Path(args.trace_dir) if args.trace_dir else default_home_dir()
    rebuild_index(root)
    store = HistoryStore(root)
    sessions = store.list_sessions(limit=args.limit)
    if not sessions:
        print(f"No sessions in {root / 'sessions'}")
        return 0
    for s in sessions:
        html_p = root / s["html_rel"]
        print(
            f"{s['session_id']}  {s['server_name']} ({s['transport']})  "
            f"calls={s['tool_calls']} refusals={s['refusals']} errors={s['errors']}  "
            f"{html_p.resolve().as_uri()}"
        )
    print(f"\nHistory archive: {(root / 'index.html').resolve().as_uri()}")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    root = Path(args.trace_dir) if args.trace_dir else default_home_dir()
    try:
        a = resolve_session_input(args.baseline, root)
        b = resolve_session_input(args.target, root)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    diff = diff_sessions(a, b)
    if args.json:
        print(json.dumps(diff, indent=2, sort_keys=True))
        return 0
    out_dir = root / "diffs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = Path(args.output) if args.output else out_dir / f"{a.session_id}__{b.session_id}.html"
    out.write_text(render_diff_html(diff), encoding="utf-8")
    d = diff["deltas"]
    changed = sum(1 for s in diff["step_diffs"] if s.get("change") != "same")
    print(
        f"{a.session_id} -> {b.session_id}: {changed} step(s) changed, "
        f"tool_calls {d['tool_calls']:+d}, errors {d['errors']:+d}, "
        f"refusals {d['refusals']:+d}, preflight changes {len(diff['preflight_changes'])}"
    )
    uri = out.resolve().as_uri()
    print(f"Diff report: {uri}")
    if args.open:
        webbrowser.open(uri)
    return 0


def _read_text_arg(val: str | None) -> str | None:
    if val is None:
        return None
    if val == "-":
        return sys.stdin.read()
    if val.startswith("@"):
        return Path(val[1:]).read_text(encoding="utf-8")
    return val


def _cmd_annotate(args: argparse.Namespace) -> int:
    root = Path(args.trace_dir) if args.trace_dir else default_home_dir()
    store = HistoryStore(root)
    ref = args.session
    if ref == "latest":
        rows = store.list_sessions(limit=1)
        if not rows:
            print("No sessions recorded yet.", file=sys.stderr)
            return 2
        ref = rows[0]["session_id"]
    jsonl = Path(ref) if Path(ref).exists() else root / "sessions" / f"{ref}.jsonl"
    if not jsonl.exists():
        print(f"Session not found: {ref}", file=sys.stderr)
        return 2
    patch: dict[str, str] = {}
    prompt = _read_text_arg(args.prompt)
    answer = _read_text_arg(args.answer)
    if prompt is not None:
        patch["user_prompt"] = prompt.strip()
    if answer is not None:
        patch["final_answer"] = answer.strip()
    if not patch:
        print("Nothing to annotate: pass --prompt and/or --answer.", file=sys.stderr)
        return 2
    with open(jsonl, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": "session_meta", "data": patch}, sort_keys=True) + "\n")
    session = load_session_jsonl(jsonl)
    html_path, _ = write_session_report(session, jsonl.parent.parent)
    print(f"Annotated {session.session_id}: {html_path.resolve().as_uri()}")
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    root = Path(args.trace_dir) if args.trace_dir else default_home_dir()
    store = HistoryStore(root)
    store.sync_from_jsonl()
    rows = store.search_queries(
        query=args.search,
        tool=args.tool,
        status=args.status,
        venue=args.venue,
        limit=args.limit,
    )
    if not rows:
        print("No matching tool queries in history.")
        return 0
    for r in rows:
        html_uri = (root / r["html_href"].split("#", 1)[0]).resolve().as_uri()
        step_id = r["html_href"].split("#", 1)[1] if "#" in r["html_href"] else ""
        link = f"{html_uri}#{step_id}" if step_id else html_uri
        print(
            f"[{r['status']:7s}] {r['started_at']}  {r['server_name']}  "
            f"{r['tool_name']}() ({r['venue']}, {r['duration_ms']:.1f} ms)  {link}"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mcp-glassbox",
        description="Local flight recorder for MCP servers.",
    )
    p.add_argument(
        "--trace-dir",
        default=None,
        help="Directory for sessions, SQLite history & HTML reports (default: ~/.mcp_glassbox).",
    )
    from mcp_glassbox import __version__

    p.add_argument("--version", action="version", version=f"mcp-glassbox {__version__}")
    sub = p.add_subparsers(dest="subcommand", required=True)

    wrap = sub.add_parser("wrap", help="Wrap any stdio MCP server and trace its traffic.")
    wrap.add_argument("--open", action="store_true", help="Open HTML trace when session ends.")
    wrap.add_argument("command", nargs=argparse.REMAINDER, help="Server command after `--`.")
    wrap.set_defaults(func=_cmd_wrap)

    phttp = sub.add_parser("proxy-http", help="Reverse-proxy a web/HTTP MCP server with tracing.")
    phttp.add_argument("--upstream", required=True, help="Upstream HTTP MCP URL.")
    phttp.add_argument("--host", default="127.0.0.1")
    phttp.add_argument("--port", type=int, default=8002)
    phttp.set_defaults(func=_cmd_proxy_http)

    render = sub.add_parser("render", help="Render a .jsonl log into a standalone HTML trace.")
    render.add_argument("jsonl", help="Path to session .jsonl file.")
    render.add_argument("-o", "--output", default=None, help="Output .html path.")
    render.add_argument("--open", action="store_true", help="Open rendered HTML in browser.")
    render.set_defaults(func=_cmd_render)

    ui = sub.add_parser("ui", help="Start a local web UI browsing all captured MCP history.")
    ui.add_argument("--host", default="127.0.0.1")
    ui.add_argument("--port", type=int, default=8765)
    ui.add_argument("--open", action="store_true", help="Open UI in browser.")
    ui.set_defaults(func=_cmd_ui)

    exp = sub.add_parser("export-bundle", help="Export a session as redacted JSON or OTLP.")
    exp.add_argument("jsonl", help="Session .jsonl path, session id, or 'latest'.")
    exp.add_argument("-o", "--output", default=None)
    exp.add_argument("--redact", action="store_true", help="Strip home paths and secrets.")
    exp.add_argument(
        "--redact-uuids", action="store_true", help="Also redact UUIDs (session or endpoint IDs)."
    )
    exp.add_argument("--otlp", action="store_true", help="Export as OpenTelemetry OTLP JSON.")
    exp.add_argument("--har", action="store_true", help="Export the wire log as HAR 1.2.")
    exp.set_defaults(func=_cmd_export_bundle)

    rep = sub.add_parser(
        "replay", help="Serve a recorded session as a stdio MCP server (offline mock)."
    )
    rep.add_argument("session", help="Session .jsonl path, session id, or 'latest'.")
    rep.set_defaults(func=_cmd_replay)

    chk = sub.add_parser("check", help="Exit 1 if a recorded session has problems (for CI).")
    chk.add_argument("session", help="Session .jsonl path, session id, or 'latest'.")
    chk.add_argument(
        "--fail-on",
        choices=sorted(_SEVERITY),
        default="error",
        help="error: failed checks and errored steps; warn: also warnings and refusals.",
    )
    chk.add_argument(
        "--sarif",
        action="store_true",
        help="Emit SARIF 2.1.0 JSON for GitHub Code Scanning / CI dashboards.",
    )
    chk.add_argument("-o", "--output", default=None, help="Write SARIF output to a file.")
    chk.set_defaults(func=_cmd_check)

    prb = sub.add_parser(
        "probe",
        help="Send a stdio or Streamable-HTTP server malformed calls and report spec/schema bugs.",
    )
    prb.add_argument(
        "--url",
        default=None,
        help="Probe a Streamable-HTTP MCP endpoint URL instead of a stdio command.",
    )
    prb.add_argument(
        "-H",
        "--header",
        action="append",
        default=None,
        help="Extra HTTP header for --url (repeatable, e.g. 'Authorization: Bearer ...').",
    )
    prb.add_argument("--timeout", type=float, default=30.0, help="Seconds to wait per call.")
    prb.add_argument(
        "--startup-timeout", type=float, default=120.0, help="Seconds to wait for initialize."
    )
    prb.add_argument("--json", action="store_true", help="Print findings as JSON.")
    prb.add_argument(
        "--sarif",
        action="store_true",
        help="Emit SARIF 2.1.0 JSON for GitHub Code Scanning / CI dashboards.",
    )
    prb.add_argument("-o", "--output", default=None, help="Write --sarif or --json to a file.")
    prb.add_argument(
        "--fail-on",
        choices=["bug", "weak", "never"],
        default="bug",
        help="Exit 1 on bugs (default), on bugs or weak errors, or never.",
    )
    prb.add_argument("command", nargs=argparse.REMAINDER, help="Server command after `--`.")
    prb.set_defaults(func=_cmd_probe)

    add_install_parser(sub)

    demo = sub.add_parser("demo", help="Record a sample session and print its report link.")
    demo.add_argument(
        "scenario",
        nargs="?",
        choices=["notes", "hpc", "security"],
        default="notes",
        help="notes: real recording of a small built-in server (default); "
        "hpc: scripted UXarray + HPC remote-hop example; "
        "security: multilingual tool-poisoning & private-key theft audit demo.",
    )
    demo.add_argument("--open", action="store_true", help="Open demo HTML in browser.")
    demo.set_defaults(func=_cmd_demo)

    ls = sub.add_parser("list", help="List captured trace sessions with clickable HTML links.")
    ls.add_argument("--limit", type=int, default=20)
    ls.set_defaults(func=_cmd_list)

    hist = sub.add_parser(
        "history", help="Search individual tool queries across all past sessions."
    )
    hist.add_argument("--search", "-q", default=None, help="Free-text search across past queries.")
    hist.add_argument("--tool", default=None, help="Filter by tool name.")
    hist.add_argument("--status", default=None, help="Filter by status (ok/refusal/warning/error).")
    hist.add_argument(
        "--venue", default=None, help="Filter by execution venue (e.g. local, remote)."
    )
    hist.add_argument("--limit", type=int, default=30)
    hist.set_defaults(func=_cmd_history)

    dff = sub.add_parser("diff", help="Compare two sessions (by session_id or .jsonl path).")
    dff.add_argument("baseline", help="Baseline session id or .jsonl path.")
    dff.add_argument("target", help="Target session id or .jsonl path.")
    dff.add_argument("-o", "--output", default=None, help="Output .html path.")
    dff.add_argument("--json", action="store_true", help="Print the diff as JSON instead.")
    dff.add_argument("--open", action="store_true", help="Open the diff report in a browser.")
    dff.set_defaults(func=_cmd_diff)

    ann = sub.add_parser(
        "annotate", help="Attach the user prompt and/or final answer to a recorded session."
    )
    ann.add_argument("session", help="Session id, .jsonl path, or 'latest'.")
    ann.add_argument("--prompt", default=None, help="Prompt text, @file, or - for stdin.")
    ann.add_argument("--answer", default=None, help="Final answer text, @file, or - for stdin.")
    ann.set_defaults(func=_cmd_annotate)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
