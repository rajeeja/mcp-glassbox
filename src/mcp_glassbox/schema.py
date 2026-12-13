"""Canonical data model for MCP traceability sessions, checks, and remote hops."""

from __future__ import annotations

import copy
import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|token|secret|password|authorization|bearer|credential)",
    re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HOME_PATH_RE = re.compile(
    r"(/Users/[^/\s\"']+|/home/[^/\s\"']+|\b[A-Za-z]:(?:\\\\|\\|/)Users(?:\\\\|\\|/)[^\\/\s\"']+)"
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@dataclass
class CheckRecord:
    """One verifiable preflight, environment, endpoint, routing, or guardrail check."""

    id: str
    category: str  # server_liveness | versions | endpoint | compute_id | routing | precondition | schema | transport | custom
    label: str
    status: str  # pass | warn | fail | info
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
    repair: str | None = None
    timestamp: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CheckRecord":
        return cls(
            id=str(data.get("id", "")),
            category=str(data.get("category", "custom")),
            label=str(data.get("label", "")),
            status=str(data.get("status", "info")),
            detail=str(data.get("detail", "")),
            evidence=dict(data.get("evidence") or {}),
            repair=data.get("repair"),
            timestamp=str(data.get("timestamp", utc_now_iso())),
        )


@dataclass
class TimingBreakdown:
    """Where wall-clock time went across local dispatch and remote execution."""

    total_ms: float = 0.0
    dispatch_ms: float | None = None
    queue_wait_ms: float | None = None
    cold_start_ms: float | None = None
    compute_ms: float | None = None
    serialization_ms: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "TimingBreakdown":
        if not data:
            return cls()
        return cls(
            total_ms=float(data.get("total_ms", 0.0)),
            dispatch_ms=data.get("dispatch_ms"),
            queue_wait_ms=data.get("queue_wait_ms"),
            cold_start_ms=data.get("cold_start_ms"),
            compute_ms=data.get("compute_ms"),
            serialization_ms=data.get("serialization_ms"),
        )


@dataclass
class TraceStep:
    """One recorded step in an MCP interaction flow."""

    step_id: str
    seq: int
    phase: str  # preflight | handshake | discovery | execution | remote_hop | response
    kind: str  # process | rpc_request | tool_call | remote_hop | check | notification
    lane: str  # client | server | preflight | remote
    title: str
    summary: str = ""
    started_at: str = field(default_factory=utc_now_iso)
    ended_at: str | None = None
    duration_ms: float = 0.0
    timing: TimingBreakdown = field(default_factory=TimingBreakdown)
    status: str = "ok"  # ok | warning | refusal | error | running | info
    method: str | None = None
    tool_name: str | None = None
    request_id: str | None = None
    parent_id: str | None = None
    caused_by_step_id: str | None = None
    venue: str = "local"
    arguments: dict[str, Any] = field(default_factory=dict)
    checks: list[CheckRecord] = field(default_factory=list)
    warning_codes: list[str] = field(default_factory=list)
    outcome: str | None = None
    refusal: dict[str, Any] | None = None
    provenance: dict[str, Any] | None = None
    remote_meta: dict[str, Any] = field(default_factory=dict)
    routing: dict[str, Any] = field(default_factory=dict)
    llm_decision: dict[str, Any] = field(default_factory=dict)
    reasoning: list[str] = field(default_factory=list)
    result_summary: dict[str, Any] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    raw_result_excerpt: Any = None
    wire_request: dict[str, Any] | None = None
    wire_response: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["timing"] = self.timing.to_dict()
        out["checks"] = [c.to_dict() for c in self.checks]
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TraceStep":
        return cls(
            step_id=str(data.get("step_id", new_id("step"))),
            seq=int(data.get("seq", 0)),
            phase=str(data.get("phase", "execution")),
            kind=str(data.get("kind", "tool_call")),
            lane=str(data.get("lane", "server")),
            title=str(data.get("title", "")),
            summary=str(data.get("summary", "")),
            started_at=str(data.get("started_at", utc_now_iso())),
            ended_at=data.get("ended_at"),
            duration_ms=float(data.get("duration_ms", 0.0)),
            timing=TimingBreakdown.from_dict(data.get("timing")),
            status=str(data.get("status", "ok")),
            method=data.get("method"),
            tool_name=data.get("tool_name"),
            request_id=data.get("request_id"),
            parent_id=data.get("parent_id"),
            caused_by_step_id=data.get("caused_by_step_id"),
            venue=str(data.get("venue", "local")),
            arguments=dict(data.get("arguments") or {}),
            checks=[CheckRecord.from_dict(c) for c in (data.get("checks") or [])],
            warning_codes=list(data.get("warning_codes") or []),
            outcome=data.get("outcome"),
            refusal=data.get("refusal"),
            provenance=data.get("provenance"),
            remote_meta=dict(data.get("remote_meta") or {}),
            routing=dict(data.get("routing") or {}),
            llm_decision=dict(data.get("llm_decision") or {}),
            reasoning=list(data.get("reasoning") or []),
            result_summary=dict(data.get("result_summary") or {}),
            artifacts=list(data.get("artifacts") or []),
            raw_result_excerpt=data.get("raw_result_excerpt"),
            wire_request=data.get("wire_request"),
            wire_response=data.get("wire_response"),
            error=data.get("error"),
        )


@dataclass
class TraceSession:
    """Complete record of one MCP session from startup/handshake through final result."""

    session_id: str = field(default_factory=lambda: new_id("sess"))
    schema_version: str = SCHEMA_VERSION
    created_at: str = field(default_factory=utc_now_iso)
    ended_at: str | None = None
    transport: str = "stdio"  # stdio | http | in_process
    command: list[str] = field(default_factory=list)
    server_name: str = "MCP Server"
    server_version: str = ""
    protocol_version: str = ""
    client_name: str = ""
    client_version: str = ""
    user_prompt: str = ""
    final_answer: str = ""
    instructions_preview: str = ""
    available_tools: list[str] = field(default_factory=list)
    tool_catalog: list[dict[str, Any]] = field(default_factory=list)
    environment: dict[str, Any] = field(default_factory=dict)
    preflight_checks: list[CheckRecord] = field(default_factory=list)
    steps: list[TraceStep] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    def recompute_summary(self) -> dict[str, Any]:
        all_checks = list(self.preflight_checks)
        for step in self.steps:
            all_checks.extend(step.checks)
        tool_steps = [s for s in self.steps if s.kind == "tool_call"]
        remote_steps = [s for s in self.steps if s.venue != "local" or s.kind == "remote_hop"]
        refusals = [s for s in self.steps if s.status == "refusal" or s.outcome == "input_required"]
        errors = [s for s in self.steps if s.status == "error"]
        warnings = [s for s in self.steps if s.status == "warning" or bool(s.warning_codes)]
        total_ms = sum(s.duration_ms for s in self.steps if s.parent_id is None)
        venues = sorted({s.venue for s in self.steps if s.venue})
        self.summary = {
            "total_steps": len(self.steps),
            "tool_calls": len(tool_steps),
            "remote_hops": len(remote_steps),
            "refusals": len(refusals),
            "warnings": len(warnings),
            "errors": len(errors),
            "checks_passed": sum(1 for c in all_checks if c.status == "pass"),
            "checks_warned": sum(1 for c in all_checks if c.status == "warn"),
            "checks_failed": sum(1 for c in all_checks if c.status == "fail"),
            "total_duration_ms": round(total_ms, 2),
            "venues": venues,
        }
        return self.summary

    def meta_dict(self) -> dict[str, Any]:
        """Everything except checks, steps and the derived summary."""
        return {
            k: v
            for k, v in self.to_dict(include_records=False).items()
            if k not in ("preflight_checks", "steps", "summary")
        }

    def to_dict(self, *, include_records: bool = True) -> dict[str, Any]:
        if include_records:
            self.recompute_summary()
        return {
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "ended_at": self.ended_at,
            "transport": self.transport,
            "command": list(self.command),
            "server_name": self.server_name,
            "server_version": self.server_version,
            "protocol_version": self.protocol_version,
            "client_name": self.client_name,
            "client_version": self.client_version,
            "user_prompt": self.user_prompt,
            "final_answer": self.final_answer,
            "instructions_preview": self.instructions_preview,
            "available_tools": list(self.available_tools),
            "tool_catalog": list(self.tool_catalog),
            "environment": dict(self.environment),
            "preflight_checks": (
                [c.to_dict() for c in self.preflight_checks] if include_records else []
            ),
            "steps": [s.to_dict() for s in self.steps] if include_records else [],
            "summary": dict(self.summary),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TraceSession":
        sess = cls(
            session_id=str(data.get("session_id", new_id("sess"))),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            created_at=str(data.get("created_at", utc_now_iso())),
            ended_at=data.get("ended_at"),
            transport=str(data.get("transport", "stdio")),
            command=list(data.get("command") or []),
            server_name=str(data.get("server_name", "MCP Server")),
            server_version=str(data.get("server_version", "")),
            protocol_version=str(data.get("protocol_version", "")),
            client_name=str(data.get("client_name", "")),
            client_version=str(data.get("client_version", "")),
            user_prompt=str(data.get("user_prompt", "")),
            final_answer=str(data.get("final_answer", "")),
            instructions_preview=str(data.get("instructions_preview", "")),
            available_tools=list(data.get("available_tools") or []),
            tool_catalog=list(data.get("tool_catalog") or []),
            environment=dict(data.get("environment") or {}),
            preflight_checks=[
                CheckRecord.from_dict(c) for c in (data.get("preflight_checks") or [])
            ],
            steps=[TraceStep.from_dict(s) for s in (data.get("steps") or [])],
            summary=dict(data.get("summary") or {}),
        )
        sess.recompute_summary()
        return sess

    def to_otlp(self) -> dict[str, Any]:
        """Export session steps as an OpenTelemetry OTLP/JSON ResourceSpans payload."""
        trace_id = uuid.uuid5(uuid.NAMESPACE_DNS, self.session_id).hex
        spans = []
        for step in self.steps:
            span_id = uuid.uuid5(uuid.NAMESPACE_DNS, step.step_id).hex[:16]
            parent_span_id = (
                uuid.uuid5(uuid.NAMESPACE_DNS, step.parent_id).hex[:16] if step.parent_id else ""
            )
            attrs = [
                {"key": "mcp.step.kind", "value": {"stringValue": step.kind}},
                {"key": "mcp.step.phase", "value": {"stringValue": step.phase}},
                {"key": "mcp.step.lane", "value": {"stringValue": step.lane}},
                {"key": "mcp.venue", "value": {"stringValue": step.venue}},
                {"key": "mcp.status", "value": {"stringValue": step.status}},
            ]
            if step.tool_name:
                attrs.append({"key": "mcp.tool.name", "value": {"stringValue": step.tool_name}})
            if step.outcome:
                attrs.append({"key": "mcp.outcome", "value": {"stringValue": step.outcome}})
            spans.append(
                {
                    "traceId": trace_id,
                    "spanId": span_id,
                    "parentSpanId": parent_span_id,
                    "name": step.title,
                    "durationMs": step.duration_ms,
                    "attributes": attrs,
                }
            )
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": self.server_name}},
                            {
                                "key": "service.version",
                                "value": {"stringValue": self.server_version},
                            },
                            {"key": "mcp.transport", "value": {"stringValue": self.transport}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "mcp-glassbox", "version": SCHEMA_VERSION},
                            "spans": spans,
                        }
                    ],
                }
            ]
        }


