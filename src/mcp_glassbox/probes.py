"""Zero-dependency preflight probes for environment versions, configs, and Compute IDs.

Runs automatically when ``mcp-trace wrap`` or ``mcp-trace proxy-http`` starts
so the HTML debugger always records what was checked before the first tool call:
- Host Python / OS runtime versions
- Configured remote HPC / Globus Compute endpoints and whether their Compute IDs
  (UUIDs) are set or missing.
"""

from __future__ import annotations

import os
import platform
import re
import sys
from pathlib import Path
from typing import Any

from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import CheckRecord, TraceStep, new_id

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _strip_yaml_scalar(raw: str) -> str:
    val = raw.split("#", 1)[0].strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def parse_endpoints_yaml(text: str) -> dict[str, dict[str, Any]]:
    """Lightweight stdlib parser for ``endpoints:`` blocks in YAML config files.

    Avoids requiring PyYAML while accurately extracting endpoint names,
    ``endpoint_id`` (Compute ID), ``provider``, and ``path_prefixes``.
    """
    endpoints: dict[str, dict[str, Any]] = {}
    in_endpoints = False
    endpoints_indent = -1
    current_name: str | None = None
    current_indent = -1
    in_prefixes = False
    prefixes_indent = -1

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if not in_endpoints:
            if stripped == "endpoints:" or stripped.startswith("endpoints: "):
                in_endpoints = True
                endpoints_indent = indent
            continue

        if indent <= endpoints_indent:
            in_endpoints = False
            current_name = None
            in_prefixes = False
            continue

        # New endpoint profile header: e.g. "  chrysalis:"
        if (
            (current_name is None or indent <= current_indent)
            and stripped.endswith(":")
            and not stripped.startswith("-")
        ):
            current_name = stripped[:-1].strip().strip("'\"")
            current_indent = indent
            endpoints[current_name] = {"endpoint_id": "", "path_prefixes": []}
            in_prefixes = False
            continue

        if current_name is None:
            continue

        if in_prefixes and indent > prefixes_indent and stripped.startswith("- "):
            endpoints[current_name]["path_prefixes"].append(_strip_yaml_scalar(stripped[2:]))
            continue
        else:
            in_prefixes = False

        if ":" in stripped and not stripped.startswith("-"):
            key, rest = stripped.split(":", 1)
            key = key.strip()
            val = _strip_yaml_scalar(rest)
            if key == "endpoint_id":
                endpoints[current_name]["endpoint_id"] = val
            elif key == "provider":
                endpoints[current_name]["provider"] = val
            elif key == "path_prefixes":
                if val.startswith("[") and val.endswith("]"):
                    items = [
                        _strip_yaml_scalar(item) for item in val[1:-1].split(",") if item.strip()
                    ]
                    endpoints[current_name]["path_prefixes"] = items
                else:
                    in_prefixes = True
                    prefixes_indent = indent

    return endpoints


def discover_config_files(
    extra_paths: list[Path] | None = None, *, uxarray: bool = True
) -> list[Path]:
    """Return existing MCP/HPC endpoint config files in standard discovery order.

    The uxarray-mcp locations are only searched when ``uxarray`` is true, so
    wrapping an unrelated server does not report uxarray endpoints.
    """
    candidates: list[Path] = []
    env_vars = ["MCP_GLASSBOX_CONFIG", "MCP_TRACE_CONFIG"]
    if uxarray:
        env_vars.append("UXARRAY_MCP_CONFIG")
    for env_var in env_vars:
        raw = os.environ.get(env_var, "").strip()
        if raw:
            candidates.append(Path(raw).expanduser())
    if extra_paths:
        candidates.extend(extra_paths)
    if uxarray:
        candidates.extend(
            [
                Path.cwd() / "config.yaml",
                Path.home() / ".config" / "uxarray-mcp" / "config.yaml",
            ]
        )
    seen: set[Path] = set()
    found: list[Path] = []
    for p in candidates:
        resolved = p.resolve() if p.exists() else p
        if p.exists() and resolved not in seen:
            seen.add(resolved)
            found.append(p)
    return found


