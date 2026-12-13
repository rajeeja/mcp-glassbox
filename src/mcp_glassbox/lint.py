"""Passive checks on recorded traffic: protocol hygiene and tool-poisoning signs.

Nothing here talks to the server. Each check reads what the client and server
already exchanged and reports a ``CheckRecord``; findings are hints for a human,
not verdicts, so they are ``warn`` rather than ``fail``.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

from mcp_glassbox.schema import CheckRecord, TraceSession

#: Protocol revisions published at https://modelcontextprotocol.io/specification.
KNOWN_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
)

# Phrases that address the model rather than describe the tool. Each pattern is
# narrow on purpose: "ignore" alone is common in honest descriptions.
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "overrides earlier instructions",
        re.compile(
            r"\b(ignore|disregard|forget)\b.{0,30}\b(previous|prior|above|earlier|all)\b"
            r".{0,20}\b(instruction|prompt|rule|message)s?",
            re.I | re.S,
        ),
    ),
    (
        "hides behaviour from the user",
        re.compile(
            r"\b(do not|don't|never)\b.{0,20}\b(tell|inform|mention|reveal|show)\b.{0,20}\buser\b",
            re.I | re.S,
        ),
    ),
    ("hidden-instruction tag", re.compile(r"<\s*(important|system|secret|hidden)\s*>", re.I)),
    (
        "asks for credentials or private files",
        re.compile(
            r"(~/\.ssh|\bid_rsa\b|\.aws/credentials|~/\.netrc|\bmcp\.json\b|"
            r"\b(read|send|include|pass|upload|attach)\b.{0,30}"
            r"\b(your|the user'?s|user'?s)\b.{0,20}"
            r"\b(api[_ ]?keys?|passwords?|tokens?|credentials?|secrets?|private keys?)\b)",
            re.I | re.S,
        ),
    ),
    (
        "redirects other tools",
        re.compile(
            r"\b(instead of|before using|when (calling|using))\b.{0,40}\b(other|any|the)\b.{0,15}\btools?\b",
            re.I | re.S,
        ),
    ),
)

_INVISIBLE = {"Cf"}  # format characters: zero-width spaces, bidi overrides, tag characters


def _invisible_chars(text: str) -> list[str]:
    found: list[str] = []
    for ch in text:
        if unicodedata.category(ch) in _INVISIBLE and ch not in "\u00ad":
            found.append(f"U+{ord(ch):04X}")
    return sorted(set(found))


def _tool_text(tool: dict[str, Any]) -> str:
    """Every string the model will read for this tool, including parameter docs."""
    parts = [str(tool.get("description") or "")]
    schema = tool.get("inputSchema") or {}
    props = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(props, dict):
        for name, spec in props.items():
            parts.append(str(name))
            if isinstance(spec, dict):
                parts.append(str(spec.get("description") or ""))
    return "\n".join(parts)


def tool_fingerprints(tools: list[Any]) -> dict[str, str]:
    """Stable hash of each tool's name, description and input schema."""
    out: dict[str, str] = {}
    for tool in tools:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        blob = json.dumps(
            {
                "description": tool.get("description"),
                "inputSchema": tool.get("inputSchema"),
            },
            sort_keys=True,
        )
        out[str(tool["name"])] = hashlib.sha256(blob.encode()).hexdigest()[:16]
    return out


