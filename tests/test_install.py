"""Tests for `mcp-glassbox install` config rewriting."""

from __future__ import annotations

import argparse
import io
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from mcp_glassbox import install
from mcp_glassbox.install import (
    InstallError,
    add_install_parser,
    cmd_install,
    run_install,
    unwrap_argv,
)

WRAPPER = ["/opt/bin/mcp-glassbox"]
PREFIX = [*WRAPPER, "wrap", "--"]
NOW = datetime(2026, 12, 13, 9, 30, 0)


def _write(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _split_config(top: str = "mcpServers", stdio_type: str | None = None) -> dict[str, Any]:
    local: dict[str, Any] = {"command": "uvx", "args": ["uxarray-mcp", "serve"]}
    if stdio_type:
        local = {"type": stdio_type, **local}
    return {
        "theme": "dark",
        top: {
            "local": {**local, "env": {"TOKEN": "x"}},
            "bare": {"command": "my-server"},
            "remote": {"type": "http", "url": "https://example.com/mcp"},
            "legacy-remote": {"url": "https://example.com/sse"},
        },
        "zzz_trailing": [1, 2, 3],
    }


def _opencode_v1() -> dict[str, Any]:
    return {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            "local": {
                "type": "local",
                "command": ["uvx", "uxarray-mcp", "serve"],
                "environment": {"A": "1"},
                "enabled": True,
            },
            "bare": {"type": "local", "command": ["my-server"]},
            "remote": {"type": "remote", "url": "https://example.com/mcp"},
        },
        "model": "x/y",
    }


def _opencode_v2() -> dict[str, Any]:
    return {"$schema": "https://opencode.ai/config.json", "mcp": {"servers": _opencode_v1()["mcp"]}}


def _servers(client: str, data: dict[str, Any]) -> dict[str, Any]:
    if client == "vscode":
        return data["servers"]
    if client == "opencode":
        mcp = data["mcp"]
        return mcp["servers"] if "servers" in mcp else mcp
    return data["mcpServers"]


CASES = [
    ("claude-desktop", "claude_desktop_config.json", lambda: _split_config()),
    ("cursor", "mcp.json", lambda: _split_config()),
    ("antigravity", "mcp_config.json", lambda: _split_config()),
    ("claude-code", ".mcp.json", lambda: _split_config()),
    ("vscode", "mcp.json", lambda: _split_config("servers", stdio_type="stdio")),
    ("opencode", "opencode.json", _opencode_v1),
    ("opencode", "opencode.json", _opencode_v2),
]
IDS = [
    "claude-desktop",
    "cursor",
    "antigravity",
    "claude-code",
    "vscode",
    "opencode-v1",
    "opencode-v2",
]


@pytest.mark.parametrize(("client", "filename", "factory"), CASES, ids=IDS)
def test_wrap_rewrap_uninstall_roundtrip(
    tmp_path: Path, client: str, filename: str, factory: Any
) -> None:
    original = factory()
    cfg = _write(tmp_path / filename, original)
    original_text = cfg.read_text(encoding="utf-8")

    res = run_install(client, cfg, all_servers=True, wrapper=WRAPPER, now=NOW)
    assert res.changed
    assert res.backup is not None and res.backup.exists()
    assert res.backup.read_text(encoding="utf-8") == original_text
    assert res.backup.parent == cfg.parent
    assert "20261213-093000" in res.backup.name

    data = _read(cfg)
    servers = _servers(client, data)
    if client == "opencode":
        assert servers["local"]["command"] == [*PREFIX, "uvx", "uxarray-mcp", "serve"]
        assert servers["bare"]["command"] == [*PREFIX, "my-server"]
        assert servers["local"]["environment"] == {"A": "1"}
    else:
        assert servers["local"]["command"] == WRAPPER[0]
        assert servers["local"]["args"] == ["wrap", "--", "uvx", "uxarray-mcp", "serve"]
        assert servers["bare"]["args"] == ["wrap", "--", "my-server"]
        assert servers["local"]["env"] == {"TOKEN": "x"}
        assert servers["legacy-remote"] == _servers(client, original)["legacy-remote"]
    assert servers["remote"] == _servers(client, original)["remote"]
    assert list(data) == list(original)
    assert any("remote" in m and m.startswith("skip") for m in res.messages)

    wrapped_text = cfg.read_text(encoding="utf-8")
    again = run_install(client, cfg, all_servers=True, wrapper=["uvx", "mcp-glassbox"], now=NOW)
    assert not again.changed
    assert again.backup is None
    assert cfg.read_text(encoding="utf-8") == wrapped_text
    assert any("already wrapped" in m for m in again.messages)

    undo = run_install(client, cfg, all_servers=True, uninstall=True, wrapper=WRAPPER)
    assert undo.changed
    assert _read(cfg) == original
    assert cfg.read_text(encoding="utf-8") == original_text


