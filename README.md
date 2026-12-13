# MCP Glassbox

**Turn any MCP server from a black box into a glass box.**

MCP Glassbox is a **zero-dependency, local-first HTML debugger & query history archive** for [Model Context Protocol (MCP)](https://modelcontextprotocol.io) servers — built for local stdio installs, web-hosted HTTP MCPs, and remote HPC execution hops (Globus Compute, SSH, Slurm).

When you finish an LLM session, click one link to see **the complete mechanics of what happened** from handshake to final JSON result — and search back across **every analysis and query you have ever run**:

- **Did the server start and respond live?** (`initialize` handshake, PID, startup latency)
- **Were all versions verified?** (server, MCP protocol, Python/OS, domain libraries)
- **Were remote HPC endpoints up and Compute IDs configured?** (e.g., Chrysalis status, Compute ID check, worker probe)
- **What did the LLM decide vs. what did the MCP server do?** Side-by-side glass panes showing which tool the LLM chose (out of N advertised), exact arguments, **parameter diffs on retries**, and the server's checks, routing, guardrails, timing breakdown, and JSON envelope.
- **Persistent local history (`SQLite` + clickable HTML):** Search every past query across sessions and jump straight to the exact step (`sessions/<id>.html#<step_id>`).

Zero cloud accounts. Zero API keys. Zero runtime dependencies. Works completely offline via `file://` — even behind DOE/academic HPC firewalls.

---

## Why MCP Glassbox? (vs. Braintrust, Langfuse, PostHog, MCP Inspector)

When people ask *"Why not just use Braintrust, Langfuse, PostHog, or the official MCP Inspector?"*, the answer comes down to **who runs the server** and **what you are trying to debug**:

| Tool | Best for | Where it falls short for local / scientific MCPs |
|---|---|---|
| **Braintrust / Langfuse / PostHog** | **Hosted / SaaS MCP servers** you operate centrally for product analytics & evals | Requires cloud accounts/API keys (impossible to ship in a `pip`/`uv`-installed open-source MCP); sends local file paths, datasets, and intents off-premise; blind to HPC/SSH/Globus hops and local config checks |
| **Official `@modelcontextprotocol/inspector`** | Manually invoking tools while developing a server | Interactive test client, not a passive recorder between a real LLM (Claude, Cursor, OpenCode) and your server; no cross-session query history |
| **Generic Node/Go stdio proxies** (`mcp-scope`, `mcp-devtools`, `mcp-shark`) | Live JSON-RPC packet timelines for web/Node developers | Requires Node/Electron or a running daemon; treats the server as a black-box JSON-RPC pipe — no preflight checks, no LLM-vs-server diff panes, no static clickable `.html` artifact, no HPC remote-hop stitching |
| **MCP Glassbox** | **Local-first open-source, scientific, & hybrid local↔HPC MCPs** (plus web-hosted HTTP MCPs) | Pure Python stdlib (`pip`/`uv` install), **one-click static `.html` traces + SQLite query history**, preflight version/Compute-ID/endpoint checks, side-by-side **LLM choice vs. MCP server mechanics**, and **OTLP + redacted JSON export** when you *do* want to attach a trace to a GitHub issue or ship spans to Grafana/Langfuse |

> **Complementary, not mutually exclusive:** MCP Glassbox exports standard OpenTelemetry (`--otlp`) and path-redacted JSON bundles (`--redact`), so teams that already run Langfuse, Grafana Tempo, or Braintrust on hosted deployments can still plug straight in — while every local user gets full Glassbox visibility with zero vendor lock-in.

---

## Quick start

```bash
# 1. Wrap ANY existing stdio MCP server with zero code changes
mcp-glassbox wrap -- uxarray-mcp serve

# 2. Browse your searchable history of ALL past sessions & queries
mcp-glassbox ui --open

# 3. Search past queries from the terminal
mcp-glassbox history --search chrysalis

# 4. Generate a sample UXarray + Chrysalis trace and open it in your browser
mcp-glassbox demo --open

# 5. Export a path-redacted trace bundle to attach to a GitHub issue
mcp-glassbox export-bundle ~/.mcp_glassbox/sessions/<id>.jsonl --redact -o issue-trace.json

# 6. Attach the user's prompt and the assistant's final answer (prompt → answer story)
MCP_GLASSBOX_PROMPT="Regrid tas to HEALPix and compare" mcp-glassbox wrap -- uxarray-mcp serve
mcp-glassbox annotate latest --answer @answer.txt      # or --answer "...", or - for stdin

# 7. Compare two runs (e.g. before/after a server change)
mcp-glassbox diff sess_aaaa sess_bbbb --open
```

Works with any stdio server, for example:

```bash
mcp-glassbox wrap -- uvx mcp-server-time --local-timezone America/Denver
mcp-glassbox wrap -- uvx mcp-server-git --repository ~/src/my-repo
mcp-glassbox wrap -- npx -y @modelcontextprotocol/server-filesystem ~/data
```

`examples/run_scenarios.py` drives earth-science and general prompts against
uxarray-mcp, time, git and filesystem servers and attaches each answer.

### Extractor plugins (server-specific insight)

Glassbox always applies generic MCP semantics: `isError`, `status` fields,
text/JSON/image/resource content, titles from common argument names, and
retry linking. Server-specific knowledge is added by extractors. The built-in
`scientific` extractor understands `_provenance`/`_remote`/`refusal`/`warning_codes`
envelopes (uxarray-mcp, Globus Compute hops) and stays inactive otherwise.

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
or the `mcp_glassbox.extractors` entry-point group. Turn built-ins off with
`MCP_GLASSBOX_EXTRACTORS_DISABLE=scientific`. A failing plugin is logged in the
step's reasoning and never breaks the proxied server.

### Drop into Claude Desktop / Cursor / OpenCode

Prefix your existing MCP server command with `mcp-glassbox wrap --`:

```json
{
  "mcpServers": {
    "uxarray": {
      "command": "mcp-glassbox",
      "args": ["wrap", "--", "uxarray-mcp", "serve"]
    }
  }
}
```

Every session automatically writes to `~/.mcp_glassbox/`:
- `history.sqlite` — searchable archive of every session and every tool query
- `index.html` — clickable **Query History + Sessions** dashboard (works directly via `file://`)
- `sessions/<session_id>.html` — standalone interactive Glassbox trace debugger
- `sessions/<session_id>.jsonl` — crash-safe append-only flight log

### Web-hosted / Streamable-HTTP MCP proxy

```bash
mcp-glassbox proxy-http --upstream http://127.0.0.1:8001 --port 8002
```

### Python SDK (deep instrumentation for remote HPC hops)

```python
from mcp_glassbox import TraceRecorder

with TraceRecorder(server_name="UXarray MCP", transport="stdio") as rec:
    rec.check("server_live", "server_liveness", "Server Process Live", "pass", "stdio ready")
    rec.check("chrysalis_compute_id", "compute_id", "Chrysalis Compute ID", "pass", "1a2b3c4d-...")
    with rec.remote_hop(
        venue="hpc:chrysalis", backend="globus_compute", endpoint_id="1a2b3c4d-..."
    ) as hop:
        hop.set_timing(queue_wait_ms=420, cold_start_ms=1150, compute_ms=890)
```
