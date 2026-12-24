# Contributing

Bug reports, new client `install` targets, extractor plugins, and fixes are welcome.

## Setup

```bash
git clone https://github.com/rajeeja/mcp-glassbox
cd mcp-glassbox
uv sync --extra dev
uv run pytest -q
```

Before opening a pull request, run the same checks as CI:

```bash
uv run ruff format --check src tests examples
uv run ruff check src tests examples
uv run mypy src
uv run pytest -q
```

You can also run the end-to-end fake-repo showcase (zero external dependencies)
and regenerate the live GitHub Pages demos in `docs/`:

```bash
python examples/showcase/run_showcase.py
```

## Ground rules

- **Zero runtime dependencies.** Core package code uses only the Python
  standard library; dev/test-only dependencies are fine.
- **Never break proxied traffic.** Forward bytes first (or register in-memory
  state only), run recording I/O after forwarding, and guard recording errors.
- **Never write secrets to disk.** If you record a new payload, header, or
  result field, add a test asserting secret values are scrubbed to `<redacted>`.
- **Keep core server-agnostic.** Domain- or server-specific logic belongs in an
  extractor under `src/mcp_glassbox/extractors/`, not in the core proxy.
- **Test every change.** Include a test that fails without your change.

## Reporting a bug

Attach a redacted bundle to make issues easy to reproduce:

```bash
mcp-glassbox export-bundle latest --redact --redact-uuids -o bug.json
```

Review the bundle before uploading; redaction covers secret-keyed values,
auth headers, home paths, and UUIDs, not arbitrary secrets in free text.