def test_single_server_selection(tmp_path: Path) -> None:
    cfg = _write(tmp_path / "mcp.json", _split_config())
    res = run_install("cursor", cfg, servers=["bare"], wrapper=WRAPPER)
    data = _read(cfg)
    assert data["mcpServers"]["bare"]["args"] == ["wrap", "--", "my-server"]
    assert data["mcpServers"]["local"]["command"] == "uvx"
    assert len(res.messages) == 1


def test_requires_server_or_all_and_rejects_unknown(tmp_path: Path) -> None:
    cfg = _write(tmp_path / "mcp.json", _split_config())
    with pytest.raises(InstallError, match="--server NAME or --all"):
        run_install("cursor", cfg, wrapper=WRAPPER)
    with pytest.raises(InstallError, match="Unknown server"):
        run_install("cursor", cfg, servers=["nope"], wrapper=WRAPPER)


def test_claude_code_project_scoped_servers(tmp_path: Path) -> None:
    original = {
        "numStartups": 3,
        "mcpServers": {"u": {"type": "stdio", "command": "a", "args": ["-v"]}},
        "projects": {
            "C:\\Users\\me\\proj": {"mcpServers": {"p": {"command": "b", "args": ["x"]}}},
            "/home/me/other": {"allowedTools": []},
        },
    }
    cfg = _write(tmp_path / ".claude.json", original)
    run_install("claude-code", cfg, all_servers=True, wrapper=WRAPPER)
    data = _read(cfg)
    assert data["mcpServers"]["u"]["args"] == ["wrap", "--", "a", "-v"]
    assert data["projects"]["C:\\Users\\me\\proj"]["mcpServers"]["p"]["args"] == [
        "wrap",
        "--",
        "b",
        "x",
    ]
    run_install("claude-code", cfg, all_servers=True, uninstall=True, wrapper=WRAPPER)
    assert _read(cfg) == original


@pytest.mark.parametrize("filename", ["mcp.json", "opencode.jsonc"])
@pytest.mark.parametrize(
    "body",
    [
        '{\n  // line comment\n  "servers": {"a": {"type": "stdio", "command": "x"}}\n}\n',
        '{\n  /* block */ "servers": {"a": {"type": "stdio", "command": "x"}}\n}\n',
    ],
)
def test_jsonc_refused_without_touching_file(tmp_path: Path, filename: str, body: str) -> None:
    cfg = tmp_path / filename
    cfg.write_text(body, encoding="utf-8")
    with pytest.raises(InstallError, match="comments"):
        run_install("vscode", cfg, all_servers=True, wrapper=WRAPPER)
    assert cfg.read_text(encoding="utf-8") == body
    assert list(tmp_path.iterdir()) == [cfg]


def test_slashes_inside_strings_are_not_comments(tmp_path: Path) -> None:
    data = {"servers": {"a": {"type": "stdio", "command": "x", "args": ["https://h//p/*q*/"]}}}
    cfg = _write(tmp_path / "mcp.json", data)
    res = run_install("vscode", cfg, all_servers=True, wrapper=WRAPPER)
    assert res.changed


def test_trailing_comma_refused(tmp_path: Path) -> None:
    cfg = tmp_path / "opencode.json"
    cfg.write_text('{"mcp": {"a": {"type": "local", "command": ["x"],},}}', encoding="utf-8")
    with pytest.raises(InstallError, match="not strict JSON"):
        run_install("opencode", cfg, all_servers=True, wrapper=WRAPPER)