def summarize_payload(
    value: Any,
    *,
    max_depth: int = 4,
    max_list: int = 8,
    max_str: int = 240,
) -> Any:
    """Keep mechanics readable: cap long strings, big lists, and base64 images."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > max_str:
            return f"{value[:max_str]}… ({len(value)} chars)"
        return value
    if max_depth <= 0:
        if isinstance(value, dict):
            return f"<dict keys={len(value)}>"
        if isinstance(value, list):
            return f"<list len={len(value)}>"
        return str(value)[:max_str]
    if isinstance(value, list):
        items = [
            summarize_payload(v, max_depth=max_depth - 1, max_list=max_list, max_str=max_str)
            for v in value[:max_list]
        ]
        if len(value) > max_list:
            items.append(f"… (+{len(value) - max_list} more items)")
        return items
    if isinstance(value, dict):
        # Detect inline base64 image blocks in MCP tool results
        if value.get("type") == "image" and isinstance(value.get("data"), str):
            return {
                "type": "image",
                "mimeType": value.get("mimeType", "image/png"),
                "base64_chars": len(value["data"]),
            }
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 30:
                out["__truncated_keys__"] = len(value) - 30
                break
            key_s = str(k)
            if _SECRET_KEY_RE.search(key_s):
                out[key_s] = "<redacted>"
            else:
                out[key_s] = summarize_payload(
                    v, max_depth=max_depth - 1, max_list=max_list, max_str=max_str
                )
        return out
    return str(value)[:max_str]


def _redact_value(value: Any, *, redact_uuids: bool = False) -> Any:
    if isinstance(value, str):
        out = _HOME_PATH_RE.sub("<HOME>", value)
        if redact_uuids:
            out = _UUID_RE.sub("<UUID>", out)
        return out
    if isinstance(value, list):
        return [_redact_value(v, redact_uuids=redact_uuids) for v in value]
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for k, v in value.items():
            if _SECRET_KEY_RE.search(str(k)):
                redacted[k] = "<REDACTED>"
            else:
                redacted[k] = _redact_value(v, redact_uuids=redact_uuids)
        return redacted
    return value


def redact_session(session: TraceSession, *, redact_uuids: bool = False) -> dict[str, Any]:
    """Return a JSON-safe copy of ``session`` safe to attach to a public GitHub issue."""
    raw = copy.deepcopy(session.to_dict())
    raw["redacted"] = True
    return _redact_value(raw, redact_uuids=redact_uuids)


def save_session_jsonl(session: TraceSession, path: Path) -> None:
    """Write a complete session snapshot as JSONL (meta + checks + steps)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "event": "session_meta",
                "data": {
                    k: v
                    for k, v in session.to_dict().items()
                    if k not in ("preflight_checks", "steps")
                },
            },
            sort_keys=True,
        )
    ]
    for check in session.preflight_checks:
        lines.append(json.dumps({"event": "preflight_check", "data": check.to_dict()}))
    for step in session.steps:
        lines.append(json.dumps({"event": "step", "data": step.to_dict()}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_session_jsonl(path: Path) -> TraceSession:
    """Reconstruct a ``TraceSession`` from an append-only JSONL flight log."""
    meta: dict[str, Any] = {}
    checks_by_id: dict[str, CheckRecord] = {}
    steps_by_id: dict[str, TraceStep] = {}
    step_order: list[str] = []

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        rec = json.loads(line)
        kind = rec.get("event")
        data = rec.get("data") or {}
        if kind == "session_meta":
            meta.update(data)
        elif kind == "preflight_check":
            chk = CheckRecord.from_dict(data)
            checks_by_id[chk.id] = chk
        elif kind == "step":
            step = TraceStep.from_dict(data)
            if step.step_id not in steps_by_id:
                step_order.append(step.step_id)
            steps_by_id[step.step_id] = step

    meta["preflight_checks"] = [c.to_dict() for c in checks_by_id.values()]
    meta["steps"] = [steps_by_id[sid].to_dict() for sid in step_order]
    return TraceSession.from_dict(meta)


def default_home_dir() -> Path:
    configured = (
        os.environ.get("MCP_GLASSBOX_DIR", "").strip()
        or os.environ.get("MCP_TRACE_DIR", "").strip()
    )
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".mcp_glassbox"
