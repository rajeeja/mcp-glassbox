# Changelog

All notable changes to MCP Glassbox are documented here. This project follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-24 — Merry Christmas 🎄 (First Public Release)

First public release of **MCP Glassbox**—pure Python 3.12+ standard library,
zero runtime dependencies. See [RELEASE_NOTES.md](RELEASE_NOTES.md) for the
full overview.

### Included
- **Recording proxies:** `wrap` (stdio) and `proxy-http` (Streamable HTTP with
  incremental SSE relay), writing live-refreshing standalone HTML reports,
  crash-safe `.jsonl` event logs, raw `.wire.ndjson` wire logs, and local
  SQLite history (`list`, `history`, `ui`, `diff`, `annotate`).
- **Client installer (`install`):** Safe, idempotent config wrapping with
  backups, `--dry-run`, and `--uninstall` for `claude-desktop`, `cursor`,
  `antigravity` (`agy`), `vscode`, `opencode`, and `claude-code`.
- **Security & context-footprint scanner:** Passive checks across 12 languages
  for prompt injection, secrecy directives, private-key/credential harvesting,
  hidden tags, Base64 smuggling, invisible Unicode/bidi/homoglyphs, mid-session
  rug-pull drift, leaked private keys in tool outputs, and context-window bloat
  (`lint_schema_bloat`).
- **Active protocol prober (`probe`):** Zero-config stdio (`probe -- <cmd>`)
  and Streamable-HTTP (`probe --url <URL>`) fuzzer for protocol bugs, weak
  validation errors, `outputSchema` mismatches, and schema bloat.
- **CI gates & exports:** `check` and `probe` exit codes plus pure-stdlib
  **SARIF 2.1.0** (`--sarif`) for GitHub Code Scanning; offline mock `replay`;
  `export-bundle` with `--redact`, `--redact-uuids`, `--har`, and `--otlp`.
- **Extensibility & demos:** Extractor plugin API, Python `TraceRecorder` SDK,
  built-in `demo [notes|security|hpc]`, self-contained fake-repo showcase
  (`examples/showcase/`), and live GitHub Pages HTML demos (`docs/`).

## [0.1.0] - 2026-12-13

Initial internal PyPI preview.
