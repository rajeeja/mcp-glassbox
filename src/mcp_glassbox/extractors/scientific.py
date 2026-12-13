"""Scientific/HPC envelope extractor.

Understands the reply envelope used by UXarray-MCP and similar scientific
servers: ``_provenance`` (venue + library versions), ``endpoints``/``worker``
(Globus Compute status and Compute IDs), ``_remote`` hops, ``preconditions``,
``outcome: input_required`` refusals, ``warning_codes`` and nested result
summaries such as ``variable_summary`` or ``coverage``. Any server that emits
some of these keys benefits automatically.
"""

from __future__ import annotations

import json
import re
from typing import Any

from mcp_glassbox.extractors.base import Extractor, ToolCallContext, upsert_preflight
from mcp_glassbox.schema import CheckRecord, summarize_payload
from mcp_glassbox.textutil import UUID_RE, clean_error_message, short_name

ENVELOPE_KEYS = frozenset(
    {
        "_provenance",
        "_remote",
        "endpoints",
        "worker",
        "preconditions",
        "refusal",
        "outcome",
        "warning_codes",
    }
)


class ScientificEnvelopeExtractor(Extractor):
    name = "scientific"

    def matches(self, ctx: ToolCallContext) -> bool:
        return isinstance(ctx.payload, dict) and bool(ENVELOPE_KEYS & ctx.payload.keys())

    def title(self, tool_name: str, arguments: dict[str, Any]) -> str | None:
        target = arguments.get("target_grid_path")
        if not (isinstance(target, str) and target):
            return None
        bits = [
            str(arguments[k])
            for k in ("operation", "method", "statistic")
            if isinstance(arguments.get(k), str) and arguments[k]
        ][:1]
        var = arguments.get("variable_name")
        if isinstance(var, str) and var:
            bits.append(var)
        bits.append(f"→ {short_name(target)}")
        return f"{tool_name}({', '.join(bits)})"

    def enrich(self, ctx: ToolCallContext) -> None:
        payload = ctx.payload or {}
        _provenance(ctx, payload)
        _endpoints(ctx, payload)
        _preconditions_and_status(ctx, payload)
        _nested_summaries(ctx, payload)


def _provenance(ctx: ToolCallContext, payload: dict[str, Any]) -> None:
    prov = payload.get("_provenance")
    if not isinstance(prov, dict):
        return
    step, session = ctx.step, ctx.session
    step.provenance = summarize_payload(prov, max_depth=3)
    venue = prov.get("venue")
    if isinstance(venue, str) and venue:
        step.venue = venue
        remote = venue != "local"
        if remote:
            step.lane = "remote"
        step.routing.setdefault("venue", venue)
        step.routing.setdefault("mode", "remote" if remote else "local")
        step.reasoning.append(
            f"Executed remotely on venue '{venue}'."
            if remote
            else "Executed locally on the MCP server host."
        )

    versions = {
        k: v for k, v in prov.items() if k.endswith("_version") and isinstance(v, str) and v
    }
    if versions:
        changed = session.environment.get("versions") != versions
        session.environment.setdefault("versions", {}).update(versions)
        chk = CheckRecord(
            id="runtime_versions",
            category="versions",
            label="Runtime & Library Versions",
            status="pass",
            detail=", ".join(f"{k}={v}" for k, v in sorted(versions.items())),
            evidence=versions,
        )
        # Show the badge on a step only when versions first appear or change.
        if changed:
            step.checks.append(chk)
        upsert_preflight(session, chk)


def _endpoints(ctx: ToolCallContext, payload: dict[str, Any]) -> None:
    step = ctx.step
    endpoints = payload.get("endpoints")
    default_ep = payload.get("default_endpoint")
    worker = payload.get("worker")
    remote_info = payload.get("_remote")

    if isinstance(endpoints, list):
        for ep in endpoints:
            if not isinstance(ep, dict):
                continue
            ep_name = str(ep.get("endpoint") or ep.get("name") or "remote")
            ep_status = str(ep.get("status") or "unknown").lower()
            ep_uuid = ep.get("uuid") or ep.get("endpoint_id") or ep.get("compute_id")
            is_up = ep_status in ("online", "active", "registered", "ready")
            ctx.add_check(
                CheckRecord(
                    id=f"endpoint_{ep_name}",
                    category="endpoint",
                    label=f"Endpoint '{ep_name}' Status",
                    status="pass" if is_up else "warn",
                    detail=f"{ep_name}: {ep_status}"
                    + (" (default)" if ep_name == default_ep else ""),
                    evidence=summarize_payload(ep),
                ),
                preflight=True,
            )
            if ep_uuid is not None:
                configured = bool(str(ep_uuid).strip())
                ctx.add_check(
                    CheckRecord(
                        id=f"compute_id_{ep_name}",
                        category="compute_id",
                        label=f"Compute ID ({ep_name})",
                        status="pass" if configured else "fail",
                        detail=f"Configured ({str(ep_uuid)[:8]}…)"
                        if configured
                        else "Not configured",
                        evidence={"endpoint": ep_name, "configured": configured},
                    ),
                    preflight=True,
                )
            step.reasoning.append(f"Checked endpoint '{ep_name}': status={ep_status}.")

    if isinstance(worker, dict):
        w_status = str(worker.get("status", "unknown")).lower()
        w_err = worker.get("message") or worker.get("error_code")
        w_ep = str(worker.get("endpoint") or default_ep or "worker")
        w_node = worker.get("node") or worker.get("hostname")
        w_rt = worker.get("round_trip_seconds")
        w_ok = w_status in ("active", "ok", "online", "complete")
        detail = (
            f"Worker probe OK on {w_node or w_ep}"
            + (f" ({w_rt:.2f}s)" if isinstance(w_rt, (int, float)) else "")
            if w_ok
            else f"Probe failed — {clean_error_message(str(w_err or w_status), max_len=120)}"
        )
        ctx.add_check(
            CheckRecord(
                id=f"worker_probe_{w_ep}",
                category="endpoint",
                label=f"Worker Probe ({w_ep})",
                status="pass" if w_ok else "fail",
                detail=detail,
                evidence=summarize_payload(worker),
            ),
            preflight=True,
        )
        m = UUID_RE.search(json.dumps(worker))
        if m:
            ctx.add_check(
                CheckRecord(
                    id=f"compute_id_{w_ep}",
                    category="compute_id",
                    label=f"Compute ID ({w_ep})",
                    status="pass",
                    detail=f"Compute ID set ({m.group(0)[:8]}…)",
                    evidence={"endpoint": w_ep, "compute_id": m.group(0), "configured": True},
                ),
                preflight=True,
            )

    if isinstance(remote_info, dict):
        step.remote_meta.update(summarize_payload(remote_info))
        step.lane = "remote"
        ep_name = str(remote_info.get("endpoint") or "remote")
        step.venue = f"hpc:{ep_name}"
        op = remote_info.get("operation_id")
        step.reasoning.append(
            f"Dispatched remote compute task to '{ep_name}'" + (f" (op {op})" if op else "") + "."
        )


