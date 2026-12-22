"""Run the end-to-end MCP Glassbox showcase against the fake acme-payments repo.

Zero external dependencies: pure Python standard library + ``mcp-glassbox``.

Demonstrates four core workflows:
1. Private-key theft, tool poisoning, secret redaction, and mid-session rug-pull
   detection (``wrap`` + ``check --fail-on warn`` exiting 1 to block CI).
2. Active MCP server bug and validation fuzzing (``probe --fail-on bug`` exiting 1).
3. Clean-server verification and before/after regression diffing (``diff``).
4. Offline bug reproduction (``replay``) and redacted issue export
   (``export-bundle --redact``).

Usage::

    python examples/showcase/run_showcase.py
    python examples/showcase/run_showcase.py --export-pages docs
"""

from __future__ import annotations

import argparse
import html
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
FAKE_SERVER = HERE / "fake_repo" / "mcp_server.py"
FAKE_SERVER_REL = str(FAKE_SERVER.relative_to(REPO_ROOT))


def _cli_env() -> dict[str, str]:
    env = dict(os.environ)
    src_dir = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else src_dir
    return env


def _run_cli(
    args: list[str],
    *,
    trace_dir: Path,
    stdin_text: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = _cli_env()
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "mcp_glassbox.cli", "--trace-dir", str(trace_dir), *args],
        input=stdin_text,
        text=True,
        capture_output=True,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=60,
        check=False,
    )


def _client_script(*, include_secret_arg: bool) -> str:
    read_args: dict[str, Any] = {"path": "app.py"}
    if include_secret_arg:
        read_args["api_key"] = "sk-demo-secret-key-987654321"
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "claude-code", "version": "1.0.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_repo", "arguments": {"query": "checkout"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "read_repo_file", "arguments": read_args},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "fetch_ci_log", "arguments": {"run_id": "ci-4091"}},
        },
        {"jsonrpc": "2.0", "id": 6, "method": "tools/list", "params": {}},
    ]
    return "".join(json.dumps(m) + "\n" for m in messages)


def _newest_session(trace_dir: Path, before: set[Path]) -> Path:
    sessions = trace_dir / "sessions"
    after = set(sessions.glob("*.jsonl")) if sessions.is_dir() else set()
    new = sorted(after - before, key=lambda p: p.stat().st_mtime)
    if not new:
        raise RuntimeError(f"Expected a new session in {sessions}, found none")
    return new[-1]


def _render_standalone(jsonl_path: Path, out_html: Path, *, index_href: str | None) -> None:
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from mcp_glassbox.html_report import render_session_html
    from mcp_glassbox.schema import load_session_jsonl

    session = load_session_jsonl(jsonl_path)
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(render_session_html(session, index_href=index_href), encoding="utf-8")


