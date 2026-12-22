"""Generic extraction, retry linking, artifacts, plugins, annotate and diff."""

from __future__ import annotations

import base64
import json
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from mcp_glassbox import extractors
from mcp_glassbox.cli import main
from mcp_glassbox.diff import diff_sessions
from mcp_glassbox.extract import _smart_tool_title, extract_tool_call
from mcp_glassbox.history import HistoryStore
from mcp_glassbox.recorder import TraceRecorder
from mcp_glassbox.schema import TraceSession, TraceStep, load_session_jsonl
from mcp_glassbox.textutil import clean_error_message

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode()


@pytest.fixture(autouse=True)
def _fresh_registry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MCP_GLASSBOX_EXTRACTORS", raising=False)
    monkeypatch.delenv("MCP_GLASSBOX_EXTRACTORS_DISABLE", raising=False)
    extractors.reset()
    yield
    extractors.reset()


def _text(obj: Any, *, is_error: bool = False) -> dict[str, Any]:
    body = obj if isinstance(obj, str) else json.dumps(obj)
    return {"content": [{"type": "text", "text": body}], "isError": is_error}


def _call(
    session: TraceSession, tool: str, args: dict[str, Any], result: dict[str, Any]
) -> TraceStep:
    step = TraceStep(
        step_id=f"st_{len(session.steps)}",
        seq=len(session.steps) + 1,
        phase="execution",
        kind="tool_call",
        lane="server",
        title=tool,
        tool_name=tool,
        duration_ms=12.0,
    )
    extract_tool_call(session, step, args, result, None)
    session.steps.append(step)
    return step


def test_clean_error_message_handles_globus_tuple_and_truncation() -> None:
    raw = (
        "Remote execution failed on chrysalis: ('POST', 'https://compute.api.globus.org/v3/x', "
        "'Bearer', 409, 'RESOURCE_CONFLICT', 'Endpoint 0b1c2d3e-0000-4000-8000-123456789abc is offline')"
    )
    msg = clean_error_message(raw)
    assert msg.startswith("chrysalis: HTTP 409 RESOURCE_CONFLICT")
    assert "Bearer" not in msg and "0b1c2d3e" not in msg
    assert len(clean_error_message("x" * 500, max_len=40)) <= 41


def test_generic_titles_for_non_scientific_servers() -> None:
    assert _smart_tool_title("convert_time", {"source_timezone": "America/Denver"}) == (
        "convert_time(America/Denver)"
    )
    assert _smart_tool_title(
        "git_log", {"repo_path": "/Users/someone/projects/my-repo", "max_count": 5}
    ) == ("git_log(my-repo)")
    assert _smart_tool_title("compute", {"statistic": "area", "variable_name": "tas"}) == (
        "compute(area, tas)"
    )
    assert (
        _smart_tool_title(
            "searchConfluence",
            {"cloudId": "bdb6cde1-120b-4dc5-b940-dddb4580d2a5", "cql": 'title ~ "SimBoard"'},
        )
        == 'searchConfluence(title ~ "SimBoard")'
    )
    assert (
        _smart_tool_title(
            "getConfluenceContent",
            {"cloudId": "bdb6cde1-120b-4dc5-b940-dddb4580d2a5", "contentId": "6866895239"},
        )
        == "getConfluenceContent(6866895239)"
    )


def test_text_only_result_is_ok_with_preview() -> None:
    sess = TraceSession(session_id="s", transport="stdio")
    st = _call(
        sess, "git_status", {"repo_path": "/x/repo"}, _text("Repository status:\nOn branch main")
    )
    assert st.status == "ok"
    assert "Repository status:" in st.summary
    assert st.result_summary["lines"] == 2
    assert st.routing.get("extractors") in ([], None)


def test_is_error_and_payload_status_map_to_step_status() -> None:
    sess = TraceSession(session_id="s", transport="stdio")
    assert _call(sess, "t", {"a": 1}, _text("boom", is_error=True)).status == "error"
    assert _call(sess, "t2", {"a": 1}, _text({"status": "partial"})).status == "warning"


def test_scientific_refusal_retry_and_warning() -> None:
    sess = TraceSession(session_id="s", transport="stdio")
    args = {"operation": "curl", "grid_path": "/g.nc", "u_variable": "u"}
    refusal = {
        "outcome": "input_required",
        "refusal": {"summary": "refused", "repairs": ["Pass sphere_radius"]},
    }
    first = _call(sess, "vector_calc", args, _text(refusal))
    assert first.status == "refusal"
    assert "scientific" in first.routing["extractors"]
    second = _call(
        sess,
        "vector_calc",
        {**args, "sphere_radius": 6.371e6},
        _text({"outcome": "complete", "warning_codes": ["X_WARN"]}),
    )
    assert second.caused_by_step_id == first.step_id
    assert second.status == "warning" and second.warning_codes == ["X_WARN"]


