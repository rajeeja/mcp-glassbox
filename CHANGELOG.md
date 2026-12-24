# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-24 — Merry Christmas 🎄

### Added
- `probe` command for both local stdio servers (`probe -- <cmd>`) and remote
  Streamable-HTTP endpoints (`probe --url <URL> [-H "Header: Value"]`): drives
  an MCP server with unknown methods, missing and wrong-typed arguments,
  notifications, and schema checks, and records protocol bugs, weak validation
  errors, and schema token-bloat warnings as findings in the session.
- Pure-stdlib **SARIF 2.1.0** export (`--sarif [-o results.sarif]`) on both
  `check` and `probe` for direct upload to GitHub Code Scanning.
- Passive context-window bloat check (`lint_schema_bloat`) flagging `tools/list`
  catalogs over 40 KB (~10,000 estimated prompt tokens) or 50+ tools, naming
  the largest tools.
- Upgraded security & tool-poisoning scanner covering 12 languages, private-key
  and credential harvesting (`~/.ssh`, `~/.aws/credentials`, PEM private keys),
  `initialize` server instructions, Base64-smuggled payloads, invisible Unicode,
  bidi overrides, mixed-script homoglyphs, and mid-session rug-pull drift.
- Built-in `mcp-glassbox demo security` scenario.
- Self-contained fake-repo showcase (`examples/showcase/`) demonstrating
  private-key theft detection, `check --fail-on warn` CI blocking, `probe`
  protocol bug fuzzing, before/after `diff`, offline `replay`, and redacted
  bundle export.
- Live interactive HTML report demos published via GitHub Pages (`docs/`) and
  screenshots + GitHub Actions CI gate documentation in `README.md`.
- `mcp-glassbox install antigravity` (alias `agy`) alongside `cursor`,
  `claude-desktop`, `vscode`, `opencode`, and `claude-code`, supporting user
  (`~/.gemini/config/mcp_config.json`) and project (`.agents/mcp_config.json`)
  configs and skipping remote `url` / `serverUrl` entries.
- PyPI package metadata (`[project.urls]` and trove classifiers).

### Changed
- Redesigned standalone HTML trace report UX with a top-level security scan
  dashboard, matched evidence snippets, and clearer step/wire inspection.
- Hardened GitHub Actions CI with concurrency cancellation and job timeouts.

### Fixed
- `wrap` no longer aborts with "Fatal Python error: _enter_buffered_busy" when the
  server exits while stdin is still open; the server's exit code is passed through.
- Fixed `server/discover` metadata extraction, HTTP proxy reverse-DNS binding
  delay, early `SIGTERM` signal finalization, and Windows `file://` trace URIs
  in `probe`.

## [0.1.0] - 2026-12-13

First release. See [RELEASE_NOTES.md](RELEASE_NOTES.md) for the background.

### Added
- `wrap` stdio proxy and `proxy-http` Streamable HTTP proxy with incremental SSE relay.
- `install` for Claude Desktop, Cursor, VS Code, OpenCode and Claude Code configs.
- Static HTML reports that refresh while a session is live, plus SQLite history,
  `list`, `history`, `ui`, `diff` and `annotate`.
- Passive checks for protocol revision, tool definitions, tool poisoning, mid-session
  tool drift and model-directed tool output.
- Per-session wire log with `replay`, `check` and `export-bundle --har`.
- `export-bundle` with `--redact`, `--redact-uuids` and `--otlp`.
- Extractor plugin API and a Python SDK for remote hops.