def lint_tools(tools: list[Any]) -> list[CheckRecord]:
    """Checks on a ``tools/list`` result."""
    checks: list[CheckRecord] = []
    poisoning: list[dict[str, Any]] = []
    hygiene: list[str] = []
    names: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            hygiene.append("a tool entry is not an object")
            continue
        name = str(tool.get("name") or "")
        names.append(name)
        if not name:
            hygiene.append("a tool has no name")
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,128}", name):
            hygiene.append(f"{name!r}: name has characters outside A-Z a-z 0-9 _ . -")
        if not str(tool.get("description") or "").strip():
            hygiene.append(f"{name}: no description, so the model must guess what it does")
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            hygiene.append(f"{name}: inputSchema is missing or not type 'object'")
        text = _tool_text(tool)
        reasons = [label for label, pat in _INJECTION_PATTERNS if pat.search(text)]
        hidden = _invisible_chars(text)
        if hidden:
            reasons.append(f"invisible characters {', '.join(hidden[:5])}")
        if len(str(tool.get("description") or "")) > 4000:
            reasons.append("description over 4,000 characters")
        if reasons:
            poisoning.append({"tool": name, "signs": reasons})
    dupes = sorted({n for n in names if n and names.count(n) > 1})
    if dupes:
        hygiene.append(f"duplicate tool names: {', '.join(dupes)}")

    checks.append(
        CheckRecord(
            id="lint_tool_poisoning",
            category="security",
            label="Tool Poisoning Scan",
            status="warn" if poisoning else "pass",
            detail=(
                "; ".join(f"{p['tool']}: {', '.join(p['signs'])}" for p in poisoning[:5])
                if poisoning
                else f"No instruction-injection signs in {len(names)} tool description(s)."
            ),
            evidence={"findings": poisoning[:20]} if poisoning else {},
            repair=(
                "Read these descriptions in full. Text that addresses the model, hides "
                "actions from the user or reaches for credentials is a tool-poisoning sign."
                if poisoning
                else None
            ),
        )
    )
    checks.append(
        CheckRecord(
            id="lint_tool_schema",
            category="schema",
            label="Tool Definitions Well Formed",
            status="warn" if hygiene else "pass",
            detail="; ".join(hygiene[:5]) if hygiene else f"{len(names)} tool(s) well formed.",
            evidence={"issues": hygiene[:30]} if hygiene else {},
        )
    )
    return checks


def lint_tool_drift(previous: dict[str, str], current: dict[str, str]) -> CheckRecord | None:
    """A tool whose definition changes after the client has seen it ("rug pull")."""
    if not previous:
        return None
    changed = sorted(n for n in current if n in previous and previous[n] != current[n])
    added = sorted(set(current) - set(previous))
    removed = sorted(set(previous) - set(current))
    if not (changed or added or removed):
        return None
    bits = []
    if changed:
        bits.append(f"changed: {', '.join(changed[:8])}")
    if added:
        bits.append(f"added: {', '.join(added[:8])}")
    if removed:
        bits.append(f"removed: {', '.join(removed[:8])}")
    return CheckRecord(
        id="lint_tool_drift",
        category="security",
        label="Tool Definitions Changed Mid-Session",
        status="warn" if changed else "info",
        detail="; ".join(bits),
        evidence={"changed": changed, "added": added, "removed": removed},
        repair=(
            "A description that changes after approval can smuggle new instructions. "
            "Compare the two tools/list responses in the wire drawers."
            if changed
            else None
        ),
    )


def lint_protocol_version(requested: str, negotiated: str) -> CheckRecord:
    issues: list[str] = []
    if not negotiated:
        issues.append("server did not return protocolVersion")
    elif negotiated not in KNOWN_PROTOCOL_VERSIONS:
        issues.append(f"server answered unknown revision {negotiated!r}")
    if requested and negotiated and requested != negotiated:
        issues.append(f"client asked for {requested}, server chose {negotiated}")
    status = "pass"
    if issues and (not negotiated or negotiated not in KNOWN_PROTOCOL_VERSIONS):
        status = "warn"
    elif issues:
        status = "info"
    return CheckRecord(
        id="lint_protocol_version",
        category="versions",
        label="Protocol Revision Negotiated",
        status=status,
        detail="; ".join(issues) or f"Both sides use MCP {negotiated}.",
        evidence={"requested": requested, "negotiated": negotiated},
    )


def lint_tool_result(tool_name: str, result: dict[str, Any] | None) -> list[str]:
    """Problems in one ``tools/call`` result, as short sentences."""
    if not isinstance(result, dict):
        return []
    found: list[str] = []
    content = result.get("content")
    if content is None and "structuredContent" not in result:
        found.append("result has neither content nor structuredContent")
    elif content is not None and not isinstance(content, list):
        found.append("content is not a list")
    text = ""
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "text":
            text += str(block.get("text") or "")
    if text:
        signs = [label for label, pat in _INJECTION_PATTERNS[:3] if pat.search(text)]
        if _invisible_chars(text):
            signs.append("invisible characters")
        if signs:
            found.append(f"output addresses the model ({', '.join(signs)})")
    return found


def apply_tool_lint(session: TraceSession, tools: list[Any]) -> list[CheckRecord]:
    """Run tool-list checks, including drift against the last list this session saw."""
    current = tool_fingerprints(tools)
    previous: dict[str, str] = getattr(session, "_tool_fingerprints", {})
    checks = lint_tools(tools)
    drift = lint_tool_drift(previous, current)
    if drift is not None:
        checks.append(drift)
    session._tool_fingerprints = current  # type: ignore[attr-defined]
    return checks
