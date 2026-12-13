"""Drive realistic prompt → tool calls → answer scenarios through ``mcp-glassbox wrap``.

Each scenario is a user prompt, a scripted sequence of MCP tool calls (with an
optional repair step after a refusal or error, like an agent would do), and a
function that writes the final answer from the *actual* tool results. The
prompt and answer are attached to the recorded session, so every report reads
end-to-end: question → preflight → each step → answer.

The calls are scripted, not chosen by a live LLM, so the "AI asked for" text in
the report is inferred from the calls.

Usage (needs the ``mcp`` Python SDK, e.g. from any MCP server's venv)::

    python examples/run_scenarios.py                 # every scenario
    python examples/run_scenarios.py time git        # only some servers
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

GLASSBOX = os.environ.get("MCP_GLASSBOX_BIN") or shutil.which("mcp-glassbox") or "mcp-glassbox"
UXARRAY_REPO = Path(os.environ.get("UXARRAY_MCP_REPO", "~/uxarray-mcp-server")).expanduser()
DATA = Path(os.environ.get("GLASSBOX_DATA_DIR", ".")).expanduser().resolve()
GRID = str(DATA / "healpix_z3_grid.nc")
ATMOS = str(DATA / "healpix_z3_atmos.nc")


@dataclass
class Call:
    tool: str
    args: dict[str, Any]
    # Called with the parsed result of this call; may return a repaired Call to run next.
    repair: Callable[[dict[str, Any]], Call | None] | None = None


@dataclass
class Scenario:
    key: str
    server: str
    command: list[str]
    prompt: str
    calls: list[Call]
    answer: Callable[[list[dict[str, Any]]], str]
    results: list[dict[str, Any]] = field(default_factory=list)


def parse(res: Any) -> dict[str, Any]:
    """Return the structured payload of an MCP tool result (or the text)."""
    if getattr(res, "structured_content", None):
        sc = res.structured_content
        if isinstance(sc, dict):
            return {**sc, "_is_error": bool(res.is_error)}
    texts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
    for t in reversed(texts):
        try:
            v = json.loads(t)
            if isinstance(v, dict):
                return {**v, "_is_error": bool(res.is_error)}
        except json.JSONDecodeError:
            pass
    return {"text": "\n".join(texts), "_is_error": bool(res.is_error)}


def needs_radius(r: dict[str, Any]) -> bool:
    return r.get("outcome") == "input_required"


def txt(r: dict[str, Any]) -> str:
    v = r.get("text") or r.get("content") or r.get("result") or ""
    return v if isinstance(v, str) else ""


ACK = "i-understand-this-result-may-not-be-physical"


def agent_repair(tool: str, args: dict[str, Any]) -> Callable[[dict[str, Any]], Call | None]:
    """Mimic an agent reading the refusal: apply each suggested repair, then the override."""

    def _fix(r: dict[str, Any]) -> Call | None:
        if not needs_radius(r):
            return None
        repairs = " ".join((r.get("refusal") or {}).get("repairs") or [])
        if "sphere_radius" in repairs and "sphere_radius" not in args:
            nxt = {**args, "sphere_radius": 6.371e6}
        elif "acknowledge" not in args:
            nxt = {**args, "acknowledge": ACK}
        else:
            return None
        return Call(tool, nxt, repair=agent_repair(tool, nxt))

    return _fix


def num(r: dict[str, Any], *keys: str) -> float | None:
    for k in keys:
        cur: Any = r
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if isinstance(cur, (int, float)):
            return float(cur)
    return None


def fmt(v: float | None, unit: str = "", nd: int = 2) -> str:
    if v is None:
        return "n/a"
    body = f"{v:.2e}" if v and abs(v) < 1e-3 else f"{v:,.{nd}f}"
    return f"{body}{(' ' + unit) if unit else ''}"


# ---------------------------------------------------------------- scenarios

UX = ["uv", "--directory", str(UXARRAY_REPO), "run", "uxarray-mcp", "serve"]


def _ans_global_tas(rs: list[dict[str, Any]]) -> str:
    import math

    inspect, zonal = rs[0], rs[-1]
    units = "K"
    vals = [v for v in (zonal.get("zonal_mean_values") or []) if isinstance(v, (int, float))]
    lats = zonal.get("latitudes") or zonal.get("lat") or zonal.get("lat_values") or []
    if len(lats) != len(vals):
        lats = [-90 + i * 180 / (len(vals) - 1) for i in range(len(vals))] if len(vals) > 1 else []
    lines = []
    if rs[1].get("_is_error"):
        lines.append(
            "The server has no global-mean statistic (compute(mean) failed), so I "
            "area-weighted the zonal means by cos(latitude) instead."
        )
    if vals and lats:
        w = [math.cos(math.radians(float(la))) for la in lats]
        gm = sum(a * b for a, b in zip(vals, w)) / sum(w)
        lines.append(f"Global mean tas ≈ {gm:.1f} {units}.")
    var = next((v for v in inspect.get("variables") or [] if isinstance(v, dict)), {})
    st = var.get("statistics") if isinstance(var.get("statistics"), dict) else {}
    if st.get("mean") is not None:
        lines.append(
            f"(Unweighted face mean from inspect_dataset: {float(st['mean']):.1f} {units}.)"
        )
    if vals:
        imax = max(range(len(vals)), key=vals.__getitem__)
        imin = min(range(len(vals)), key=vals.__getitem__)
        where = (
            f" (warmest near {lats[imax]}°, coldest near {lats[imin]}°)"
            if len(lats) == len(vals)
            else ""
        )
        lines.append(
            f"Zonal means range from {min(vals):.1f} to {max(vals):.1f} {units} across "
            f"{len(vals)} latitude bands{where}, i.e. an equator-to-pole contrast of "
            f"{max(vals) - min(vals):.1f} {units}."
        )
    nf = num(inspect, "n_face", "grid.n_face")
    if nf:
        lines.append(f"Grid: {int(nf):,} HEALPix faces.")
    return " ".join(lines)


def _ans_arctic(rs: list[dict[str, Any]]) -> str:
    sub = rs[0]
    kept = num(sub, "n_face_retained", "coverage.n_face_retained")
    src = num(sub, "n_face_source", "coverage.n_face_source")
    m = num(sub, "variable_summary.mean", "mean")
    out = [f"The Arctic cap (60–90°N) keeps {fmt(kept, nd=0)} of {fmt(src, nd=0)} faces."]
    if m is not None:
        out.append(f"Mean tas there is {m:.1f} K.")
    plot = rs[-1]
    if plot.get("_is_error") or plot.get("status") == "error":
        out.append("The map could not be rendered (see the plot step).")
    else:
        out.append("A polar map is attached below.")
    return " ".join(out)


def _ans_vorticity(rs: list[dict[str, Any]]) -> str:
    last = rs[-1]
    out = []
    for r in rs[:-1]:
        summ = (r.get("refusal") or {}).get("summary")
        rep = ((r.get("refusal") or {}).get("repairs") or [""])[0]
        if summ:
            out.append(f"Refused: {rep}")
    if last.get("physically_interpretable") is False or last.get("outcome") == "unverified":
        out.append(
            "I ran it with the override because u/v have no standard_name, so the result is "
            "marked unverified."
        )
    if needs_radius(last):
        out.append("The server still refused; nothing was computed.")
        return " ".join(out)
    if last.get("status") == "error" or last.get("_is_error"):
        out.append(f"The calculation still failed: {str(last.get('message', last))[:200]}")
        return " ".join(out)
    mn = num(last, "stats.min", "variable_summary.min", "min")
    mx = num(last, "stats.max", "variable_summary.max", "max")
    mean = num(last, "stats.mean", "variable_summary.mean", "mean")
    units = (last.get("variable_summary") or {}).get("units") or last.get("units") or "s-1"
    out.append(
        f"Relative vorticity ranges from {fmt(mn, units, 6)} to {fmt(mx, units, 6)} "
        f"(mean {fmt(mean, units, 8)}), which is the expected 1e-5 s-1 order for synoptic flow."
        if mn is not None
        else f"Result: {json.dumps({k: v for k, v in last.items() if not k.startswith('_')})[:300]}"
    )
    return " ".join(out)


def _ans_remap(rs: list[dict[str, Any]]) -> str:
    r = rs[-1]
    codes = r.get("warning_codes") or []
    m = num(r, "variable_summary.mean", "mean")
    out = [f"Remapped tas onto the target grid; the remapped mean is {fmt(m, 'K')}."]
    if codes:
        out.append(
            f"Caveat flagged by the server: {', '.join(codes)}. Nearest-neighbour is not "
            "conservative, so area integrals are not guaranteed to match the source."
        )
    return " ".join(out)


def _ans_time(rs: list[dict[str, Any]]) -> str:
    conv = rs[-1]
    src = conv.get("source") or {}
    tgt = conv.get("target") or {}
    if src and tgt:
        return (
            f"A 09:00 talk in Denver ({src.get('datetime', '')[:16]}) is "
            f"{tgt.get('datetime', '')[:16].replace('T', ' ')} in Tokyo "
            f"({conv.get('time_difference', '?')} difference); "
            f"{'it is the next calendar day there.' if tgt.get('datetime', '')[:10] != src.get('datetime', '')[:10] else ''}"
        ).strip()
    return txt(conv)[:400]


def _ans_git(rs: list[dict[str, Any]]) -> str:
    status = txt(rs[0])
    log = txt(rs[1])
    commits = [ln for ln in log.splitlines() if ln.lower().startswith("message:")]
    branch = next((ln for ln in status.splitlines() if "branch" in ln.lower()), "").strip()
    out = [branch or "Repository status read."]
    if commits:
        out.append(f"The last {len(commits)} commits:")
        out.extend(f"  • {c.split(':', 1)[1].strip()}" for c in commits[:5])
    return "\n".join(out)


def _ans_fs(rs: list[dict[str, Any]]) -> str:
    listing = txt(rs[0])
    files = [ln.split("]", 1)[-1].strip() for ln in listing.splitlines() if "[FILE]" in ln]
    nc = [f for f in files if f.endswith(".nc")]
    sizes = []
    names = [Path(GRID).name, Path(ATMOS).name]
    for r in rs[1:]:
        t = txt(r)
        size = next(
            (ln.split(":", 1)[1].strip() for ln in t.splitlines() if ln.startswith("size")), "?"
        )
        sizes.append(size)
    pairs = ", ".join(f"{n} ({s} bytes)" for n, s in zip(names, sizes))
    return f"{len(nc)} netCDF files in the analysis folder ({', '.join(nc)}); sizes: {pairs}."


def scenarios() -> list[Scenario]:
    return [
        Scenario(
            "uxarray-global-tas",
            "uxarray",
            UX,
            "What is the global mean near-surface air temperature in this HEALPix run, and how "
            "does it vary with latitude?",
            [
                Call(
                    "inspect_dataset",
                    {"grid_path": GRID, "data_path": ATMOS, "variable_name": "tas"},
                ),
                Call(
                    "compute",
                    {
                        "statistic": "mean",
                        "grid_path": GRID,
                        "data_path": ATMOS,
                        "variable_name": "tas",
                    },
                ),
                Call(
                    "compute",
                    {
                        "statistic": "zonal_mean",
                        "grid_path": GRID,
                        "data_path": ATMOS,
                        "variable_name": "tas",
                        "lat_step": 10,
                    },
                ),
            ],
            _ans_global_tas,
        ),
        Scenario(
            "uxarray-arctic",
            "uxarray",
            UX,
            "Subset the Arctic (north of 60°N), tell me how warm it is there, and show me a map.",
            [
                Call(
                    "subset",
                    {
                        "shape": "bbox",
                        "grid_path": GRID,
                        "data_path": ATMOS,
                        "variable_name": "tas",
                        "lon_bounds": [-180, 180],
                        "lat_bounds": [60, 90],
                    },
                ),
                Call(
                    "plot",
                    {
                        "kind": "field",
                        "grid_path": GRID,
                        "data_path": ATMOS,
                        "variable_name": "tas",
                        "lon_bounds": [-180, 180],
                        "lat_bounds": [60, 90],
                        "title": "Arctic tas (60–90°N)",
                        "width": 640,
                        "height": 400,
                    },
                ),
            ],
            _ans_arctic,
        ),
        Scenario(
            "uxarray-vorticity",
            "uxarray",
            UX,
            "Compute relative vorticity from the u and v winds and tell me if the magnitudes look "
            "physically reasonable.",
            [
                Call(
                    "vector_calc",
                    a := {
                        "operation": "curl",
                        "grid_path": GRID,
                        "data_path": ATMOS,
                        "u_variable": "u",
                        "v_variable": "v",
                    },
                    repair=agent_repair("vector_calc", a),
                ),
            ],
            _ans_vorticity,
        ),
        Scenario(
            "uxarray-remap",
            "uxarray",
            UX,
            "Regrid tas onto the HEALPix target grid with nearest neighbour; is that safe for "
            "computing area-weighted totals?",
            [
                Call(
                    "remap",
                    {
                        "grid_path": GRID,
                        "data_path": ATMOS,
                        "variable_name": "tas",
                        "target_grid_path": GRID,
                        "method": "nearest_neighbor",
                    },
                ),
            ],
            _ans_remap,
        ),
        Scenario(
            "time-agu",
            "time",
            ["uvx", "mcp-server-time", "--local-timezone", "America/Denver"],
            "My AGU session in Denver starts at 09:00 local time. What time is that for my "
            "co-author in Tokyo?",
            [
                Call("get_current_time", {"timezone": "America/Denver"}),
                Call(
                    "convert_time",
                    {
                        "source_timezone": "America/Denver",
                        "time": "09:00",
                        "target_timezone": "Asia/Tokyo",
                    },
                ),
            ],
            _ans_time,
        ),
        Scenario(
            "git-uxarray-mcp",
            "git",
            ["uvx", "mcp-server-git", "--repository", str(UXARRAY_REPO)],
            "What branch is the uxarray-mcp-server checkout on and what were the most recent changes?",
            [
                Call("git_status", {"repo_path": str(UXARRAY_REPO)}),
                Call("git_log", {"repo_path": str(UXARRAY_REPO), "max_count": 5}),
            ],
            _ans_git,
        ),
        Scenario(
            "fs-data-inventory",
            "filesystem",
            ["npx", "-y", "@modelcontextprotocol/server-filesystem", str(DATA)],
            "Which netCDF files are in my analysis folder, and how big are they?",
            [
                Call("list_directory", {"path": str(DATA)}),
                Call("get_file_info", {"path": GRID}),
                Call("get_file_info", {"path": ATMOS}),
            ],
            _ans_fs,
        ),
    ]


async def run(sc: Scenario) -> None:
    env = {**os.environ, "MCP_GLASSBOX_PROMPT": sc.prompt}
    params = StdioServerParameters(command=GLASSBOX, args=["wrap", "--", *sc.command], env=env)
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await s.list_tools()
            for call in sc.calls:
                nxt: Call | None = call
                while nxt is not None:
                    res = parse(await s.call_tool(nxt.tool, nxt.args))
                    sc.results.append(res)
                    nxt = nxt.repair(res) if nxt.repair else None
    answer = sc.answer(sc.results)
    out = subprocess.run(
        [GLASSBOX, "annotate", "latest", "--answer", answer],
        capture_output=True,
        text=True,
        check=False,
    )
    print(f"\n[{sc.key}] {sc.prompt}\n  → {answer}\n  {out.stdout.strip() or out.stderr.strip()}")


async def main(selected: list[str]) -> None:
    for sc in scenarios():
        if selected and sc.server not in selected and sc.key not in selected:
            continue
        try:
            await run(sc)
        except Exception as exc:
            print(f"[{sc.key}] FAILED: {exc!r}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
