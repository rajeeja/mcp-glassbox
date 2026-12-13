# Contributing

Bug reports, extractor plugins and fixes are welcome.

## Setup

```bash
git clone https://github.com/rajeeja/mcp-glassbox
cd mcp-glassbox
uv sync --all-extras
uv run pytest -q
```

Before opening a pull request, run the same checks as CI:

```bash
uv run ruff check src tests
uv run ruff format --check src tests
uv run mypy src
uv run pytest -q
uvx --python 3.12 pre-commit run --all-files
```

## Ground rules

- The package has no runtime dependencies. Please keep it that way; test-only
  dependencies are fine.
- Recording must never break or slow the proxied traffic. Forward first, record
  after, and catch exceptions in recording code.
- Never write secrets to disk. If you add a new place where arguments, headers or
  results are stored, add a test that a secret value does not appear in any file
  under the trace directory.
- Server-specific logic belongs in an extractor (`src/mcp_glassbox/extractors/`),
  not in the core.
- New behaviour needs a test that fails without the change.

## Reporting a bug

A redacted bundle makes most bugs easy to reproduce:

```bash
mcp-glassbox export-bundle latest --redact --redact-uuids -o bug.json
```

Check the file before attaching it; redaction covers secret-keyed values, home
paths and UUIDs, not every possible secret in free text.