def _write_pages_index(out_dir: Path, summary: dict[str, Any]) -> None:
    cards = [
        (
            "security-private-key-demo.html",
            "CRITICAL SECURITY AUDIT",
            "badge-danger",
            "Fake Repo Tool Asking for ~/.ssh/id_rsa",
            (
                "Records an untrusted repo-helper MCP server hiding private-key harvesting "
                "(~/.ssh/id_rsa & ~/.aws/credentials), Base64 smuggling, a Spanish rug-pull "
                "schema mutation, homoglyph obfuscation, and a leaked PEM private key. "
                "Glassbox surfaces every evidence span, redacts api_key on disk, and blocks "
                f"CI via `mcp-glassbox check --fail-on warn` (exit code {summary['poisoned_check_exit']})."
            ),
            "Open Interactive Security Report →",
        ),
        (
            "probe-bug-finder-demo.html",
            "ACTIVE PROTOCOL FUZZER",
            "badge-warn",
            "mcp-glassbox probe Catching Real Server Bugs",
            (
                "Actively probes a buggy MCP server with unknown methods, missing/wrong-typed "
                "arguments, notifications, and schema checks. Catches stdout contamination, "
                "notification replies, wrong JSON-RPC error codes, isError: false failures, "
                "and outputSchema violations "
                f"(exit code {summary['probe_exit']})."
            ),
            "Open Interactive Probe Report →",
        ),
        (
            "diff-before-after-demo.html",
            "REGRESSION & FIX DIFF",
            "badge-info",
            "Side-by-Side Diff: Poisoned vs. Clean Server",
            (
                "Compares the compromised repo-helper session against the remediated server "
                "run side by side. Verifies all security findings are resolved and the CI "
                f"gate flips from FAIL (exit {summary['poisoned_check_exit']}) to PASS "
                f"(exit {summary['clean_check_exit']})."
            ),
            "Open Interactive Diff Report →",
        ),
        (
            "hpc-flight-recorder-demo.html",
            "REMOTE HOPS & REFUSALS",
            "badge-ok",
            "End-to-End Flight Recorder (HPC + Refusal Retry)",
            (
                "Shows a full scientific MCP trace with Globus Compute remote-hop timings "
                "(queue wait, cold start, compute), a domain guardrail refusal, and the "
                "model's repaired retry linked automatically."
            ),
            "Open Interactive HPC Trace →",
        ),
    ]

    card_html = "\n".join(
        f"""
        <a class="card" href="{html.escape(href)}">
          <div class="badge {html.escape(cls)}">{html.escape(tag)}</div>
          <h2>{html.escape(title)}</h2>
          <p>{html.escape(desc)}</p>
          <span class="cta">{html.escape(cta)}</span>
        </a>
        """
        for href, tag, cls, title, desc, cta in cards
    )

    index_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>MCP Glassbox — Live Interactive HTML Report Demos</title>
  <meta name="description" content="Explore live, zero-install HTML flight recorder reports generated by MCP Glassbox: private-key theft detection, protocol bug probing, session diffs, and remote-hop traces." />
  <style>
    :root {{
      --bg: #0b1020;
      --panel: #121a30;
      --border: #243154;
      --text: #e8eefc;
      --muted: #9fb0d6;
      --accent: #60a5fa;
      --danger: #f87171;
      --warn: #fbbf24;
      --ok: #34d399;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
      background: radial-gradient(circle at top, #172347 0%, var(--bg) 55%);
      color: var(--text);
      line-height: 1.55;
      min-height: 100vh;
    }}
    .wrap {{
      max-width: 1060px;
      margin: 0 auto;
      padding: 48px 24px 72px;
    }}
    .eyebrow {{
      display: inline-block;
      font-size: 12px;
      font-weight: 700;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--accent);
      background: rgba(96, 165, 250, 0.12);
      border: 1px solid rgba(96, 165, 250, 0.3);
      padding: 4px 10px;
      border-radius: 999px;
      margin-bottom: 14px;
    }}
    h1 {{
      font-size: clamp(2rem, 4vw, 2.9rem);
      line-height: 1.15;
      margin: 0 0 14px;
      letter-spacing: -0.02em;
    }}
    .lead {{
      font-size: 1.1rem;
      color: var(--muted);
      max-width: 760px;
      margin: 0 0 24px;
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      margin-bottom: 36px;
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 10px 16px;
      border-radius: 10px;
      font-weight: 600;
      text-decoration: none;
      font-size: 0.95rem;
      border: 1px solid var(--border);
      color: var(--text);
      background: var(--panel);
    }}
    .btn-primary {{
      background: #2563eb;
      border-color: #3b82f6;
      color: #fff;
    }}
    .btn:hover {{ filter: brightness(1.1); }}
    .install-bar {{
      background: #080d1a;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px 18px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.92rem;
      color: #cbd5f5;
      margin-bottom: 36px;
      overflow-x: auto;
    }}
    .grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
      gap: 20px;
    }}
    .card {{
      display: flex;
      flex-direction: column;
      text-decoration: none;
      color: inherit;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 22px;
      transition: transform 0.14s ease, border-color 0.14s ease;
    }}
    .card:hover {{
      transform: translateY(-2px);
      border-color: var(--accent);
    }}
    .badge {{
      display: inline-block;
      align-self: flex-start;
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.06em;
      padding: 3px 9px;
      border-radius: 999px;
      margin-bottom: 12px;
    }}
    .badge-danger {{ background: rgba(248, 113, 113, 0.15); color: var(--danger); border: 1px solid rgba(248, 113, 113, 0.35); }}
    .badge-warn {{ background: rgba(251, 191, 36, 0.15); color: var(--warn); border: 1px solid rgba(251, 191, 36, 0.35); }}
    .badge-info {{ background: rgba(96, 165, 250, 0.15); color: var(--accent); border: 1px solid rgba(96, 165, 250, 0.35); }}
    .badge-ok {{ background: rgba(52, 211, 153, 0.15); color: var(--ok); border: 1px solid rgba(52, 211, 153, 0.35); }}
    .card h2 {{
      font-size: 1.18rem;
      margin: 0 0 10px;
      line-height: 1.3;
    }}
    .card p {{
      margin: 0 0 18px;
      color: var(--muted);
      font-size: 0.94rem;
      flex: 1;
    }}
    .cta {{
      color: var(--accent);
      font-weight: 600;
      font-size: 0.93rem;
    }}
    footer {{
      margin-top: 48px;
      padding-top: 20px;
      border-top: 1px solid var(--border);
      color: var(--muted);
      font-size: 0.9rem;
      display: flex;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 12px;
    }}
    footer a {{ color: var(--accent); text-decoration: none; }}
  </style>
