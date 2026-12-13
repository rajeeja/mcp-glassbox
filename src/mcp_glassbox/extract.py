"""Automatic mechanics extraction from MCP JSON-RPC traffic and tool envelopes.

The generic core understands any MCP server: ``initialize``, ``tools/list`` and
``tools/call`` (``isError``, text/JSON/``structuredContent``, images, resource
links). Server-specific knowledge such as the scientific/HPC envelope lives in
pluggable extractors (:mod:`mcp_glassbox.extractors`).
"""

from __future__ import annotations

import json
import re
from typing import Any

from mcp_glassbox.extractors import ToolCallContext, active_extractors
from mcp_glassbox.extractors.base import upsert_preflight as _upsert_preflight
from mcp_glassbox.lint import apply_tool_lint, lint_protocol_version, lint_tool_result
from mcp_glassbox.schema import (
    _SECRET_KEY_RE,
    CheckRecord,
    TraceSession,
    TraceStep,
    summarize_payload,
)
from mcp_glassbox.textutil import clean_error_message, short_name


def _try_parse_json_text(result: Any) -> dict[str, Any] | None:
    """Extract structured JSON from an MCP ``tools/call`` result."""
    if not isinstance(result, dict):
        return None
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content")
    if isinstance(content, list):
        # Scan from the end first (plot tools return [image, json_text])
        for block in reversed(content):
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str) and text.strip().startswith("{"):
                    try:
                        parsed = json.loads(text)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        continue
    return None


def extract_initialize(
    session: TraceSession,
    step: TraceStep,
    params: dict[str, Any] | None,
    result: dict[str, Any] | None,
    error: dict[str, Any] | None,
) -> None:
    """Populate server liveness, protocol version, and identity checks from ``initialize``."""
    client_info = (params or {}).get("clientInfo") or {}
    if client_info:
        session.client_name = str(client_info.get("name", ""))
        session.client_version = str(client_info.get("version", ""))

    if error is not None or not isinstance(result, dict):
        step.status = "error"
        step.error = json.dumps(error) if error else "initialize returned empty result"
        chk = CheckRecord(
            id="server_live",
            category="server_liveness",
            label="MCP Server Live & Handshake",
            status="fail",
            detail=step.error,
        )
        step.checks.append(chk)
        _upsert_preflight(session, chk)
        return

    server_info = result.get("serverInfo") or {}
    session.server_name = str(server_info.get("name") or session.server_name)
    session.server_version = str(server_info.get("version") or "")
    session.protocol_version = str(result.get("protocolVersion") or "")
    instructions = str(result.get("instructions") or "")
    if instructions:
        session.instructions_preview = instructions[:260] + ("…" if len(instructions) > 260 else "")

    caps = sorted((result.get("capabilities") or {}).keys())
    step.summary = (
        f"Connected to {session.server_name} {session.server_version or '(unversioned)'} "
        f"(MCP {session.protocol_version or 'unknown'}; capabilities: {', '.join(caps) or 'none'})"
    )
    step.reasoning.append(
        f"Client {session.client_name or 'unknown'} {session.client_version} completed MCP "
        f"handshake with {session.server_name} in {step.duration_ms:.1f} ms."
    )
    step.result_summary = {
        "server": f"{session.server_name} {session.server_version}".strip(),
        "protocol_version": session.protocol_version,
        "capabilities": caps,
        "has_instructions": bool(instructions),
    }

    live_chk = CheckRecord(
        id="server_live",
        category="server_liveness",
        label="MCP Server Live",
        status="pass",
        detail=f"{session.server_name} responded to initialize in {step.duration_ms:.1f} ms",
        evidence={
            "transport": session.transport,
            "protocol_version": session.protocol_version,
            "capabilities": caps,
        },
    )
    ver_chk = CheckRecord(
        id="server_version",
        category="versions",
        label="Server & Protocol Versions",
        status="pass" if session.server_version else "warn",
        detail=(
            f"server={session.server_version or 'missing'}, "
            f"protocol={session.protocol_version or 'unknown'}"
        ),
        evidence={
            "server_name": session.server_name,
            "server_version": session.server_version,
            "protocol_version": session.protocol_version,
            "client_name": session.client_name,
            "client_version": session.client_version,
        },
    )
    proto_chk = lint_protocol_version(
        str((params or {}).get("protocolVersion") or ""), session.protocol_version
    )
    step.checks.extend([live_chk, ver_chk, proto_chk])
    for chk in (live_chk, ver_chk, proto_chk):
        _upsert_preflight(session, chk)


