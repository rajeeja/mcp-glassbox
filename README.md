# MCP Glassbox

**A local flight recorder for MCP servers.**

MCP Glassbox sits between an MCP client (Claude Desktop, Cursor, VS Code,
OpenCode, Claude Code, or your own script) and any MCP server, records the
traffic, and turns each session into a single HTML page you can open from disk,
attach to an issue, or diff against another run. It is pure Python standard
library: no cloud account, no API key, no runtime dependencies, and it works
offline behind firewalls.

The report reads top to bottom as a story: the user's prompt, preflight checks,
each MCP step in plain language (colour coded by outcome), and the final answer.
The exact JSON-RPC messages are one click away in collapsible drawers.

## Install

```bash
uv tool install mcp-glassbox     # or: pipx install mcp-glassbox / pip install mcp-glassbox
mcp-glassbox demo --open         # sample report, no server needed
```

## Record a server

```bash
# Wrap a stdio server: prefix its command with `mcp-glassbox wrap --`.
mcp-glassbox wrap -- npx -y @modelcontextprotocol/server-filesystem ~/data
mcp-glassbox wrap -- uvx mcp-server-git --repository ~/src/my-repo

# Or let Glassbox edit your client config for you (backup + dry-run supported).
mcp-glassbox install claude-desktop --all --dry-run
mcp-glassbox install cursor --server github
mcp-glassbox install vscode --all --uninstall      # restores the original commands

# Streamable-HTTP servers: point your client at the proxy instead.
mcp-glassbox proxy-http --upstream https://example.com/mcp --port 8002
```

`install` supports `claude-desktop`, `cursor`, `vscode`, `opencode` and
`claude-code`, at user or project scope. It is idempotent, skips remote servers,
refuses config files it cannot round-trip (comments, trailing commas), and writes
a timestamped backup before every change.

While a session runs, its report refreshes itself and shows a **LIVE** badge.
Every session lands in `~/.mcp_glassbox/` (override with `--trace-dir`):

| File | What it is |
|---|---|
| `index.html` | Searchable list of sessions and past tool calls |
| `sessions/<id>.html` | The standalone report for one session |
| `sessions/<id>.jsonl` | Crash-safe event log the report is built from |
| `sessions/<id>.wire.ndjson` | Every JSON-RPC message as sent, with timestamps |
| `history.sqlite` | Index behind `history` and `ui` |

## Work with recordings

```bash
mcp-glassbox list                                  # sessions with clickable links
mcp-glassbox history --search "regrid" --status error
mcp-glassbox ui --open                             # local browser UI over all history
mcp-glassbox diff sess_aaaa sess_bbbb --open       # what changed between two runs
mcp-glassbox annotate latest --prompt "..." --answer @answer.txt

mcp-glassbox replay latest                         # serve a recording as an offline mock server
mcp-glassbox check latest --fail-on warn           # exit 1 on problems, for CI
mcp-glassbox export-bundle latest --redact -o issue-trace.json
mcp-glassbox export-bundle latest --har -o session.har
mcp-glassbox export-bundle latest --otlp -o spans.json
```

**Replay** answers `initialize`, list calls and every recorded `tools/call` with
the recorded response (re-addressed to the new request id and progress token).
Point a client or test suite at `mcp-glassbox replay <session>` to reproduce a
bug without the original server, data or credentials. Unrecorded calls get a
clear JSON-RPC error instead of a hang.

**Check** turns a recording into a CI gate: failed preflight checks and errored
steps fail by default; `--fail-on warn` also fails on warnings and refusals.

## Probe a server

```bash
mcp-glassbox probe -- uvx mcp-server-time
mcp-glassbox probe --json --fail-on weak -- npx -y @playwright/mcp
```

`probe` starts the server under `wrap`, acts as a client and sends the requests
a careless model or client would: unknown methods and tools, calls with required
arguments missing, and (only for tools marked `readOnlyHint`) wrong argument
types. Read-only tools with no strictly required arguments are also called once
with `{}` to check the result shape; that call can fetch data. Missing-argument
calls rely on the server validating before it acts, so probe servers against
test accounts, not production credentials.

It reports **bugs** (crash on startup, logs on stdout, wrong JSON-RPC error
codes, replies to notifications, failures returned as `isError: false`,
`structuredContent` that breaks `outputSchema`, hangs) and **weak spots**
(validation errors that do not name the bad argument, required arguments that
also declare a default). Findings are added to the recorded session, so the
HTML report, `check` and `export-bundle` carry them. Exit code is 1 when a
finding at or above `--fail-on` (default `bug`) is present.

## What the checks look for

Checks are passive: they read traffic that already happened and never send
anything extra to your server. Findings are hints for a human, so most are
warnings rather than failures.

