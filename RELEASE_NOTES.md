# MCP Glassbox 0.2.0 — Merry Christmas 🎄

Released 2026-12-24.

## What is new in 0.2.0

- **`mcp-glassbox probe` (stdio & Streamable-HTTP protocol bug fuzzer):** drives
  a local stdio server (`probe -- <cmd>`) or remote Streamable-HTTP endpoint
  (`probe --url <URL>`) with unknown methods, missing and wrong-typed arguments,
  notifications, and `outputSchema` checks, flagging protocol bugs, weak
  validation errors, and context-window bloat, and exiting `1` in CI.
- **SARIF 2.1.0 output (`--sarif`) for GitHub Code Scanning:** both `probe` and
  `check` emit pure-stdlib SARIF 2.1.0 JSON (`--sarif -o glassbox.sarif`) ready
  for `github/codeql-action/upload-sarif@v3`.
- **Context-window bloat detection (`lint_schema_bloat`):** passively flags
  `tools/list` catalogs exceeding ~10,000 estimated prompt tokens (40 KB) or 50
  tools and identifies the largest tool definitions.
- **Upgraded security & tool-poisoning scanner (12 languages):** inspects tool
  descriptions, parameter schemas, `initialize` server instructions, and tool
  results for private-key harvesting (`~/.ssh`, `~/.aws/credentials`, leaked PEM
  keys), hidden XML/Markdown tags, Base64-smuggled instructions, invisible
  Unicode, bidi overrides, mixed-script homoglyphs, and mid-session rug-pull
  schema changes.
- **Redesigned HTML trace report:** adds a top-level security scan dashboard
  with matched evidence snippets, clearer MCP lifecycle cards, and collapsible
  JSON-RPC wire drawers.
- **Fake-repo showcase & live GitHub Pages demos:** run
  `python examples/showcase/run_showcase.py` (zero external dependencies) or
  explore the live interactive HTML reports at
  https://rajeeja.github.io/mcp-glassbox/.
- **Client config installer now includes Antigravity (`agy`):** `mcp-glassbox
  install` supports `claude-desktop`, `cursor`, `antigravity`, `vscode`,
  `opencode`, and `claude-code` (user and project scopes, with backups,
  `--dry-run`, and `--uninstall`).
- **Stability & cross-platform fixes:** clean server-exit handling in `wrap`,
  Windows closed-pipe handling in `proxy_stdio`, faster HTTP proxy binding,
  `SIGTERM` finalization, Windows `file://` URI handling in `probe`, and
  complete PyPI package metadata.

---

# MCP Glassbox 0.1.0

First release.

## Why this exists

We build [uxarray-mcp-server](https://github.com/UXARRAY/uxarray-mcp-server), an MCP
server that lets an assistant analyse unstructured-grid climate and weather data, and
that can send work to HPC systems through Globus Compute. When a session went wrong,
the hard question was rarely "which JSON-RPC message failed". It was "did the server
refuse a bad request on purpose, did the assistant fix its arguments and retry, did the
work actually run on the cluster or locally, and was the endpoint even up?" We wanted
to answer that from one file, on a laptop or a login node, with nothing to sign up for.

Glassbox sits between any MCP client and any stdio (or HTTP) server, records the whole
conversation, and writes a static HTML page that reads top to bottom: the prompt, the
preflight checks, each MCP step with its arguments and outcome, and the final answer.
The raw wire JSON is still there in collapsible drawers.

## Thanks

This project stands on work by others, and we used all of these while building it.

- **[MCP Inspector](https://github.com/modelcontextprotocol/inspector)** is the reference
  way to poke at a server by hand. It taught us what a server looks like from the
  protocol's point of view, and it is still what we reach for to try a single tool.
- **[MCPJam Inspector](https://github.com/MCPJam/inspector)** showed how useful it is to
  put real models in the loop and show every JSON-RPC message next to the chat.
- **[OpenTelemetry](https://opentelemetry.io)** and the GenAI semantic conventions gave us
  a span model that others already understand, so Glassbox can export OTLP instead of
  inventing a format.
- **[mcp-shark](https://github.com/mcp-shark/mcp-shark)**,
  **[Reticle](https://github.com/LabTerminal/mcp-reticle)** and
  **[MCPSpy](https://github.com/alex-ilgayev/mcpspy)** showed what a live, packet-level
  view of MCP traffic should feel like, and MCPSpy showed it can be done without touching
  the client at all. Our live-refreshing report came from using them.
- **VCR-style recorders** for HTTP and MCP test suites gave us the idea for `replay`:
  a recording should double as a mock server.
- Published **tool-poisoning research** (hidden `<IMPORTANT>` instructions, "rug pull"
  description changes) shaped the passive security checks.
- **[Langfuse](https://langfuse.com)**, **[Braintrust](https://www.braintrust.dev)** and
  similar platforms set the bar for what an LLM trace should show, and they are the right
  tools for teams running hosted servers at scale. Glassbox exports to them rather than
  competing with them.

## How our case was different

- **Passive, not interactive.** Inspectors drive the server themselves. We needed to
  record what a real client (Claude Desktop, Cursor, OpenCode) actually did, unchanged.
- **Local first.** Scientific MCP servers are installed with `pip` or `uv` by individual
  researchers, often on machines behind lab firewalls. Glassbox uses only the Python
  standard library, keeps data in `~/.mcp_glassbox/`, and its reports open from `file://`.
- **Refusals and retries are the story.** A good scientific server refuses invalid
  requests and says how to fix them. Glassbox shows the refusal, the suggested fix, and
  the retry that followed, linked together.
- **Remote hops.** When a tool runs on an HPC endpoint, the report shows the venue,
  queue and compute time, and the preflight checks for that endpoint.
- **Server agnostic.** Nothing above is specific to UXarray. Server-specific insight
  comes from small extractor plugins; everything else works with any MCP server.

## What is in 0.1.0

- `mcp-glassbox wrap -- <server command>` records a stdio server with no code changes;
  `install` edits Claude Desktop, Cursor, VS Code, OpenCode or Claude Code configs to do
  it for you, with a backup, `--dry-run` and `--uninstall`.
- `proxy-http` records Streamable HTTP servers, streaming SSE through as it arrives,
  with session ids, protocol version and `401`/`403` auth challenges in the report.
  Authorization and cookie values are never stored.
- Server notifications, progress (folded into the call it belongs to), cancellations,
  and server-to-client requests such as sampling, elicitation and roots are recorded.
- Reports refresh themselves while a session is live.
- Passive checks: protocol revision, malformed tool definitions, tool-poisoning signs,
  tool definitions that change mid-session, and tool output that addresses the model.
- A full wire log per session, which powers `replay` (serve a recording as an offline
  mock server), `export-bundle --har`, and `check` (exit non-zero for CI).
- SQLite history across sessions, with `list`, `history`, `diff`, `annotate` and a
  local `ui`.
- `export-bundle` writes path-redacted JSON or OTLP for attaching to an issue.
- A small Python SDK for servers that want to add their own checks and remote hops.
- Runs on macOS, Linux and Windows; recording adds well under a millisecond per call.

## Known limits

- When calls are scripted rather than chosen by a model, "the assistant asked for" is
  inferred from the call itself.
- Retry linking is a heuristic based on the tool name and the preceding refusal.
- Replay matches tool calls on exact arguments.
- The final answer is only shown if the client passes it in (`annotate`).
- Servers that return plain text get thinner reports than ones that return structured
  results.