def test_dry_run_prints_diff_and_writes_nothing(tmp_path: Path) -> None:
    cfg = _write(tmp_path / "mcp.json", _split_config())
    before = cfg.read_text(encoding="utf-8")
    res = run_install("cursor", cfg, all_servers=True, dry_run=True, wrapper=WRAPPER)
    assert res.changed and res.backup is None
    assert res.diff.startswith("---")
    assert '+      "command": "/opt/bin/mcp-glassbox"' in res.diff
    assert cfg.read_text(encoding="utf-8") == before
    assert list(tmp_path.iterdir()) == [cfg]


def test_preserves_indent_crlf_and_unicode(tmp_path: Path) -> None:
    data = {"mcpServers": {"ü": {"command": "x", "args": ["é"]}}}
    text = json.dumps(data, indent=4, ensure_ascii=False).replace("\n", "\r\n") + "\r\n"
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_bytes(text.encode("utf-8"))
    run_install("claude-desktop", cfg, all_servers=True, wrapper=WRAPPER)
    raw = cfg.read_bytes().decode("utf-8")
    assert "\r\n" in raw and "\n" not in raw.replace("\r\n", "")
    assert '\r\n    "mcpServers"' in raw
    assert "é" in raw
    run_install("claude-desktop", cfg, all_servers=True, uninstall=True, wrapper=WRAPPER)
    assert cfg.read_bytes().decode("utf-8") == text


def test_backup_names_do_not_collide(tmp_path: Path) -> None:
    cfg = _write(tmp_path / "mcp.json", _split_config())
    a = run_install("cursor", cfg, all_servers=True, wrapper=WRAPPER, now=NOW)
    b = run_install("cursor", cfg, all_servers=True, uninstall=True, wrapper=WRAPPER, now=NOW)
    assert a.backup and b.backup and a.backup != b.backup
    assert a.backup.exists() and b.backup.exists()


def test_missing_config_errors(tmp_path: Path) -> None:
    with pytest.raises(InstallError, match="not found"):
        run_install("cursor", tmp_path / "nope.json", all_servers=True, wrapper=WRAPPER)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["mcp-glassbox", "wrap", "--", "a", "b"], ["a", "b"]),
        (["C:\\Tools\\mcp-glassbox.EXE", "wrap", "--", "a"], ["a"]),
        (["/x/mcp-glassbox", "--trace-dir", "/t", "wrap", "--open", "--", "a"], ["a"]),
        (["uvx", "mcp-glassbox", "wrap", "--", "a"], ["a"]),
        (["uvx", "--from", ".", "mcp-glassbox", "wrap", "--", "a"], ["a"]),
        (["uvx", "mcp-glassbox@0.2", "wrap", "--", "a"], ["a"]),
        (["uv", "tool", "run", "mcp-glassbox", "wrap", "--", "a"], ["a"]),
        (["uvx", "other", "wrap", "--", "a"], None),
        (["mcp-glassbox", "wrap"], None),
        (["node", "server.js"], None),
        ([], None),
    ],
)
def test_unwrap_argv(argv: list[str], expected: list[str] | None) -> None:
    assert unwrap_argv(argv) == expected


def test_find_wrapper_prefers_absolute_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    exe = tmp_path / "mcp-glassbox"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(install.shutil, "which", lambda name: str(exe))
    (path,) = install.find_wrapper()
    assert Path(path).is_absolute()
    monkeypatch.setattr(install.shutil, "which", lambda name: None)
    assert install.find_wrapper() == ["uvx", "mcp-glassbox"]