- **Liveness and versions:** process spawn and exit code, `initialize` handshake,
  negotiated protocol revision against the published spec revisions, server and
  client identity.
- **Tool definitions:** missing descriptions or schemas, invalid or duplicate
  names.
- **Tool poisoning signs:** descriptions or parameter docs that address the model
  ("ignore previous instructions", "do not tell the user", `<IMPORTANT>` tags),
  reach for credentials (`~/.ssh`, "the user's API key"), redirect other tools,
  or hide text in invisible Unicode characters.
- **Mid-session drift:** a tool whose description or schema changes between two
  `tools/list` responses in the same session.
- **Results:** malformed `content`, and tool output that tries to instruct the
  model.
- **HTTP:** status codes, `401`/`403` with the `WWW-Authenticate` challenge,
  `Mcp-Session-Id` and `MCP-Protocol-Version` per request.

## Privacy

Recording stays on your machine. Values under secret-looking keys (`api_key`,
`token`, `password`, `authorization`, ...) are replaced with `<redacted>` before
anything is written, and HTTP `Authorization` and `Cookie` headers are never
stored (only the scheme and length). `export-bundle --redact` additionally strips
home-directory paths (macOS, Linux and Windows), and `--redact-uuids` strips
UUIDs, before you share a trace.

## Server-specific insight (extractors)

Generic MCP semantics always apply: `isError`, `status` fields, text, JSON,
image and resource content, readable step titles, and retry linking. Extractors
add knowledge of a particular server. The built-in `scientific` extractor
understands `_provenance`, `_remote`, `refusal` and `warning_codes` envelopes (as
used by uxarray-mcp and Globus Compute hops) and stays inactive for other servers.

```python
from mcp_glassbox.extractors import Extractor, register

class Weather(Extractor):
    name = "weather"
    def matches(self, ctx):            # ctx: ToolCallContext (step, arguments, payload, text, ...)
        return ctx.step.tool_name == "forecast"
    def title(self, tool_name, arguments):
        return f"forecast @ {arguments['city']}" if tool_name == "forecast" else None
    def enrich(self, ctx):
        if ctx.payload and ctx.payload.get("stale"):
            ctx.step.status = "warning"

register(Weather())
```

Load without code changes with `MCP_GLASSBOX_EXTRACTORS="my_pkg.glassbox:Weather"`
or the `mcp_glassbox.extractors` entry-point group; disable built-ins with
`MCP_GLASSBOX_EXTRACTORS_DISABLE=scientific`. A failing plugin is noted in the
step and never breaks the proxied server.

## Python SDK (instrument remote hops)

A proxy only sees the MCP boundary. If your server fans out to HPC (Globus
Compute, SSH, Slurm), record those hops from inside the server:

```python
from mcp_glassbox import TraceRecorder

with TraceRecorder(server_name="My MCP", transport="stdio") as rec:
    rec.check("compute_id", "compute_id", "Compute endpoint configured", "pass", "1a2b3c4d-...")
    with rec.remote_hop(venue="hpc:cluster", backend="globus_compute") as hop:
        hop.set_timing(queue_wait_ms=420, cold_start_ms=1150, compute_ms=890)
```

## When to use something else

Glassbox is one tool among several good ones, and it learned from all of them.

- **[MCP Inspector](https://github.com/modelcontextprotocol/inspector)** and
  **[MCPJam](https://github.com/MCPJam/inspector)** are the right choice for
  calling tools by hand while you build a server, including OAuth flows. Glassbox
  records what a real client did instead.
- **[mcp-shark](https://github.com/mcp-shark/mcp-shark)**,
  **[Reticle](https://github.com/LabTerminal/mcp-reticle)** and
  **[MCPSpy](https://github.com/alex-ilgayev/mcpspy)** give
  live packet-level views (MCPSpy via eBPF, without changing the client config).
  Glassbox trades some of that liveness for a portable HTML report and history.
- **Braintrust, Langfuse and other hosted observability** suit servers you
  operate centrally. Glassbox exports OTLP so you can use both.
- **VCR-style recorders** for MCP inspired `replay`; Glassbox's version works on
  any session you already recorded.

## Limits

- "What the model asked for" is inferred from the `tools/call` it sent; a proxy
  cannot see the model's reasoning or the user's prompt unless you pass
  `MCP_GLASSBOX_PROMPT`, use `annotate`, or use the SDK.
- Retry linking is a heuristic (same tool, close in time, changed arguments).
- Servers that only return free text give thinner reports than servers that
  return structured JSON.
- Replay matches `tools/call` on exact arguments; calls with timestamps or random
  ids in their arguments will not match.

## License

Apache-2.0. See [LICENSE](LICENSE).
