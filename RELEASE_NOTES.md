# MCP Glassbox 0.2.0 — Merry Christmas 🎄

**First public release** (2026-12-24).

## Why this exists

When an MCP session goes wrong, the real question is rarely *"which raw JSON-RPC
line failed?"* It is *"what did the client actually send, did the server hide
unsafe instructions or bloat my context window, did it return a useful error so
the model could recover, and how do I reproduce this offline without credentials?"*

We wanted a single lightweight tool that answers all of that from one static
HTML file—on a laptop, in CI, or behind a firewall—with **zero runtime
dependencies** and **nothing to sign up for**.

## What is included

- **Transparent flight recorder (`wrap` & `proxy-http`):** Records any stdio or
  Streamable-HTTP/SSE MCP server with zero server code changes. Writes a
  self-contained, live-refreshing HTML report that includes a built-in *How MCP
  Works Under the Hood* walkthrough and collapsible raw JSON-RPC wire drawers.
- **One-command client setup (`install`):** Wraps stdio servers in **Claude
  Desktop, Cursor, Antigravity (`agy`), VS Code, OpenCode, and Claude Code**
  configs (user or project scope), with timestamped backups, `--dry-run`, and
  `--uninstall`.
- **Passive security & context-footprint scanner:** Checks tool descriptions,
  parameter schemas, `initialize` server instructions, and tool outputs across
  12 languages for prompt injection, secrecy directives, private-key/credential
  harvesting (`~/.ssh`, `~/.aws/credentials`, leaked PEM keys), hidden tags,
  Base64 smuggling, invisible Unicode/bidi overrides/homoglyphs, mid-session
  rug-pull drift, and context-window bloat (>40 KB / ~10,000 tokens or 50+ tools).
- **Active protocol prober (`probe`):** Fuzzes both local stdio servers
  (`probe -- <cmd>`) and remote Streamable-HTTP endpoints (`probe --url <URL>`)
  with unknown methods, notifications, missing/wrong-typed arguments, and
  `outputSchema` checks—catching real server bugs with zero YAML config.
- **CI gates & GitHub Code Scanning (`check` & `--sarif`):** Turn any recorded
  session or probe run into a CI gate (`--fail-on bug` / `--fail-on warn`) and
  emit pure-stdlib **SARIF 2.1.0** JSON for `github/codeql-action/upload-sarif@v3`.
- **Offline `replay`, `diff`, local history & exports:** Replay any recorded
  session offline as a mock MCP server, compare two runs side by side in HTML
  (`diff`), browse SQLite-indexed history (`list`, `history`, `ui`), and export
  redacted JSON, HAR 1.2, or OpenTelemetry OTLP spans.
- **Local-first privacy:** Secret-looking arguments and `Authorization`/`Cookie`
  headers are redacted before touching disk.
- **Fake-repo showcase & live demos:** Explore live zero-install HTML reports at
  https://rajeeja.github.io/mcp-glassbox/ or run
  `python examples/showcase/run_showcase.py` locally.

## Quick start

```bash
uv tool install mcp-glassbox
mcp-glassbox demo security --open
```

## Thanks & prior art

MCP Glassbox builds on ideas from the wider MCP community:
**[MCP Inspector](https://github.com/modelcontextprotocol/inspector)**,
**[MCPJam](https://github.com/MCPJam/inspector)**,
**[OpenTelemetry](https://opentelemetry.io)**,
**[mcp-shark](https://github.com/mcp-shark/mcp-shark)**,
**[Reticle](https://github.com/LabTerminal/mcp-reticle)**,
**[MCPSpy](https://github.com/alex-ilgayev/mcpspy)**, VCR-style HTTP/MCP
recorders, published MCP tool-poisoning research, and hosted observability
platforms like **[Langfuse](https://langfuse.com)** and
**[Braintrust](https://www.braintrust.dev)** (which Glassbox exports to via OTLP).

## Known limits

- Prompts and final answers appear only when provided via `MCP_GLASSBOX_PROMPT`,
  `annotate`, or the SDK; otherwise intent is inferred from `tools/call`.
- Retry linking is heuristic (same tool, close in time, changed arguments).
- `replay` matches `tools/call` on exact arguments.
- Servers returning only plain text produce thinner reports than structured JSON.