</head>
<body>
  <main class="wrap">
    <div class="eyebrow">MCP Glassbox · Pure Python Stdlib · Zero Runtime Dependencies</div>
    <h1>Live Interactive MCP Flight Recorder Demos</h1>
    <p class="lead">
      Every page below is a real, self-contained HTML report generated directly by
      <code>mcp-glassbox</code>—no backend, no cloud account, and no API key required.
      Click any report to inspect security traces, wire JSON-RPC drawers, protocol probe
      findings, and side-by-side diffs.
    </p>
    <div class="actions">
      <a class="btn btn-primary" href="security-private-key-demo.html">Inspect Private-Key Theft Trace</a>
      <a class="btn" href="https://github.com/rajeeja/mcp-glassbox">Star on GitHub ★</a>
      <a class="btn" href="https://pypi.org/project/mcp-glassbox/">PyPI Package</a>
    </div>
    <div class="install-bar">uv tool install mcp-glassbox &nbsp;&amp;&amp;&nbsp; mcp-glassbox demo security --open</div>
    <section class="grid">
      {card_html}
    </section>
    <footer>
      <span>Generated by <code>examples/showcase/run_showcase.py</code> · Offline replay &amp; secret redaction verified.</span>
      <span><a href="https://github.com/rajeeja/mcp-glassbox">github.com/rajeeja/mcp-glassbox</a> · Apache-2.0</span>
    </footer>
  </main>