def extract_tools_list(
    session: TraceSession,
    step: TraceStep,
    result: dict[str, Any] | None,
) -> None:
    """Capture tool catalog size, schema byte footprint, and read-only annotations."""
    tools = (result or {}).get("tools") or []
    names = [str(t.get("name", "")) for t in tools if isinstance(t, dict)]
    session.available_tools = names
    catalog: list[dict[str, Any]] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        schema = t.get("inputSchema") or t.get("input_schema") or {}
        props = schema.get("properties") if isinstance(schema, dict) else {}
        req = schema.get("required") if isinstance(schema, dict) else []
        raw_ann = t.get("annotations")
        ann: dict[str, Any] = raw_ann if isinstance(raw_ann, dict) else {}
        desc = str(t.get("description") or "").strip()
        catalog.append(
            {
                "name": str(t.get("name", "")),
                "description": desc[:160] + ("…" if len(desc) > 160 else ""),
                "required_params": list(req) if isinstance(req, list) else [],
                "params": sorted(props.keys()) if isinstance(props, dict) else [],
                "read_only": ann.get("readOnlyHint"),
                "open_world": ann.get("openWorldHint"),
            }
        )
    session.tool_catalog = catalog
    for chk in apply_tool_lint(session, tools if isinstance(tools, list) else []):
        step.checks.append(chk)
        _upsert_preflight(session, chk)
        if chk.status == "warn" and step.status == "ok":
            step.status = "warning"
            step.reasoning.append(f"{chk.label}: {chk.detail}")
    schema_bytes = len(json.dumps(tools).encode("utf-8"))
    step.summary = f"Discovered {len(names)} tools ({schema_bytes:,} bytes of JSON Schema)"
    step.llm_decision = {
        "actor": "client",
        "summary": f"Client loaded {len(names)} tool definitions (~{schema_bytes // 4:,} tokens) into LLM context.",
        "available_tools_count": len(names),
    }
    step.reasoning.append(
        f"Client fetched tool catalog ({len(names)} tools, ~{schema_bytes // 4:,} schema tokens)."
    )
    step.result_summary = {
        "tool_count": len(names),
        "schema_bytes": schema_bytes,
        "tools": names,
    }
    chk = CheckRecord(
        id="tools_discovered",
        category="schema",
        label="Tool Discovery & Schema Footprint",
        status="pass" if names else "warn",
        detail=f"{len(names)} tools advertised ({schema_bytes:,} bytes)",
        evidence={"tool_count": len(names), "schema_bytes": schema_bytes, "tools": names},
    )
    step.checks.append(chk)
    _upsert_preflight(session, chk)


_TITLE_KEYS = (
    "statistic",
    "operation",
    "action",
    "shape",
    "kind",
    "method",
    "format",
    "topic",
    "timezone",
    "query",
)
_SUBJECT_KEYS = (
    "variable_name",
    "path",
    "grid_path",
    "repo_path",
    "file",
    "directory",
    "url",
    "endpoint",
    "output_path",
    "source_timezone",
)


def _smart_tool_title(tool_name: str, arguments: dict[str, Any]) -> str:
    """Build a scannable title like ``compute(area, tas)`` or ``read_file(README.md)``."""
    for ext in active_extractors():
        custom = ext.title(tool_name, arguments)
        if custom:
            return custom
    bits: list[str] = []
    for k in _TITLE_KEYS:
        v = arguments.get(k)
        if isinstance(v, str) and v:
            bits.append(short_name(v))
            break
    subject = _repo_subject(arguments)
    if subject:
        bits.append(subject)
    else:
        for k in _SUBJECT_KEYS:
            v = arguments.get(k)
            if isinstance(v, str) and v:
                bits.append(short_name(v))
                break
    if not bits:
        for v in arguments.values():
            if isinstance(v, str) and v and len(v) <= 40 and v != "<redacted>":
                bits.append(short_name(v))
                break
    if not bits:
        scalars = [f"{k}={v}" for k, v in arguments.items() if isinstance(v, (int, float, bool))]
        bits.extend(scalars[:3])
    return f"{tool_name}({', '.join(bits)})"


