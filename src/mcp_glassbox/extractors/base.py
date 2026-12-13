"""Extractor plugin interface.

An extractor turns a server-specific ``tools/call`` reply into Glassbox
mechanics: checks, venue/lane, status, headline values, reasoning lines.
The generic MCP core always runs; extractors add domain knowledge on top.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mcp_glassbox.schema import CheckRecord, TraceSession, TraceStep


@dataclass
class ToolCallContext:
    """Everything an extractor may inspect or enrich for one ``tools/call``."""

    session: TraceSession
    step: TraceStep
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    payload: dict[str, Any] | None
    text: str = ""
    compact: dict[str, Any] = field(default_factory=dict)
    repairs: list[str] = field(default_factory=list)

    def add_check(self, check: CheckRecord, *, preflight: bool = False) -> None:
        """Attach a check to the step and optionally promote it to session preflight."""
        self.step.checks.append(check)
        if preflight:
            upsert_preflight(self.session, check)


class Extractor:
    """Base class for Glassbox extractors. Subclass and override what you need."""

    name: str = "extractor"

    def matches(self, ctx: ToolCallContext) -> bool:
        """Return True when this extractor understands the reply."""
        return True

    def title(self, tool_name: str, arguments: dict[str, Any]) -> str | None:
        """Optionally return a better step title than the generic one."""
        return None

    def enrich(self, ctx: ToolCallContext) -> None:
        """Mutate ``ctx.step`` / ``ctx.session`` / ``ctx.compact`` with extracted mechanics."""


def upsert_preflight(session: TraceSession, check: CheckRecord) -> None:
    for idx, existing in enumerate(session.preflight_checks):
        if existing.id == check.id:
            session.preflight_checks[idx] = check
            return
    session.preflight_checks.append(check)