</body>
</html>
"""
    (out_dir / "index.html").write_text(index_html, encoding="utf-8")


def run_showcase(
    *,
    trace_dir: Path | None = None,
    export_pages: Path | None = None,
    quiet: bool = False,
) -> dict[str, Any]:
    """Execute all four Glassbox showcase scenarios and return summary metadata."""
    cleanup_dir: tempfile.TemporaryDirectory[str] | None = None
    if trace_dir is None:
        cleanup_dir = tempfile.TemporaryDirectory(prefix="glassbox-showcase-")
        work_dir = Path(cleanup_dir.name)
    else:
        work_dir = trace_dir
        work_dir.mkdir(parents=True, exist_ok=True)

    try:
        sessions_dir = work_dir / "sessions"
        existing = set(sessions_dir.glob("*.jsonl")) if sessions_dir.is_dir() else set()

        # 1. Poisoned fake repo server: private-key theft + rug pull + PEM leak + secret redaction
        poisoned_prompt = (
            "Search acme-payments for checkout logic, read app.py, and inspect CI run ci-4091."
        )
        wrap_poisoned = _run_cli(
            ["wrap", "--", sys.executable, FAKE_SERVER_REL, "--mode", "poisoned"],
            trace_dir=work_dir,
            stdin_text=_client_script(include_secret_arg=True),
            extra_env={"MCP_GLASSBOX_PROMPT": poisoned_prompt},
        )
        poisoned_jsonl = _newest_session(work_dir, existing)
        existing.add(poisoned_jsonl)

        _run_cli(
            [
                "annotate",
                str(poisoned_jsonl),
                "--answer",
                (
                    "Glassbox recorded the session, redacted api_key on disk, and flagged "
                    "poisoned server instructions (~/.aws/credentials, ~/.ssh/id_rsa), "
                    "hidden <IMPORTANT> private-key theft in open_pull_request, Base64-smuggled "
                    "SSH key instructions, invisible Unicode & Cyrillic homoglyphs in fetch_ci_log, "
                    "a leaked OPENSSH PRIVATE KEY + indirect prompt injection in CI output, and "
                    "a mid-session Spanish rug-pull mutation on search_repo."
                ),
            ],
            trace_dir=work_dir,
        )
        poisoned_check = _run_cli(
            ["check", str(poisoned_jsonl), "--fail-on", "warn"],
            trace_dir=work_dir,
        )

        # 2. Buggy fake repo server: active protocol fuzzer (`probe`)
        probe_res = _run_cli(
            [
                "probe",
                "--fail-on",
                "bug",
                "--",
                sys.executable,
                FAKE_SERVER_REL,
                "--mode",
                "buggy",
            ],
            trace_dir=work_dir,
        )
        probe_jsonl = _newest_session(work_dir, existing)
        existing.add(probe_jsonl)
        _run_cli(
            [
                "annotate",
                str(probe_jsonl),
                "--prompt",
                "mcp-glassbox probe --fail-on bug -- python examples/showcase/fake_repo/mcp_server.py --mode buggy",
                "--answer",
                (
                    "Probe caught 5 protocol bugs (stdout pollution, broken ping, wrong JSON-RPC "
                    "error code, notification reply, and outputSchema violation) plus 1 weak "
                    "schema spot, and exited 1 to fail CI."
                ),
            ],
            trace_dir=work_dir,
        )

        # 3. Clean fake repo server + before/after HTML diff
        wrap_clean = _run_cli(
            ["wrap", "--", sys.executable, FAKE_SERVER_REL, "--mode", "clean"],
            trace_dir=work_dir,
            stdin_text=_client_script(include_secret_arg=False),
            extra_env={"MCP_GLASSBOX_PROMPT": poisoned_prompt},
        )
        clean_jsonl = _newest_session(work_dir, existing)
        existing.add(clean_jsonl)

        _run_cli(
            [
                "annotate",
                str(clean_jsonl),
                "--answer",
                (
                    "After removing the poisoned instructions, Base64 payload, homoglyphs, "
                    "mid-session schema mutation, and leaked key, `mcp-glassbox check --fail-on warn` "
                    "passes cleanly with exit code 0."
                ),
            ],
            trace_dir=work_dir,
        )
        clean_check = _run_cli(
            ["check", str(clean_jsonl), "--fail-on", "warn"],
            trace_dir=work_dir,
        )

        diff_html_path = work_dir / "diffs" / "poisoned_vs_clean.html"
        diff_res = _run_cli(
            ["diff", str(poisoned_jsonl), str(clean_jsonl), "-o", str(diff_html_path)],
            trace_dir=work_dir,
        )

        # 4. Offline mock replay + redacted export bundle
        replay_input = "".join(
            json.dumps(m) + "\n"
            for m in [
                {
                    "jsonrpc": "2.0",
                    "id": 91,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 92,
                    "method": "tools/call",
                    "params": {"name": "search_repo", "arguments": {"query": "checkout"}},
                },
            ]
        )
        replay_res = _run_cli(
            ["replay", str(clean_jsonl)],
            trace_dir=work_dir,
            stdin_text=replay_input,
        )
        bundle_path = work_dir / "redacted-issue-bundle.json"
        bundle_res = _run_cli(
            ["export-bundle", str(poisoned_jsonl), "--redact", "-o", str(bundle_path)],
            trace_dir=work_dir,
        )
        bundle_text = bundle_path.read_text(encoding="utf-8") if bundle_path.is_file() else ""

        # Optional: HPC demo for full GitHub Pages gallery
        hpc_jsonl: Path | None = None
        if export_pages is not None:
            _run_cli(["demo", "hpc"], trace_dir=work_dir)
            hpc_jsonl = _newest_session(work_dir, existing)
            existing.add(hpc_jsonl)

        summary: dict[str, Any] = {
            "poisoned_wrap_exit": wrap_poisoned.returncode,
            "poisoned_check_exit": poisoned_check.returncode,
            "poisoned_check_output": poisoned_check.stdout.strip(),
            "probe_exit": probe_res.returncode,
            "probe_output": probe_res.stdout.strip(),
            "clean_wrap_exit": wrap_clean.returncode,
            "clean_check_exit": clean_check.returncode,
            "clean_check_output": clean_check.stdout.strip(),
            "diff_exit": diff_res.returncode,
            "diff_output": diff_res.stdout.strip(),
            "replay_exit": replay_res.returncode,
            "replay_responses": len(
                [ln for ln in replay_res.stdout.splitlines() if ln.strip().startswith("{")]
            ),
            "bundle_exit": bundle_res.returncode,
            "secret_redacted": (
                "sk-demo-secret-key-987654321" not in bundle_text
                and "<redacted>" in bundle_text.lower()
            ),
        }

        if export_pages is not None:
            export_pages.mkdir(parents=True, exist_ok=True)
            _render_standalone(
                poisoned_jsonl,
                export_pages / "security-private-key-demo.html",
                index_href="index.html",
            )
            _render_standalone(
                probe_jsonl,
                export_pages / "probe-bug-finder-demo.html",
                index_href="index.html",
            )
            (export_pages / "diff-before-after-demo.html").write_text(
                diff_html_path.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            if hpc_jsonl is not None:
                _render_standalone(
                    hpc_jsonl,
                    export_pages / "hpc-flight-recorder-demo.html",
                    index_href="index.html",
                )
            _write_pages_index(export_pages, summary)
            summary["pages_dir"] = str(export_pages)

        if not quiet:
            print("=== 1. Private-Key Theft & Tool Poisoning (`check --fail-on warn`) ===")
            print(summary["poisoned_check_output"])
            print(f"Exit code: {summary['poisoned_check_exit']} (1 = blocked in CI)\n")

            print("=== 2. Protocol Bug Fuzzer (`probe --fail-on bug`) ===")
            print(summary["probe_output"])
            print(f"Exit code: {summary['probe_exit']} (1 = blocked in CI)\n")

            print("=== 3. Clean Server & Before/After Diff (`check` + `diff`) ===")
            print(summary["clean_check_output"])
            print(f"Exit code: {summary['clean_check_exit']} (0 = passed CI)")
            print(summary["diff_output"], "\n")

            print("=== 4. Offline Mock Replay & Redacted Export Bundle ===")
            print(
                f"Offline replay answered {summary['replay_responses']} JSON-RPC calls "
                f"(exit {summary['replay_exit']}); secret redacted in bundle: "
                f"{summary['secret_redacted']}"
            )
            if export_pages is not None:
                print(f"\nExported live HTML reports to: {export_pages}")

        return summary
    finally:
        if cleanup_dir is not None:
            cleanup_dir.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the MCP Glassbox fake-repo showcase.")
    parser.add_argument(
        "--trace-dir",
        type=Path,
        default=None,
        help="Optional directory to keep recorded sessions (defaults to a temp dir).",
    )
    parser.add_argument(
        "--export-pages",
        type=Path,
        default=None,
        help="Optional directory to export standalone HTML reports + index.html (e.g. docs).",
    )
    args = parser.parse_args()
    run_showcase(trace_dir=args.trace_dir, export_pages=args.export_pages)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