def test_retry_not_linked_for_different_file_or_operation() -> None:
    sess = TraceSession(session_id="s", transport="stdio")
    _call(sess, "inspect", {"path": "/a.nc"}, _text("missing", is_error=True))
    other_file = _call(sess, "inspect", {"path": "/b.nc"}, _text({"ok": True}))
    assert other_file.caused_by_step_id is None

    _call(sess, "compute", {"statistic": "mean", "v": "tas"}, _text("x", is_error=True))
    other_stat = _call(sess, "compute", {"statistic": "zonal_mean", "v": "tas"}, _text({}))
    assert other_stat.caused_by_step_id is None


def test_retry_linked_when_error_named_the_new_value() -> None:
    sess = TraceSession(session_id="s", transport="stdio")
    _call(sess, "read_note", {"id": "q"}, _text("No note 'q'. Try 'n-2'.", is_error=True))
    fixed = _call(sess, "read_note", {"id": "n-2"}, _text("ok"))
    assert fixed.caused_by_step_id is not None
    # A value that only appears inside a longer token is not a suggestion.
    sess2 = TraceSession(session_id="s2", transport="stdio")
    _call(sess2, "read_note", {"id": "q"}, _text("No note 'q'; see n-22.", is_error=True))
    other = _call(sess2, "read_note", {"id": "n-2"}, _text("ok"))
    assert other.caused_by_step_id is None


def test_image_artifacts_never_land_in_jsonl(tmp_path: Path) -> None:
    rec = TraceRecorder(trace_dir=tmp_path, auto_render=False)
    step = TraceStep(
        step_id="st_img",
        seq=1,
        phase="execution",
        kind="tool_call",
        lane="server",
        title="plot",
        tool_name="plot",
    )
    result = {"content": [{"type": "image", "data": PNG, "mimeType": "image/png"}]}
    extract_tool_call(rec.session, step, {"kind": "field"}, result, None)
    rec.add_step(step)
    rec.finalize()
    assert PNG not in rec.jsonl_path.read_text(encoding="utf-8")
    files = list((tmp_path / "artifacts" / rec.session.session_id).iterdir())
    assert len(files) == 1 and files[0].suffix == ".png"
    loaded = load_session_jsonl(rec.jsonl_path)
    assert loaded.steps[0].artifacts[0]["src"].startswith("../artifacts/")


class _Flaky(extractors.Extractor):
    name = "flaky"

    def matches(self, ctx: extractors.ToolCallContext) -> bool:
        return True

    def enrich(self, ctx: extractors.ToolCallContext) -> None:
        raise RuntimeError("plugin bug")