def _preconditions_and_status(ctx: ToolCallContext, payload: dict[str, Any]) -> None:
    step = ctx.step
    pre = payload.get("preconditions")
    if isinstance(pre, dict):
        for item in pre.get("checks") or []:
            if not isinstance(item, dict):
                continue
            step.checks.append(
                CheckRecord(
                    id=str(item.get("id", "precondition")),
                    category="precondition",
                    label=str(item.get("id", "Precondition")).replace("_", " ").title(),
                    status="pass" if item.get("passed") else "fail",
                    detail=str(item.get("detail", "")),
                    repair=item.get("repair"),
                )
            )

    outcome = payload.get("outcome")
    codes = payload.get("warning_codes") or []
    if isinstance(outcome, str):
        step.outcome = outcome
    if isinstance(codes, list) and codes:
        step.warning_codes = [str(c) for c in codes]
        if step.status == "ok":
            step.status = "warning"

    if outcome == "input_required":
        step.status = "refusal"
        refusal = payload.get("refusal")
        step.refusal = summarize_payload(refusal) if isinstance(refusal, dict) else None
        existing_ids = {c.id for c in step.checks}
        if isinstance(refusal, dict):
            for item in refusal.get("failed_checks") or []:
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("id", "precondition"))
                if cid in existing_ids:
                    continue
                existing_ids.add(cid)
                step.checks.append(
                    CheckRecord(
                        id=cid,
                        category="precondition",
                        label=cid.replace("_", " ").title(),
                        status="fail",
                        detail=str(item.get("detail", "")),
                        repair=item.get("repair"),
                    )
                )
        repairs = payload.get("repairs") or (
            refusal.get("repairs") if isinstance(refusal, dict) else []
        )
        ctx.repairs = [str(r) for r in repairs or []]
        step.reasoning.append(
            "Tool refused execution (scientific guardrail): "
            + ("; ".join(ctx.repairs) if ctx.repairs else "precondition check failed.")
        )

    if step.status == "error":
        raw_err = step.error or ""
        m_ep = re.search(r"Remote execution failed on ([a-zA-Z0-9_.-]+)", raw_err)
        if m_ep or payload.get("error_code") == "REMOTE_FAILED":
            ep_name = m_ep.group(1) if m_ep else "remote"
            step.venue = f"hpc:{ep_name}"
            step.lane = "remote"
            step.routing.setdefault("venue", step.venue)
            step.routing.setdefault("mode", "remote")
            step.routing.setdefault("reason", "Attempted remote HPC fallback")
            if "409" in raw_err and "RESOURCE_CONFLICT" in raw_err:
                step.reasoning.append(
                    f"Attempted remote execution on '{ep_name}', but Globus Compute returned "
                    "409 RESOURCE_CONFLICT (endpoint busy / offline)."
                )
            else:
                step.reasoning.append(f"Remote execution failed on '{ep_name}': {raw_err[:200]}")


def _nested_summaries(ctx: ToolCallContext, payload: dict[str, Any]) -> None:
    compact = ctx.compact
    var_sum = payload.get("variable_summary")
    if isinstance(var_sum, dict):
        for sk in ("mean", "min", "max", "units"):
            if sk in var_sum and sk not in compact:
                compact[sk] = var_sum[sk]
    cov = payload.get("coverage")
    if isinstance(cov, dict):
        for ck in ("n_face_retained", "n_face_source", "coverage_fraction", "n_target_points"):
            if isinstance(cov.get(ck), (int, float)):
                compact.setdefault(ck, cov[ck])
    prof = payload.get("profile_coverage")
    if isinstance(prof, dict) and isinstance(prof.get("n_bins"), int):
        compact.setdefault(
            "lat_bins", f"{prof.get('n_bins_filled', prof['n_bins'])}/{prof['n_bins']}"
        )
    tgrid = payload.get("target_grid")
    if isinstance(tgrid, dict) and isinstance(tgrid.get("n_face"), int):
        compact.setdefault("target_n_face", tgrid["n_face"])
