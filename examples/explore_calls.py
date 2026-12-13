"""Exercise many MCP call types through `mcp-glassbox wrap` and report what each produced.

Covers tools (ok / isError / unknown tool / bad args), resources, prompts, images,
resource links, structured content, progress + logging notifications, parallel
calls, cancellation, large outputs, ping and completions.

    uv --directory /path/to/any/env-with-mcp run python examples/explore_calls.py [server ...]

Servers: everything, filesystem, github (needs `gh auth token`), uxarray.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

GLASSBOX = os.environ.get("MCP_GLASSBOX_BIN") or shutil.which("mcp-glassbox") or "mcp-glassbox"
WORK = Path(os.environ.get("EXPLORE_DIR") or tempfile.mkdtemp(prefix="glassbox_explore_"))

Op = Callable[[ClientSession], Awaitable[str]]


@dataclass
class Plan:
    key: str
    prompt: str
    command: list[str]
    ops: list[tuple[str, Op]]
    env: dict[str, str] = field(default_factory=dict)


def _short(res: Any) -> str:
    if isinstance(res, types.CallToolResult):
        kinds = [c.type for c in res.content]
        head = next((c.text for c in res.content if c.type == "text"), "")
        flag = "isError " if res.is_error else ""
        return f"{flag}{kinds} {' '.join(head.split())[:90]!r}"
    return type(res).__name__


def tool(name: str, args: dict[str, Any] | None = None, **kw: Any) -> Op:
    async def _op(s: ClientSession) -> str:
        return _short(await s.call_tool(name, args or {}, **kw))

    return _op


def parallel(*calls: tuple[str, dict[str, Any]]) -> Op:
    async def _op(s: ClientSession) -> str:
        rs = await asyncio.gather(*(s.call_tool(n, a) for n, a in calls))
        return f"{len(rs)} parallel: " + " | ".join(_short(r)[:50] for r in rs)

    return _op


def cancelled(name: str, args: dict[str, Any], after: float) -> Op:
    async def _op(s: ClientSession) -> str:
        try:
            await asyncio.wait_for(s.call_tool(name, args), timeout=after)
        except (asyncio.TimeoutError, TimeoutError):
            return f"client gave up after {after}s"
        return "finished before timeout"

    return _op


def with_progress(name: str, args: dict[str, Any]) -> Op:
    async def _op(s: ClientSession) -> str:
        seen: list[float] = []

        async def cb(p: float, total: float | None, msg: str | None) -> None:
            seen.append(p)

        r = await s.call_tool(name, args, progress_callback=cb)
        return f"{len(seen)} progress updates; {_short(r)}"

    return _op


def resource(uri: str) -> Op:
    async def _op(s: ClientSession) -> str:
        r = await s.read_resource(uri)  # type: ignore[arg-type]
        c = r.contents[0]
        size = len(getattr(c, "text", "") or getattr(c, "blob", ""))
        return f"{len(r.contents)} content(s), {c.mime_type}, {size} chars"

    return _op


def prompt(name: str, args: dict[str, str] | None = None) -> Op:
    async def _op(s: ClientSession) -> str:
        r = await s.get_prompt(name, args)
        return f"{len(r.messages)} message(s)"

    return _op


def listing(kind: str) -> Op:
    async def _op(s: ClientSession) -> str:
        r = await getattr(s, kind)()
        items = getattr(r, "tools", None) or getattr(r, "resources", None) or r.prompts
        return f"{len(items)} items"

    return _op


async def ping(s: ClientSession) -> str:
    await s.send_ping()
    return "pong"


def complete(prompt_name: str, arg: str, value: str) -> Op:
    async def _op(s: ClientSession) -> str:
        r = await s.complete(
            types.PromptReference(type="ref/prompt", name=prompt_name),
            {"name": arg, "value": value},
        )
        return f"completions={r.completion.values[:5]}"

    return _op


def plans() -> dict[str, Plan]:
    fsdir = WORK / "fs"
    (fsdir / "sub").mkdir(parents=True, exist_ok=True)
    (fsdir / "notes.md").write_text("# Notes\nHEALPix z3 has 768 faces.\n")
    (fsdir / "big.txt").write_text("\n".join(f"line {i} " + "x" * 80 for i in range(4000)))
    (fsdir / "sub" / "data.csv").write_text("lat,tas\n0,300\n60,260\n")

    data = Path(os.environ.get("GLASSBOX_DATA_DIR", "")).expanduser()
    grid, atmos = str(data / "healpix_z3_grid.nc"), str(data / "healpix_z3_atmos.nc")
    token = ""
    if shutil.which("gh"):
        token = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True).stdout
    gh_bin = os.environ.get("GITHUB_MCP_BIN", "github-mcp-server")
    repo = {"owner": "UXARRAY", "repo": "uxarray-mcp-server"}

    return {
        "everything": Plan(
            "everything",
            "Exercise every MCP feature the reference server offers.",
            ["npx", "-y", "@modelcontextprotocol/server-everything"],
            [
                ("ping", ping),
                ("tools/list", listing("list_tools")),
                ("echo", tool("echo", {"message": "hello glassbox"})),
                ("get-sum", tool("get-sum", {"a": 2, "b": 40})),
                ("structured content", tool("get-structured-content", {"location": "Chicago"})),
                ("tiny image", tool("get-tiny-image")),
                ("annotated error msg", tool("get-annotated-message", {"messageType": "error"})),
                ("resource links", tool("get-resource-links", {"count": 3})),
                (
                    "embedded resource",
                    tool("get-resource-reference", {"resourceType": "Text", "resourceId": 2}),
                ),
                (
                    "progress",
                    with_progress("trigger-long-running-operation", {"duration": 2, "steps": 4}),
                ),
                ("log notifications", tool("trigger-log-messages")),
                ("bad args", tool("get-sum", {"a": "two"})),
                ("unknown tool", tool("does-not-exist", {})),
                (
                    "parallel x3",
                    parallel(
                        ("get-sum", {"a": 1, "b": 1}),
                        ("echo", {"message": "p"}),
                        ("get-sum", {"a": 3, "b": 4}),
                    ),
                ),
                (
                    "cancelled",
                    cancelled("trigger-long-running-operation", {"duration": 6, "steps": 3}, 1.0),
                ),
                ("resources/list", listing("list_resources")),
                ("resource read", resource("demo://resource/static/document/features.md")),
                ("prompts/list", listing("list_prompts")),
                ("prompt get", prompt("args-prompt", {"city": "Lemont", "state": "IL"})),
                ("completion", complete("completable-prompt", "department", "E")),
                (
                    "gzip as resource",
                    tool("gzip-file-as-resource", {"name": "x.gz", "data": "aGk="}),
                ),
            ],
        ),
        "filesystem": Plan(
            "filesystem",
            "Inventory my scratch folder, read the notes, and save a summary file.",
            ["npx", "-y", "@modelcontextprotocol/server-filesystem", str(fsdir)],
            [
                ("allowed dirs", tool("list_allowed_directories")),
                ("tree", tool("directory_tree", {"path": str(fsdir)})),
                ("read text", tool("read_text_file", {"path": str(fsdir / "notes.md")})),
                (
                    "read multiple",
                    tool(
                        "read_multiple_files",
                        {"paths": [str(fsdir / "notes.md"), str(fsdir / "sub/data.csv")]},
                    ),
                ),
                ("large file", tool("read_text_file", {"path": str(fsdir / "big.txt")})),
                ("search", tool("search_files", {"path": str(fsdir), "pattern": "**/*.csv"})),
                ("outside sandbox", tool("read_text_file", {"path": "/etc/hosts"})),
                ("missing file", tool("read_text_file", {"path": str(fsdir / "nope.md")})),
                (
                    "write",
                    tool(
                        "write_file",
                        {"path": str(fsdir / "summary.md"), "content": "768 faces\n"},
                    ),
                ),
                (
                    "edit dry-run",
                    tool(
                        "edit_file",
                        {
                            "path": str(fsdir / "summary.md"),
                            "edits": [{"oldText": "768", "newText": "3072"}],
                            "dryRun": True,
                        },
                    ),
                ),
                ("file info", tool("get_file_info", {"path": str(fsdir / "summary.md")})),
            ],
        ),
        "github": Plan(
            "github",
            "What's open on UXARRAY/uxarray-mcp-server and what did Rob report?",
            [gh_bin, "stdio", "--read-only"],
            [
                ("get_me", tool("get_me")),
                ("list_issues", tool("list_issues", {**repo, "state": "OPEN", "perPage": 5})),
                (
                    "issue_read #209",
                    tool("issue_read", {**repo, "issue_number": 209, "method": "get"}),
                ),
                (
                    "issue comments",
                    tool("issue_read", {**repo, "issue_number": 207, "method": "get_comments"}),
                ),
                (
                    "search issues",
                    tool(
                        "search_issues",
                        {"query": "repo:UXARRAY/uxarray-mcp-server author:rljacob", "perPage": 5},
                    ),
                ),
                ("list PRs", tool("list_pull_requests", {**repo, "state": "open", "perPage": 5})),
                ("file contents", tool("get_file_contents", {**repo, "path": "README.md"})),
                ("directory", tool("get_file_contents", {**repo, "path": "src/uxarray_mcp"})),
                (
                    "latest release",
                    tool("get_latest_release", {"owner": "UXARRAY", "repo": "uxarray"}),
                ),
                ("404 repo", tool("list_issues", {"owner": "UXARRAY", "repo": "no-such-repo"})),
                ("missing arg", tool("issue_read", {**repo, "method": "get"})),
                ("write tool in read-only", tool("create_issue", {**repo, "title": "x"})),
                ("resource ui", resource("ui://github-mcp-server/get-me")),
            ],
            env={"GITHUB_PERSONAL_ACCESS_TOKEN": token.strip()},
        ),
        "uxarray": Plan(
            "uxarray",
            "Inspect the HEALPix mesh, list variables, and give me tas statistics.",
            ["uxarray-mcp", "serve"],
            [
                ("inspect", tool("inspect_dataset", {"grid_path": grid})),
                ("variables", tool("inspect_dataset", {"grid_path": grid, "data_path": atmos})),
                (
                    "zonal mean",
                    tool(
                        "compute",
                        {
                            "statistic": "zonal_mean",
                            "grid_path": grid,
                            "data_path": atmos,
                            "variable_name": "tas",
                        },
                    ),
                ),
                ("area refusal", tool("compute", {"statistic": "area", "grid_path": grid})),
                (
                    "area repaired",
                    tool(
                        "compute",
                        {"statistic": "area", "grid_path": grid, "sphere_radius": 6371000},
                    ),
                ),
                ("bad statistic", tool("compute", {"statistic": "mean", "grid_path": grid})),
                ("guide", tool("guide", {})),
                ("datasets", tool("list_datasets", {})),
                ("endpoint status", tool("endpoint", {"action": "status"})),
                ("missing file", tool("inspect_dataset", {"grid_path": "/nonexistent/grid.nc"})),
                (
                    "plot",
                    tool(
                        "plot",
                        {
                            "kind": "field",
                            "grid_path": grid,
                            "data_path": atmos,
                            "variable_name": "tas",
                        },
                    ),
                ),
                (
                    "parallel x2",
                    parallel(
                        ("inspect_dataset", {"grid_path": grid}),
                        ("inspect_dataset", {"grid_path": grid}),
                    ),
                ),
            ],
        ),
    }


async def run(plan: Plan) -> None:
    env = {**os.environ, **plan.env, "MCP_GLASSBOX_PROMPT": plan.prompt}
    params = StdioServerParameters(command=GLASSBOX, args=["wrap", "--", *plan.command], env=env)
    print(f"\n[{plan.key}] {plan.prompt}")
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w, read_timeout_seconds=120) as s:
            await s.initialize()
            for label, op in plan.ops:
                try:
                    out = await op(s)
                except Exception as exc:  # protocol errors surface here
                    out = f"EXC {type(exc).__name__}: {' '.join(str(exc).split())[:100]}"
                print(f"  {label:<24} {out}")


async def main(keys: list[str]) -> None:
    all_plans = plans()
    for k in keys or list(all_plans):
        await run(all_plans[k])
    print(f"\nscratch: {WORK}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