def test_plugin_via_env_and_exception_is_contained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "gb_plugin.py").write_text(
        textwrap.dedent(
            """
            from mcp_glassbox.extractors import Extractor

            class Weather(Extractor):
                name = "weather"
                def matches(self, ctx):
                    return ctx.step.tool_name == "forecast"
                def title(self, tool_name, arguments):
                    return f"forecast @ {arguments.get('city')}" if tool_name == "forecast" else None
                def enrich(self, ctx):
                    ctx.step.reasoning.append("weather plugin ran")
            """
        )
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("MCP_GLASSBOX_EXTRACTORS", "gb_plugin:Weather")
    monkeypatch.setenv("MCP_GLASSBOX_EXTRACTORS_DISABLE", "scientific")
    extractors.register(_Flaky())
    names = [e.name for e in extractors.active_extractors()]
    assert "weather" in names and "scientific" not in names

    sess = TraceSession(session_id="s", transport="stdio")
    st = _call(sess, "forecast", {"city": "Boulder"}, _text({"temp_c": 3}))
    assert st.title == "forecast @ Boulder"
    assert "weather plugin ran" in st.reasoning
    assert any("flaky" in r for r in st.reasoning)
    assert st.status == "ok"
    sys.modules.pop("gb_plugin", None)


def test_annotate_survives_finalize_and_is_searchable(tmp_path: Path, capsys) -> None:
    rec = TraceRecorder(trace_dir=tmp_path, server_name="time", auto_render=True)
    rec.set_prompt("What time is 09:00 Denver in Tokyo?")
    HistoryStore(tmp_path).upsert_session(rec.session)
    assert (
        main(["--trace-dir", str(tmp_path), "annotate", "latest", "--answer", "01:00 next day"])
        == 0
    )
    rec.finalize()
    loaded = load_session_jsonl(rec.jsonl_path)
    assert loaded.final_answer == "01:00 next day"
    assert loaded.user_prompt.startswith("What time")
    assert "01:00 next day" in rec.html_path.read_text(encoding="utf-8")
    store = HistoryStore(tmp_path)
    assert store.list_sessions(query="tokyo")


def test_diff_sessions_and_cli(tmp_path: Path, capsys) -> None:
    def make(status_payload: dict[str, Any]) -> TraceRecorder:
        rec = TraceRecorder(trace_dir=tmp_path, auto_render=False)
        scratch = TraceSession(session_id="tmp", transport="stdio")
        rec.add_step(_call(scratch, "compute", {"statistic": "area"}, _text(status_payload)))
        rec.finalize()
        return rec

    a = make({"outcome": "input_required", "refusal": {"repairs": ["r"]}})
    b = make({"outcome": "complete", "total_area": 12.5})
    d = diff_sessions(a.session, b.session)
    assert d["baseline"]["session_id"] == a.session.session_id
    out = tmp_path / "d.html"
    assert (
        main(
            [
                "--trace-dir",
                str(tmp_path),
                "diff",
                str(a.jsonl_path),
                str(b.jsonl_path),
                "-o",
                str(out),
            ]
        )
        == 0
    )
    assert out.exists() and "<html" in out.read_text(encoding="utf-8").lower()


def test_prune_missing(tmp_path: Path) -> None:
    rec = TraceRecorder(trace_dir=tmp_path)
    rec.finalize()
    store = HistoryStore(tmp_path)
    store.upsert_session(rec.session)
    rec.html_path.unlink()
    rec.jsonl_path.unlink()
    assert store.prune_missing() >= 1
    assert not store.list_sessions()


def test_guess_server_name_skips_launchers() -> None:
    from mcp_glassbox.proxy_stdio import _guess_server_name

    assert _guess_server_name(["uvx", "mcp-server-time"]) == "mcp-server-time"
    assert (
        _guess_server_name(["npx", "-y", "@modelcontextprotocol/server-filesystem", "/d"])
        == "server-filesystem"
    )
    assert _guess_server_name(["/usr/bin/uxarray-mcp", "serve"]) == "uxarray-mcp"


def test_repo_and_scalar_titles() -> None:
    assert (
        _smart_tool_title("get_issue", {"owner": "UXARRAY", "repo": "uxarray", "issue_number": 7})
        == "get_issue(UXARRAY/uxarray#7)"
    )
    assert (
        _smart_tool_title("get_file", {"owner": "o", "repo": "r", "path": "docs/a/README.md"})
        == "get_file(o/r:docs/a/README.md)"
    )
    assert _smart_tool_title("get-sum", {"a": 2, "b": 40}) == "get-sum(a=2, b=40)"


def test_structured_result_headline() -> None:
    from mcp_glassbox.extract import _headline

    assert _headline({"n_face": 768, "closed": True, "name": "healpix", "extra": 1}) == (
        "n_face=768, closed=True, name=healpix"
    )
    assert _headline({"blob": "x" * 200, "rows": []}) == ""
    assert _headline({"status": "complete", "outcome": "complete", "n_face": 768}) == ("n_face=768")


def test_preflight_only_reads_uxarray_config_for_uxarray(tmp_path: Path, monkeypatch) -> None:
    from mcp_glassbox.probes import discover_config_files
    from mcp_glassbox.proxy_stdio import _is_uxarray

    for var in ("MCP_GLASSBOX_CONFIG", "MCP_TRACE_CONFIG", "UXARRAY_MCP_CONFIG"):
        monkeypatch.delenv(var, raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("hpc: {}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("UXARRAY_MCP_CONFIG", str(cfg))
    assert discover_config_files(uxarray=False) == []
    assert discover_config_files(uxarray=True) == [cfg]
    assert _is_uxarray(["uv", "run", "uxarray-mcp", "serve"])
    assert not _is_uxarray(["npx", "-y", "@modelcontextprotocol/server-everything"])
    monkeypatch.setenv("MCP_GLASSBOX_CONFIG", str(cfg))
    assert _is_uxarray(["npx", "server-everything"])