def test_default_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr(install, "_home", lambda: home)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    monkeypatch.setattr(install.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert install.default_config_path("claude-desktop", "user") == (
        tmp_path / "Roaming" / "Claude" / "claude_desktop_config.json"
    )
    assert install.default_config_path("vscode", "user") == (
        tmp_path / "Roaming" / "Code" / "User" / "mcp.json"
    )

    monkeypatch.setattr(install.sys, "platform", "darwin")
    assert install.default_config_path("claude-desktop", "user") == (
        home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    )

    monkeypatch.setattr(install.sys, "platform", "linux")
    assert install.default_config_path("claude-desktop", "user") == (
        home / ".config" / "Claude" / "claude_desktop_config.json"
    )
    assert install.default_config_path("cursor", "user") == home / ".cursor" / "mcp.json"
    assert install.default_config_path("antigravity", "user") == (
        home / ".gemini" / "config" / "mcp_config.json"
    )
    assert install.default_config_path("claude-code", "user") == home / ".claude.json"
    assert install.default_config_path("opencode", "user") == (
        home / ".config" / "opencode" / "opencode.json"
    )

    proj = tmp_path / "proj"
    assert install.default_config_path("cursor", "project", proj) == proj / ".cursor" / "mcp.json"
    assert install.default_config_path("antigravity", "project", proj) == (
        proj / ".agents" / "mcp_config.json"
    )
    assert install.default_config_path("vscode", "project", proj) == proj / ".vscode" / "mcp.json"
    assert install.default_config_path("claude-code", "project", proj) == proj / ".mcp.json"
    (proj / ".opencode").mkdir(parents=True)
    (proj / ".opencode" / "opencode.jsonc").write_text("{}", encoding="utf-8")
    assert install.default_config_path("opencode", "project", proj) == (
        proj / ".opencode" / "opencode.jsonc"
    )
    with pytest.raises(InstallError):
        install.default_config_path("claude-desktop", "project", proj)


def test_antigravity_skips_legacy_server_url(tmp_path: Path) -> None:
    cfg = _write(
        tmp_path / "mcp_config.json",
        {
            "mcpServers": {
                "local": {"command": "uvx", "args": ["mcp-server-time"]},
                "remote_legacy": {"serverUrl": "https://mcp.example.com/mcp"},
            }
        },
    )
    res = run_install("antigravity", cfg, all_servers=True, wrapper=WRAPPER, now=NOW)
    assert res.changed
    data = _read(cfg)
    assert data["mcpServers"]["local"]["command"] == WRAPPER[0]
    assert data["mcpServers"]["remote_legacy"] == {"serverUrl": "https://mcp.example.com/mcp"}


def _parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--trace-dir", default=None)
    add_install_parser(p.add_subparsers(dest="subcommand", required=True))
    return p.parse_args(argv)


def test_cli_entrypoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(install, "find_wrapper", lambda: WRAPPER)
    cfg = _write(tmp_path / "mcp.json", _split_config())
    before = cfg.read_text(encoding="utf-8")

    out = io.StringIO()
    args = _parse(["install", "cursor", "--all", "--config", str(cfg), "--dry-run"])
    assert args.func is cmd_install
    assert cmd_install(args, out) == 0
    assert "+++" in out.getvalue()
    assert cfg.read_text(encoding="utf-8") == before

    out = io.StringIO()
    assert (
        cmd_install(_parse(["install", "cursor", "--server", "local", "--config", str(cfg)]), out)
        == 0
    )
    assert "Backup" in out.getvalue()
    assert _read(cfg)["mcpServers"]["local"]["command"] == WRAPPER[0]

    out = io.StringIO()
    args = _parse(["install", "cursor", "--all", "--uninstall", "--config", str(cfg)])
    assert cmd_install(args, out) == 0
    assert cfg.read_text(encoding="utf-8") == before


def test_cli_errors_return_nonzero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = tmp_path / "mcp.json"
    cfg.write_text('{\n  // c\n  "servers": {}\n}\n', encoding="utf-8")
    assert cmd_install(_parse(["install", "vscode", "--all", "--config", str(cfg)])) == 1
    assert "comments" in capsys.readouterr().err


def test_cli_trace_dir_is_forwarded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(install, "find_wrapper", lambda: WRAPPER)
    cfg = _write(tmp_path / "mcp.json", _split_config())
    args = _parse(["--trace-dir", "T", "install", "cursor", "--all", "--config", str(cfg)])
    assert cmd_install(args, io.StringIO()) == 0
    assert _read(cfg)["mcpServers"]["bare"]["args"] == [
        "--trace-dir",
        "T",
        "wrap",
        "--",
        "my-server",
    ]
    args = _parse(["install", "cursor", "--all", "--uninstall", "--config", str(cfg)])
    assert cmd_install(args, io.StringIO()) == 0
    assert _read(cfg)["mcpServers"]["bare"] == {"command": "my-server"}
