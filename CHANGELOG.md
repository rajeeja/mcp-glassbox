# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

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
