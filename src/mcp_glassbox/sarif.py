"""SARIF 2.1.0 export for ``check`` and ``probe`` findings.

Produces standard Static Analysis Results Interchange Format (SARIF 2.1.0) JSON
suitable for GitHub Code Scanning (``github/codeql-action/upload-sarif``) and
other CI security dashboards—using only the Python standard library.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from mcp_glassbox import __version__
from mcp_glassbox.schema import TraceSession, load_session_jsonl

if TYPE_CHECKING:
    from mcp_glassbox.probe import ProbeReport

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_VERSION = "2.1.0"
TOOL_URI = "https://github.com/rajeeja/mcp-glassbox"

_PROBE_LEVEL = {"bug": "error", "weak": "warning", "note": "note"}
_CHECK_LEVEL = {"fail": "error", "warn": "warning", "info": "note"}
_STEP_LEVEL = {"error": "error", "warning": "warning", "refusal": "warning"}
_SEVERITY_RANK = {"error": 2, "warn": 1}


def _artifact_uri(path: str | None, fallback: str) -> str:
    if not path:
        return fallback
    p = Path(path)
    return p.name if p.is_absolute() else str(p).replace("\\", "/")


def _make_rule(
    rule_id: str,
    title: str,
    *,
    level: str,
    tags: list[str],
    help_text: str | None = None,
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": rule_id,
        "name": rule_id,
        "shortDescription": {"text": title},
        "defaultConfiguration": {"level": level},
        "properties": {"tags": tags},
    }
    if help_text:
        rule["help"] = {"text": help_text}
    return rule


def _make_result(
    rule_id: str,
    level: str,
    message: str,
    *,
    artifact_uri: str,
    logical_name: str | None = None,
    logical_kind: str = "tool",
) -> dict[str, Any]:
    loc: dict[str, Any] = {
        "physicalLocation": {
            "artifactLocation": {"uri": artifact_uri},
            "region": {"startLine": 1},
        }
    }
    if logical_name:
        loc["logicalLocations"] = [{"name": logical_name, "kind": logical_kind}]
    return {
        "ruleId": rule_id,
        "level": level,
        "message": {"text": message},
        "locations": [loc],
    }


def _wrap_sarif(
    rules: dict[str, dict[str, Any]],
    results: list[dict[str, Any]],
    *,
    invocation_ok: bool,
) -> dict[str, Any]:
    return {
        "$schema": SARIF_SCHEMA,
        "version": SARIF_VERSION,
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "mcp-glassbox",
                        "version": __version__,
                        "informationUri": TOOL_URI,
                        "rules": list(rules.values()),
                    }
                },
                "results": results,
                "invocations": [{"executionSuccessful": invocation_ok}],
            }
        ],
    }


def session_check_to_sarif(
    session: TraceSession,
    *,
    fail_on: str = "error",
    source_path: str | None = None,
) -> dict[str, Any]:
    """Convert ``mcp-glassbox check`` findings on a ``TraceSession`` to SARIF 2.1.0."""
    threshold = _SEVERITY_RANK.get(fail_on, 2)
    artifact = _artifact_uri(source_path, f"{session.session_id}.jsonl")
    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for chk in session.preflight_checks:
        if chk.status == "fail":
            rank, level = 2, "error"
        elif chk.status == "warn":
            rank, level = 1, "warning"
        else:
            continue
        if rank < threshold:
            continue
        rule_id = f"glassbox/{chk.id}"
        tags = ["mcp", chk.category]
        if chk.category == "security" or "poison" in chk.id or "drift" in chk.id:
            if "security" not in tags:
                tags.append("security")
        rules.setdefault(
            rule_id,
            _make_rule(rule_id, chk.label or chk.id, level=level, tags=tags, help_text=chk.repair),
        )
        results.append(
            _make_result(
                rule_id,
                level,
                f"{chk.label}: {chk.detail}",
                artifact_uri=artifact,
                logical_name=session.server_name,
                logical_kind="server",
            )
        )

    for step in session.steps:
        if step.status == "error":
            rank, level = 2, "error"
        elif step.status in ("warning", "refusal"):
            rank, level = 1, "warning"
        else:
            continue
        if rank < threshold:
            continue
        rule_id = f"glassbox/step_{step.status}"
        rules.setdefault(
            rule_id,
            _make_rule(
                rule_id,
                f"MCP step {step.status}",
                level=level,
                tags=["mcp", "runtime"],
            ),
        )
        detail = step.error or step.summary or step.title
        results.append(
            _make_result(
                rule_id,
                level,
                f"Step {step.seq} ({step.title}): {detail}",
                artifact_uri=artifact,
                logical_name=step.tool_name or step.method or step.title,
                logical_kind="tool" if step.tool_name else "rpc",
            )
        )

    return _wrap_sarif(rules, results, invocation_ok=True)


def probe_report_to_sarif(report: ProbeReport) -> dict[str, Any]:
    """Convert a ``ProbeReport`` (plus passive security/schema warnings) to SARIF 2.1.0."""
    artifact = _artifact_uri(
        report.session_html or report.session_jsonl,
        "mcp-glassbox-probe.json",
    )
    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for f in report.findings:
        level = _PROBE_LEVEL.get(f.severity, "note")
        rule_id = f"glassbox/probe/{f.id}"
        seen_ids.add(f.id)
        tags = ["mcp", "protocol", "probe"]
        if "schema" in f.id or "bloat" in f.id:
            tags.append("schema")
        rules.setdefault(rule_id, _make_rule(rule_id, f.title, level=level, tags=tags))
        prefix = f"[{f.tool}] " if f.tool else ""
        results.append(
            _make_result(
                rule_id,
                level,
                f"{prefix}{f.title}: {f.detail}",
                artifact_uri=artifact,
                logical_name=f.tool or str(report.server.get("name") or "mcp-server"),
                logical_kind="tool" if f.tool else "server",
            )
        )

    # Also surface passive security/hygiene warnings recorded during the probe session.
    if report.session_jsonl and Path(report.session_jsonl).is_file():
        session = load_session_jsonl(Path(report.session_jsonl))
        for chk in session.preflight_checks:
            if chk.id.startswith("probe_") or chk.status not in ("fail", "warn"):
                continue
            level = _CHECK_LEVEL.get(chk.status, "warning")
            rule_id = f"glassbox/{chk.id}"
            tags = ["mcp", chk.category]
            if chk.category == "security" and "security" not in tags:
                tags.append("security")
            rules.setdefault(
                rule_id,
                _make_rule(
                    rule_id,
                    chk.label or chk.id,
                    level=level,
                    tags=tags,
                    help_text=chk.repair,
                ),
            )
            results.append(
                _make_result(
                    rule_id,
                    level,
                    f"{chk.label}: {chk.detail}",
                    artifact_uri=artifact,
                    logical_name=session.server_name,
                    logical_kind="server",
                )
            )

    return _wrap_sarif(rules, results, invocation_ok=True)
