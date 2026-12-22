"""Generate a realistic end-to-end UXarray + Chrysalis HPC Glassbox trace demo."""

from __future__ import annotations

from pathlib import Path

from mcp_glassbox.lint import lint_tools
from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import CheckRecord, TimingBreakdown, TraceStep, new_id


def create_demo_trace(trace_dir: Path | str | None = None) -> tuple[Path, Path]:
    """Build a detailed sample trace showing server liveness, versions, Chrysalis & LLM decisions."""
    with TraceRecorder(
        server_name="UXarray MCP",
        server_version="2026.11.1",
        transport="stdio",
        command=["uxarray-mcp", "serve"],
        trace_dir=trace_dir,
        auto_render=False,
    ) as rec:
        rec.session.protocol_version = "2025-11-25"
        rec.session.client_name = "claude-desktop"
        rec.session.client_version = "1.4.0"
        rec.session.user_prompt = (
            "Check if Chrysalis is available and compute the total surface area of the "
            "MPAS mesh /lcrc/group/e3sm/mpas/x1.655362.grid.nc in m²."
        )
        rec.session.tool_catalog = [
            {
                "name": "list_datasets",
                "description": "Scan a local or remote HPC directory for netCDF/UGRID/MPAS files.",
                "required_params": ["directory"],
                "params": ["directory", "endpoint", "pattern", "use_remote"],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "inspect_dataset",
                "description": "Summarize unstructured grid topology, coverage, variables, and units.",
                "required_params": ["grid_path"],
                "params": ["data_path", "first_look", "grid_path", "quality", "validate"],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "grid",
                "description": "Validate grid quality, construct dual meshes, or build new UXarray grids.",
                "required_params": ["action"],
                "params": ["action", "grid_path", "zoom", "lon", "lat"],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "compute",
                "description": "Compute area, weighted mean, zonal/azimuthal/temporal stats, or integrals.",
                "required_params": ["statistic"],
                "params": ["data_path", "grid_path", "sphere_radius", "statistic", "variable_name"],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "vector_calc",
                "description": "Compute spherical gradient, laplacian, curl, divergence, or advection.",
                "required_params": ["operation", "grid_path", "data_path"],
                "params": [
                    "data_path",
                    "grid_path",
                    "operation",
                    "sphere_radius",
                    "u_variable",
                    "v_variable",
                ],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "remap",
                "description": "Regrid fields between unstructured meshes or lon/lat grids (UXarray or YAC).",
                "required_params": ["grid_path"],
                "params": ["grid_path", "method", "target_grid_path", "variable_name"],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "subset",
                "description": "Extract a bounding box, polygon, circle, nearest-k, or cross-section.",
                "required_params": ["shape", "grid_path"],
                "params": ["grid_path", "lat_bounds", "lon_bounds", "shape"],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "plot",
                "description": "Render mesh, choropleth field, profile, cross-section, or distribution plots.",
                "required_params": ["kind"],
                "params": ["cmap", "coastlines", "grid_path", "kind", "variable_name"],
                "read_only": True,
                "open_world": False,
            },
            {
                "name": "export",
                "description": "Export a stored result or grid to NetCDF, CSV, GeoJSON, UGRID, or Exodus.",
                "required_params": ["format", "output_path"],
                "params": ["format", "grid_path", "output_path", "result_handle"],
                "read_only": False,
                "open_world": False,
            },
            {
                "name": "endpoint",
                "description": "Check Globus Compute HPC endpoint status, Compute IDs, and live worker health.",
                "required_params": ["action"],
                "params": ["action", "endpoint"],
                "read_only": False,
                "open_world": True,
            },
        ]
        rec.session.available_tools = [t["name"] for t in rec.session.tool_catalog]
        rec.session.environment = {
            "python_version": "3.12.10",
            "uxarray_version": "2026.11.0",
            "server_version": "2026.11.1",
            "mcp_protocol_version": "2025-11-25",
            "config_file": "~/.config/uxarray-mcp/config.yaml",
            "platform": "Darwin arm64",
        }

        # 1. Server startup & initialize handshake
        c_spawn = CheckRecord(
            id="process_spawn",
            category="server_liveness",
            label="Server Process Started",
            status="pass",
            detail="Spawned `uxarray-mcp serve` (PID 48219) cleanly on stdio in 4.1 ms.",
            evidence={"pid": 48219, "command": ["uxarray-mcp", "serve"], "startup_ms": 4.1},
        )
        c_live = CheckRecord(
            id="server_live",
            category="server_liveness",
            label="MCP Server Live",
            status="pass",
            detail="UXarray MCP answered `initialize` handshake in 14.2 ms.",
            evidence={
                "transport": "stdio",
                "protocol_version": "2025-11-25",
                "capabilities": ["tools", "resources", "skills"],
            },
        )
        c_ver = CheckRecord(
            id="versions_checked",
            category="versions",
            label="All Versions Verified",
            status="pass",
            detail="uxarray=2026.11.0 · server=2026.11.1 · python=3.12.10 · protocol=2025-11-25",
            evidence=dict(rec.session.environment),
        )
        rec.add_preflight_check(c_spawn)
        rec.add_preflight_check(c_live)
        rec.add_preflight_check(c_ver)
        synth_tools = [
            {
                "name": t["name"],
                "description": t["description"],
                "inputSchema": {
                    "type": "object",
                    "properties": {p: {"type": "string"} for p in t["params"]},
                    "required": t["required_params"],
                },
            }
            for t in rec.session.tool_catalog
        ]
        for lchk in lint_tools(synth_tools):
            rec.add_preflight_check(lchk)
        rec.add_step(
            TraceStep(
                step_id=new_id("step"),
                seq=rec.next_seq(),
                phase="handshake",
                kind="rpc_request",
                lane="preflight",
                title="initialize",
                summary="Confirmed server process was running, live on stdio, and verified all versions.",
                duration_ms=14.2,
                timing=TimingBreakdown(total_ms=14.2, dispatch_ms=2.1, compute_ms=12.1),
                status="ok",
                method="initialize",
                arguments={
                    "protocolVersion": "2025-11-25",
                    "clientInfo": {"name": "claude-desktop", "version": "1.4.0"},
                },
                llm_decision={
                    "actor": "client",
                    "summary": "MCP client launched `uxarray-mcp serve` over stdio and initiated protocol handshake.",
                },
                routing={
                    "venue": "local",
                    "mode": "local",
                    "reason": "stdio child process on local host",
                },
                checks=[c_spawn, c_live, c_ver],
                reasoning=[
                    "Spawned local MCP server child process (PID 48219) with zero stdout contamination.",
                    "Negotiated MCP protocol 2025-11-25 with UXarray MCP 2026.11.1.",
                    "Recorded runtime versions: Python 3.12.10, UXarray 2026.11.0, Server 2026.11.1.",
                ],
                result_summary={
                    "server": "UXarray MCP 2026.11.1",
                    "protocol_version": "2025-11-25",
                    "capabilities": ["tools", "resources", "skills"],
                },
                wire_request={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "clientInfo": {"name": "claude-desktop", "version": "1.4.0"},
                    },
                },
                wire_response={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "protocolVersion": "2025-11-25",
                        "serverInfo": {"name": "UXarray MCP", "version": "2026.11.1"},
                        "capabilities": {"tools": {}, "resources": {}, "skills": {}},
                    },
                },
            )
        )

        # 2. Tool discovery
        c_tools = CheckRecord(
            id="tools_discovered",
            category="schema",
            label="Tool Discovery & Schema Footprint",
            status="pass",
            detail="10 tools advertised (14,280 bytes of JSON Schema ≈ 3,570 prompt tokens).",
            evidence={
                "tool_count": 10,
                "schema_bytes": 14280,
                "tools": rec.session.available_tools,
            },
        )
        rec.add_preflight_check(c_tools)
        rec.add_step(
            TraceStep(
                step_id=new_id("step"),
                seq=rec.next_seq(),
                phase="discovery",
                kind="rpc_request",
                lane="server",
                title="tools/list",
                summary="Loaded 10 UXarray tools into LLM context (14.3 kB JSON Schema).",
                duration_ms=3.8,
                timing=TimingBreakdown(total_ms=3.8, compute_ms=3.8),
                status="ok",
                method="tools/list",
                llm_decision={
                    "actor": "client",
                    "summary": "Client fetched 10 tool schemas and read-only annotations so the LLM can plan tool calls.",
                    "available_tools_count": 10,
                },
                routing={"venue": "local", "mode": "local", "reason": "in-memory tool registry"},
                checks=[c_tools],
                reasoning=[
                    "Server returned 10 tool definitions with trimmed schemas (14,280 bytes).",
                    "Read-only vs write/network annotations exposed to the MCP host.",
                ],
                result_summary={"tool_count": 10, "schema_bytes": 14280},
                wire_request={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                wire_response={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {"tools": f"<{len(rec.session.tool_catalog)} tools>"},
                },
            )
        )

        # 3. Remote endpoint & Compute ID check (Chrysalis)
        c_chrysalis_id = CheckRecord(
            id="compute_id_chrysalis",
            category="compute_id",
            label="Chrysalis Compute ID",
            status="pass",
            detail="Compute ID SET in ~/.config/uxarray-mcp/config.yaml (1a2b3c4d-0000-4000-8000-00000000c0de).",
            evidence={
                "endpoint": "chrysalis",
                "compute_id": "1a2b3c4d-0000-4000-8000-00000000c0de",
                "config_file": "~/.config/uxarray-mcp/config.yaml",
                "path_prefixes": ["/lcrc/"],
                "configured": True,
            },
        )
        c_chrysalis_up = CheckRecord(
            id="endpoint_chrysalis",
            category="endpoint",
            label="Chrysalis Endpoint Status",
            status="pass",
            detail="Chrysalis is ONLINE — worker chr-0412 answered live probe in 1.38 s (uxarray 2026.11.0).",
            evidence={
                "endpoint": "chrysalis",
                "manager_status": "online",
                "worker_node": "chr-0412",
                "worker_python": "3.12.10",
                "worker_uxarray": "2026.11.0",
                "round_trip_seconds": 1.38,
            },
        )
        c_improv = CheckRecord(
            id="endpoint_improv",
            category="endpoint",
            label="Improv Endpoint Status",
            status="warn",
            detail="Improv is OFFLINE (Compute ID set, but not required for /lcrc/ paths).",
            evidence={
                "endpoint": "improv",
                "manager_status": "offline",
                "compute_id": "caf37dc0-…",
            },
        )
        rec.add_preflight_check(c_chrysalis_id)
        rec.add_preflight_check(c_chrysalis_up)
        rec.add_preflight_check(c_improv)
        rec.add_step(
            TraceStep(
                step_id=new_id("step"),
                seq=rec.next_seq(),
                phase="preflight",
                kind="tool_call",
                lane="remote",
                venue="hpc:chrysalis",
                title="endpoint(action='validate', endpoint='chrysalis')",
                summary="Verified Chrysalis Compute ID was set, manager was ONLINE, and worker chr-0412 was healthy.",
                duration_ms=1380.0,
                timing=TimingBreakdown(
                    total_ms=1380.0,
                    dispatch_ms=85.0,
                    queue_wait_ms=340.0,
                    cold_start_ms=610.0,
                    compute_ms=265.0,
                    serialization_ms=80.0,
                ),
                status="ok",
                outcome="complete",
                method="tools/call",
                tool_name="endpoint",
                arguments={"action": "validate", "endpoint": "chrysalis"},
                llm_decision={
                    "actor": "llm",
                    "tool_selected": "endpoint",
                    "available_tools_count": 10,
                    "intent": "Verify Chrysalis Compute ID and live worker availability before running remote analysis",
                    "summary": "LLM chose `endpoint(action='validate', endpoint='chrysalis')` out of 10 tools to check HPC readiness first.",
                },
                routing={
                    "venue": "hpc:chrysalis",
                    "mode": "remote",
                    "backend": "globus_compute",
                    "endpoint_id": "1a2b3c4d-0000-4000-8000-00000000c0de",
                    "reason": "Explicit endpoint='chrysalis' requested by LLM",
                },
                checks=[c_chrysalis_id, c_chrysalis_up, c_improv],
                remote_meta={
                    "backend": "globus_compute",
                    "endpoint": "chrysalis",
                    "compute_id": "1a2b3c4d-0000-4000-8000-00000000c0de",
                    "worker_node": "chr-0412",
                    "worker_uxarray_version": "2026.11.0",
                },
                reasoning=[
                    "Checked ~/.config/uxarray-mcp/config.yaml: Chrysalis Compute ID was set (1a2b3c4d-…).",
                    "Queried Globus Compute status API: chrysalis=online, improv=offline.",
                    "Submitted lightweight probe task to Chrysalis; worker chr-0412 cold-started in 610 ms and confirmed Python 3.12.10 + uxarray 2026.11.0.",
                ],
                result_summary={
                    "passed": True,
                    "default_endpoint": "chrysalis",
                    "worker_node": "chr-0412",
                },
                wire_request={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "endpoint",
                        "arguments": {"action": "validate", "endpoint": "chrysalis"},
                    },
                },
                wire_response={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status": "complete", "passed": true, "default_endpoint": "chrysalis"}',
                            }
                        ],
                    },
                },
            )
        )

        # 4. Tool call that hits a scientific guardrail (refusal)
        refusal_step_id = new_id("step")
        c_route = CheckRecord(
            id="route_decision_chrysalis",
            category="routing",
            label="Path Routing → hpc:chrysalis",
            status="pass",
            detail="Path '/lcrc/group/e3sm/mpas/x1.655362.grid.nc' matched prefix '/lcrc/' → auto-routed to Chrysalis.",
            evidence={
                "matched_prefix": "/lcrc/",
                "venue": "hpc:chrysalis",
                "compute_id": "1a2b3c4d-…",
            },
        )
        c_radius_fail = CheckRecord(
            id="radius_known",
            category="precondition",
            label="Sphere Radius Known",
            status="fail",
            detail="Grid file declares no sphere_radius attribute; refusing to return unitless steradians.",
            repair="Pass sphere_radius=6371000 (Earth radius in metres).",
            evidence={"radius_source": "none", "expected_units": "m^2"},
        )
        rec.add_step(
            TraceStep(
                step_id=refusal_step_id,
                seq=rec.next_seq(),
                phase="execution",
                kind="tool_call",
                lane="remote",
                venue="hpc:chrysalis",
                title="compute(statistic='area')",
                summary="Auto-routed to Chrysalis, then REFUSED by scientific guardrail (`radius_known` failed).",
                duration_ms=412.5,
                timing=TimingBreakdown(
                    total_ms=412.5,
                    dispatch_ms=45.0,
                    queue_wait_ms=110.0,
                    compute_ms=220.0,
                    serialization_ms=37.5,
                ),
                status="refusal",
                outcome="input_required",
                method="tools/call",
                tool_name="compute",
                arguments={
                    "statistic": "area",
                    "grid_path": "/lcrc/group/e3sm/mpas/x1.655362.grid.nc",
                },
                llm_decision={
                    "actor": "llm",
                    "tool_selected": "compute",
                    "available_tools_count": 10,
                    "intent": "Compute total surface area of the MPAS mesh on Chrysalis",
                    "summary": "LLM selected `compute(statistic='area')` out of 10 tools, omitting `sphere_radius`.",
                },
                routing={
                    "venue": "hpc:chrysalis",
                    "mode": "remote",
                    "matched_prefix": "/lcrc/",
                    "backend": "globus_compute",
                    "reason": "grid_path starts with /lcrc/ (matches chrysalis profile)",
                },
                checks=[c_route, c_radius_fail],
                refusal={
                    "outcome": "input_required",
                    "failed_checks": ["radius_known"],
                    "repairs": ["Pass sphere_radius=6371000 (Earth radius in metres)."],
                },
                reasoning=[
                    "Auto-routed to hpc:chrysalis because grid_path starts with '/lcrc/'.",
                    "Inspected mesh metadata on Chrysalis: grid declares no sphere_radius attribute.",
                    "Refused execution instead of silently returning steradians or fabricating an Earth radius.",
                    "Returned structured `input_required` envelope with repair hint to the LLM.",
                ],
                result_summary={
                    "outcome": "input_required",
                    "status": "refusal",
                    "physically_interpretable": False,
                    "failed_checks": ["radius_known"],
                },
                wire_request={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "compute",
                        "arguments": {
                            "statistic": "area",
                            "grid_path": "/lcrc/group/e3sm/mpas/x1.655362.grid.nc",
                        },
                    },
                },
                wire_response={
                    "jsonrpc": "2.0",
                    "id": 4,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status": "refusal", "outcome": "input_required", "repairs": ["Pass sphere_radius=6371000"]}',
                            }
                        ],
                    },
                },
            )
        )

        # 5. Repaired retry succeeding on Chrysalis
        c_radius_ok = CheckRecord(
            id="radius_known",
            category="precondition",
            label="Sphere Radius Known",
            status="pass",
            detail="radius_source=argument (6371000.0 m) — physical area units m² verified.",
            evidence={"radius_source": "argument", "sphere_radius_m": 6371000.0},
        )
        rec.add_step(
            TraceStep(
                step_id=new_id("step"),
                seq=rec.next_seq(),
                phase="execution",
                kind="tool_call",
                lane="remote",
                venue="hpc:chrysalis",
                caused_by_step_id=refusal_step_id,
                title="compute(statistic='area', sphere_radius=6371000)",
                summary="LLM applied repair (+ sphere_radius=6371000) → succeeded on Chrysalis (655,362 faces; 5.10e14 m²).",
                duration_ms=684.0,
                timing=TimingBreakdown(
                    total_ms=684.0,
                    dispatch_ms=40.0,
                    queue_wait_ms=95.0,
                    compute_ms=512.0,
                    serialization_ms=37.0,
                ),
                status="ok",
                outcome="complete",
                method="tools/call",
                tool_name="compute",
                arguments={
                    "statistic": "area",
                    "grid_path": "/lcrc/group/e3sm/mpas/x1.655362.grid.nc",
                    "sphere_radius": 6371000.0,
                },
                llm_decision={
                    "actor": "llm",
                    "tool_selected": "compute",
                    "available_tools_count": 10,
                    "intent": "Retry area computation with Earth radius in metres per refusal repair",
                    "reaction_to_step_id": refusal_step_id,
                    "reaction_to_seq": 4,
                    "arg_diff": {
                        "added": {"sphere_radius": 6371000.0},
                        "changed": {},
                        "removed": [],
                    },
                    "summary": "LLM read the server's refusal repair hint from step #4 and retried `compute()` adding `sphere_radius=6371000.0`.",
                },
                routing={
                    "venue": "hpc:chrysalis",
                    "mode": "remote",
                    "matched_prefix": "/lcrc/",
                    "backend": "globus_compute",
                    "reason": "grid_path starts with /lcrc/ (warm worker chr-0412 reused — 0 ms cold start)",
                },
                checks=[c_route, c_radius_ok],
                provenance={
                    "tool": "compute",
                    "venue": "hpc:chrysalis",
                    "uxarray_version": "2026.11.0",
                    "server_version": "2026.11.1",
                    "python_version": "3.12.10",
                },
                remote_meta={
                    "backend": "globus_compute",
                    "endpoint": "chrysalis",
                    "compute_id": "1a2b3c4d-0000-4000-8000-00000000c0de",
                    "worker_node": "chr-0412",
                },
                reasoning=[
                    "LLM applied repair from step #4: added sphere_radius=6371000.0.",
                    "Reused warm Chrysalis worker chr-0412 (0 ms cold start; 95 ms queue wait; 512 ms compute).",
                    "Computed surface area across 655,362 faces on Chrysalis without moving mesh files off LCRC.",
                    "Returned final compact JSON result (5.1006e14 m², physically_interpretable=True).",
                ],
                result_summary={
                    "status": "complete",
                    "outcome": "complete",
                    "physically_interpretable": True,
                    "n_face": 655362,
                    "total_area": 5.1006447e14,
                    "area_units": "m^2",
                },
                raw_result_excerpt={
                    "total_area": 5.1006447e14,
                    "mean_face_area": 7.7829e8,
                    "n_face": 655362,
                    "area_units": "m^2",
                    "status": "complete",
                    "outcome": "complete",
                },
                wire_request={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "compute",
                        "arguments": {
                            "statistic": "area",
                            "grid_path": "/lcrc/group/e3sm/mpas/x1.655362.grid.nc",
                            "sphere_radius": 6371000.0,
                        },
                    },
                },
                wire_response={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "result": {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": '{"status": "complete", "total_area": 5.1006447e14, "n_face": 655362, "area_units": "m^2"}',
                            }
                        ],
                    },
                },
            )
        )

    return rec.jsonl_path, rec.html_path