_NUMBER_KEYS = ("issue_number", "pull_number", "pullNumber", "number")


def _repo_subject(arguments: dict[str, Any]) -> str:
    """``owner/repo#123`` for GitHub/GitLab-style tools, else ``""``."""
    owner, repo = arguments.get("owner"), arguments.get("repo")
    if not (isinstance(owner, str) and owner and isinstance(repo, str) and repo):
        return ""
    out = f"{owner}/{repo}"
    for k in _NUMBER_KEYS:
        n = arguments.get(k)
        if isinstance(n, int) and not isinstance(n, bool):
            return f"{out}#{n}"
    path = arguments.get("path")
    if isinstance(path, str) and path:
        out += f":{short_name(path)}"
    return out


# Kept for backwards compatibility with earlier imports.
_clean_error_message = clean_error_message


def _result_text(result: dict[str, Any] | None) -> str:
    if not isinstance(result, dict):
        return ""
    parts = [
        str(blk.get("text", ""))
        for blk in result.get("content") or []
        if isinstance(blk, dict) and blk.get("type") == "text"
    ]
    return "\n".join(p for p in parts if p).strip()


def _extract_artifacts(
    step: TraceStep,
    result: dict[str, Any] | None,
    payload: dict[str, Any] | None,
) -> None:
    """Capture image content blocks, resource links and output file paths produced by a tool."""
    if isinstance(result, dict):
        for blk in result.get("content") or []:
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "image" and isinstance(blk.get("data"), str):
                mime = str(blk.get("mimeType") or blk.get("mime_type") or "image/png")
                step.artifacts.append(
                    {
                        "type": "image",
                        "mime_type": mime,
                        "data_uri": f"data:{mime};base64,{blk['data']}",
                        "title": str(
                            (step.arguments or {}).get("title") or f"{step.title} preview"
                        ),
                    }
                )
            elif btype in ("resource_link", "resource"):
                res = blk.get("resource") if btype == "resource" else blk
                uri = res.get("uri") if isinstance(res, dict) else None
                if isinstance(uri, str) and uri:
                    step.artifacts.append({"type": "file", "label": btype, "path": uri})
    if isinstance(payload, dict):
        for key in ("output_path", "artifact_path"):
            val = payload.get(key)
            if isinstance(val, str) and val:
                step.artifacts.append({"type": "file", "label": key, "path": val})


def _generic_status(step: TraceStep, payload: dict[str, Any] | None) -> None:
    step.status = "ok"
    if not isinstance(payload, dict):
        return
    status = str(payload.get("status") or "").lower()
    if status in ("error", "failed", "failure"):
        step.status = "error"
        step.error = str(payload.get("message") or payload.get("error_code") or "tool error")
        step.reasoning.append(f"Tool reported error: {clean_error_message(step.error, 240)}")
    elif status in ("warning", "unverified", "partial"):
        step.status = "warning"
        warns = payload.get("warnings")
        if isinstance(warns, list):
            step.reasoning.extend(str(w) for w in warns[:3])


def _is_retry_of(prev: TraceStep, step: TraceStep) -> bool:
    """A retry keeps at least one argument identical (same file, same statistic, ...).

    Calls whose arguments share nothing (e.g. a different file) are new attempts, not repairs.
    """
    if not prev.arguments:
        return True
    # Changing the operation itself (statistic, kind, ...) is a new request, not a repair.
    for k in _TITLE_KEYS:
        if k in prev.arguments and prev.arguments.get(k) != step.arguments.get(k):
            return False
    if prev.arguments == step.arguments:
        return False
    shared = set(prev.arguments) & set(step.arguments)
    same = [k for k in shared if prev.arguments.get(k) == step.arguments.get(k)]
    if same:
        return True
    # The failure message named the value the next call used ("use id 'n-2'").
    told = f"{prev.error or ''} {prev.summary or ''} {' '.join(prev.reasoning)}"
    for k in shared:
        new = step.arguments.get(k)
        if isinstance(new, str) and len(new) >= 2 and new != prev.arguments.get(k):
            if re.search(rf"(?<![\w-]){re.escape(new)}(?![\w-])", told):
                return True
    return False