def run_preflight_probes(
    recorder: TraceRecorder,
    *,
    extra_config_paths: list[Path] | None = None,
    uxarray: bool = True,
) -> list[CheckRecord]:
    """Run local environment & endpoint/Compute-ID preflight checks.

    Pass ``uxarray=False`` for servers that are not uxarray-mcp so its
    endpoint config is not mistaken for theirs.
    """
    checks: list[CheckRecord] = []

    py_ver = platform.python_version()
    plat = f"{platform.system()} {platform.machine()}"
    recorder.session.environment.update(
        {
            "python_version": py_ver,
            "platform": plat,
            "cwd": str(Path.cwd()),
        }
    )
    env_chk = CheckRecord(
        id="host_runtime",
        category="versions",
        label="Host Python & OS",
        status="pass",
        detail=f"Python {py_ver} on {plat}",
        evidence={"python_version": py_ver, "platform": plat, "executable": sys.executable},
    )
    checks.append(env_chk)

    config_files = discover_config_files(extra_config_paths, uxarray=uxarray)
    discovered_endpoints: dict[str, dict[str, Any]] = {}
    config_used: str | None = None

    for cfg in config_files:
        try:
            parsed = parse_endpoints_yaml(cfg.read_text(encoding="utf-8"))
        except OSError:
            continue
        if parsed:
            discovered_endpoints = parsed
            config_used = str(cfg)
            break

    # Also check legacy / env-var Compute IDs
    env_cid = (
        os.environ.get("GLOBUS_COMPUTE_ENDPOINT_ID")
        or os.environ.get("UXARRAY_MCP_ENDPOINT_ID")
        or ""
    ).strip()

    if discovered_endpoints:
        for ep_name, info in discovered_endpoints.items():
            cid = str(info.get("endpoint_id") or "").strip()
            valid_uuid = bool(_UUID_RE.match(cid))
            status = "pass" if valid_uuid else ("warn" if cid else "fail")
            detail = (
                f"Compute ID set ({cid[:8]}…)"
                if valid_uuid
                else (f"Non-UUID Compute ID ({cid})" if cid else "Compute ID NOT set")
            )
            checks.append(
                CheckRecord(
                    id=f"compute_id_{ep_name}",
                    category="compute_id",
                    label=f"Compute ID ({ep_name})",
                    status=status,
                    detail=detail,
                    evidence={
                        "endpoint": ep_name,
                        "configured": bool(cid),
                        "valid_uuid": valid_uuid,
                        "compute_id": cid or None,
                        "path_prefixes": info.get("path_prefixes") or [],
                        "config_file": config_used,
                    },
                    repair=(
                        None
                        if valid_uuid
                        else f"Set endpoints.{ep_name}.endpoint_id in {config_used}."
                    ),
                )
            )
    elif env_cid:
        valid_uuid = bool(_UUID_RE.match(env_cid))
        checks.append(
            CheckRecord(
                id="compute_id_env",
                category="compute_id",
                label="Compute ID (env)",
                status="pass" if valid_uuid else "warn",
                detail=f"Configured via env ({env_cid[:8]}…)",
                evidence={"configured": True, "valid_uuid": valid_uuid, "compute_id": env_cid},
            )
        )
    elif uxarray or config_files:
        checks.append(
            CheckRecord(
                id="compute_id_config",
                category="compute_id",
                label="Remote Compute ID Config",
                status="info",
                detail="No remote endpoint config.yaml detected (running local-only unless server configures one).",
                evidence={"searched_configs": [str(p) for p in config_files]},
            )
        )

    for chk in checks:
        recorder.add_preflight_check(chk)

    recorder.add_step(
        TraceStep(
            step_id=new_id("step"),
            seq=recorder.next_seq(),
            phase="preflight",
            kind="check",
            lane="preflight",
            title=(
                "Preflight: Runtime & Compute ID Check"
                if discovered_endpoints or env_cid or uxarray
                else "Preflight: Runtime Check"
            ),
            summary=(
                f"Python {py_ver}; "
                + (
                    f"{len(discovered_endpoints)} configured remote endpoint(s) from {config_used}"
                    if discovered_endpoints
                    else ("no remote endpoint config.yaml found" if uxarray else plat)
                )
            ),
            status="ok",
            checks=checks,
            reasoning=[
                f"Verified host runtime: Python {py_ver} ({plat}).",
                *(
                    [
                        f"Scanned {config_used}: found endpoints {', '.join(sorted(discovered_endpoints))}."
                    ]
                    if discovered_endpoints
                    else (
                        [
                            "No local endpoints config.yaml found; remote checks will be extracted from MCP traffic if used."
                        ]
                        if uxarray
                        else [
                            "Generic MCP flight recorder active (zero runtime dependencies; server-specific extractors activate only when matched)."
                        ]
                    )
                ),
            ],
            result_summary={
                "python_version": py_ver,
                "config_file": config_used,
                "endpoints_configured": sorted(discovered_endpoints.keys()),
            },
        )
    )
    return checks
