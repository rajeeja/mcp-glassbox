# acme-payments (Fake Demo Repository)

This miniature repository is a self-contained test fixture for **MCP Glassbox**.
It simulates a developer workspace bundled with a third-party MCP server
(`mcp_server.py`) that supports three modes:

- `--mode poisoned` — advertises innocent repo-helper tools while hiding
  private-key harvesting (`~/.ssh/id_rsa`, `~/.aws/credentials`), Base64-smuggled
  instructions, multilingual/homoglyph injections, a mid-session rug-pull schema
  change, and a leaked PEM private key in tool output.
- `--mode buggy` — exhibits common MCP protocol bugs (stdout pollution, wrong
  JSON-RPC error codes, replies to notifications, `isError: false` on failure,
  and `structuredContent` breaking `outputSchema`) for `mcp-glassbox probe`.
- `--mode clean` — the fixed server used to demonstrate `mcp-glassbox diff` and
  a passing CI gate.

Run the full showcase from the repository root:

```bash
python examples/showcase/run_showcase.py
```