def _link_retry(session: TraceSession, step: TraceStep) -> None:
    if not step.tool_name:
        return
    for prev in reversed(session.steps):
        if prev.step_id == step.step_id or prev.tool_name != step.tool_name:
            continue
        if prev.status not in ("refusal", "error") or not _is_retry_of(prev, step):
            return
        added = {k: step.arguments[k] for k in sorted(set(step.arguments) - set(prev.arguments))}
        changed = {
            k: {"before": prev.arguments.get(k), "after": step.arguments.get(k)}
            for k in sorted(set(step.arguments) & set(prev.arguments))
            if step.arguments.get(k) != prev.arguments.get(k)
        }
        removed = sorted(set(prev.arguments) - set(step.arguments))
        delta = ", ".join(list(added) + list(changed)) or "updated arguments"
        trigger = "refusal" if prev.status == "refusal" else "error"
        step.caused_by_step_id = prev.step_id
        step.llm_decision.update(
            {
                "reaction_to_step_id": prev.step_id,
                "reaction_to_seq": prev.seq,
                "arg_diff": {"added": added, "changed": changed, "removed": removed},
                "summary": (
                    f"AI reacted to {trigger} in step #{prev.seq} by retrying {step.title} "
                    f"with updated arguments ({delta})."
                ),
            }
        )
        step.reasoning.append(f"Retry after {trigger} in step #{prev.seq} (updated: {delta}).")
        return


_GENERIC_HEADLINE_KEYS = (
    "value",
    "result",
    "mean",
    "min",
    "max",
    "units",
    "count",
    "total",
    "datetime",
    "timezone",
    "output_path",
    "artifact_path",
    "error_code",
    "status",
    "outcome",
)


def _fill_compact(ctx: ToolCallContext) -> None:
    payload = ctx.payload or {}
    compact = ctx.compact
    for k in _GENERIC_HEADLINE_KEYS:
        if k in payload and k not in compact:
            compact[k] = payload[k]
    for arr_key in ("values", "profile_values", "zonal_mean_values"):
        arr = payload.get(arr_key)
        if isinstance(arr, list) and arr:
            nums = [float(x) for x in arr if isinstance(x, (int, float))]
            if nums:
                compact[arr_key] = f"{len(nums)} values ({min(nums):.2f} to {max(nums):.2f})"
    for k, v in payload.items():
        if len(compact) >= 16:
            break
        if k in compact or k.startswith("_"):
            continue
        if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 100):
            compact[k] = v


def _text_preview(text: str, max_len: int = 140) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("```")]
    return clean_error_message(" ".join(" ".join(lines).split()), max_len=max_len)


def extract_tool_call(
    session: TraceSession,
    step: TraceStep,
    arguments: dict[str, Any],
    result: dict[str, Any] | None,
    error: dict[str, Any] | None,
) -> None:
    """Inspect a completed ``tools/call`` response and enrich the trace step.

    Generic MCP semantics run first; registered extractors then add
    server-specific mechanics (see :mod:`mcp_glassbox.extractors`).
    """
    # Secret-keyed values must not surface in titles, summaries or plugins either.
    arguments = {
        k: ("<redacted>" if _SECRET_KEY_RE.search(str(k)) else v) for k, v in arguments.items()
    }
    step.arguments = summarize_payload(arguments)
    if step.tool_name:
        step.title = _smart_tool_title(step.tool_name, arguments)
    intent = arguments.get("intent") if isinstance(arguments.get("intent"), str) else ""
    step.llm_decision = {
        "actor": "llm",
        "tool_selected": step.tool_name,
        "available_tools_count": len(session.available_tools),
        "intent": intent,
        "argument_keys": sorted(step.arguments.keys()),
        "summary": f"Called {step.title}",
    }
    if error is not None:
        step.status = "error"
        step.error = json.dumps(error)
        step.summary = f"JSON-RPC error in {step.title}: {error.get('message', error)}"
        step.reasoning.append(f"MCP transport/JSON-RPC error: {error.get('message', error)}")
        return

    text = _result_text(result)
    payload = _try_parse_json_text(result)
    _extract_artifacts(step, result, payload)

    if isinstance(result, dict) and result.get("isError") is True:
        step.status = "error"
        step.error = text or "Tool returned isError=True"
        step.reasoning.append(f"Tool execution failed: {clean_error_message(step.error, 240)}")
    else:
        _generic_status(step, payload)

    ctx = ToolCallContext(session, step, arguments, result, payload, text=text)
    for ext in active_extractors():
        try:
            if ext.matches(ctx):
                ext.enrich(ctx)
                step.routing.setdefault("extractors", []).append(ext.name)
        except Exception as exc:  # a buggy plugin must never break tracing
            step.reasoning.append(f"[glassbox] extractor '{ext.name}' failed: {exc}")

    if payload is not None:
        _fill_compact(ctx)
        step.result_summary = summarize_payload(ctx.compact)
        step.raw_result_excerpt = summarize_payload(payload, max_depth=3, max_list=6, max_str=180)
    else:
        if text:
            ctx.compact.setdefault("text", text if len(text) <= 600 else text[:600] + "…")
            ctx.compact.setdefault("lines", text.count("\n") + 1)
        step.result_summary = summarize_payload(ctx.compact)
        step.raw_result_excerpt = summarize_payload(result) if isinstance(result, dict) else {}

    for problem in lint_tool_result(step.tool_name or "", result):
        step.warning_codes.append("result_lint")
        step.reasoning.append(f"Result check: {problem}.")
        if step.status == "ok":
            step.status = "warning"

    _link_retry(session, step)

    venue_phrase = f"remotely on {step.venue}" if step.venue != "local" else ""
    where = f" ({venue_phrase})" if venue_phrase else ""
    ms = f"{step.duration_ms:.1f} ms"
    if step.status == "refusal":
        hint = f" — fix: {ctx.repairs[0]}" if ctx.repairs else ""
        what = f"the retried {step.title}" if step.caused_by_step_id else step.title
        step.summary = f"Server refused {what}{where} to prevent an invalid result{hint}"
    elif step.status == "error":
        err_short = clean_error_message(step.error or "error", max_len=150)
        again = "Retry of " if step.caused_by_step_id else ""
        step.summary = f"{again}{step.title} failed{where}: {err_short}"
    elif step.status == "warning":
        codes = ", ".join(step.warning_codes) if step.warning_codes else "check warnings"
        step.summary = f"{step.title} finished with warning ({codes}){where} ({ms})"
    elif step.caused_by_step_id:
        step.summary = f"AI applied repair and retried {step.title} → succeeded{where} ({ms})"
    elif not venue_phrase and payload is not None and _headline(ctx.compact):
        step.summary = f"{step.title} → {_headline(ctx.compact)} ({ms})"
    elif text:
        size = f", {len(text):,} chars" if len(text) > 140 else ""
        step.summary = f"{step.title} → “{_text_preview(text)}” ({ms}{size})"
    else:
        step.summary = f"{step.title} succeeded{where} ({ms})"


#: Envelope fields that say a call worked, which the step status already shows.
_ENVELOPE_KEYS = frozenset({"status", "outcome", "ok", "success", "isError", "type"})


def _headline(compact: dict[str, Any], limit: int = 3) -> str:
    """``key=value`` preview of the first few informative scalar fields of a result."""
    bits = [
        f"{k}={v}"
        for k, v in compact.items()
        if k not in _ENVELOPE_KEYS
        and (isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 40))
    ]
    return clean_error_message(", ".join(bits[:limit]), max_len=140) if bits else ""
