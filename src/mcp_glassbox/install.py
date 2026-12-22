"""Rewrite MCP client configs so stdio servers run through ``mcp-glassbox wrap``.

Supported clients and the JSON shapes they use::

    claude-desktop  {"mcpServers": {name: {"command": str, "args": [...], "env": {...}}}}
    cursor          {"mcpServers": {...}}                       (same entry shape)
    antigravity     {"mcpServers": {...}}                       (same entry shape)
    claude-code     {"mcpServers": {...}, "projects": {path: {"mcpServers": {...}}}}
    vscode          {"servers": {name: {"type": "stdio", "command": str, "args": [...]}}}
    opencode        {"mcp": {name: {"type": "local", "command": [...]}}}          (V1)
                    {"mcp": {"servers": {name: {"type": "local", "command": [...]}}}}  (V2)

Only ``command``/``args`` values are touched; every other key, and key order, is preserved.
Wrapping is idempotent and ``--uninstall`` restores the original command.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

CLIENTS = ("claude-desktop", "cursor", "antigravity", "vscode", "opencode", "claude-code")
CLIENT_ALIASES = {
    "claude": "claude-desktop",
    "agy": "antigravity",
    "code": "vscode",
    "vs-code": "vscode",
}
REMOTE_TYPES = {"http", "sse", "ws", "streamable-http", "streamablehttp", "remote"}
_EXE_SUFFIXES = (".exe", ".cmd", ".bat", ".ps1")


class InstallError(Exception):
    """A user-facing error: bad config, missing file, unsupported content."""


# --------------------------------------------------------------------------- paths


def _home() -> Path:
    return Path.home()


def _xdg_config() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return Path(xdg) if xdg else _home() / ".config"


def _appdata() -> Path:
    appdata = os.environ.get("APPDATA")
    return Path(appdata) if appdata else _home() / "AppData" / "Roaming"


def _platform_app_dir(app: str) -> Path:
    """Per-user application-support directory used by Electron apps (Claude, VS Code)."""
    if sys.platform == "win32":
        return _appdata() / app
    if sys.platform == "darwin":
        return _home() / "Library" / "Application Support" / app
    return _xdg_config() / app


def _first_existing(candidates: list[Path]) -> Path:
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


def default_config_path(client: str, scope: str, cwd: Path | None = None) -> Path:
    """Return the config file a client reads for the given scope (``user``/``project``)."""
    cwd = cwd or Path.cwd()
    if client == "claude-desktop":
        if scope == "project":
            raise InstallError("Claude Desktop has no project-scoped config; use --scope user.")
        return _platform_app_dir("Claude") / "claude_desktop_config.json"
    if client == "cursor":
        if scope == "project":
            return cwd / ".cursor" / "mcp.json"
        return _home() / ".cursor" / "mcp.json"
    if client == "antigravity":
        if scope == "project":
            return _first_existing(
                [
                    cwd / ".agents" / "mcp_config.json",
                    cwd / ".agent" / "mcp_config.json",
                ]
            )
        return _first_existing(
            [
                _home() / ".gemini" / "config" / "mcp_config.json",
                _home() / ".gemini" / "antigravity" / "mcp_config.json",
            ]
        )
    if client == "vscode":
        if scope == "project":
            return cwd / ".vscode" / "mcp.json"
        return _platform_app_dir("Code") / "User" / "mcp.json"
    if client == "opencode":
        if scope == "project":
            return _first_existing(
                [
                    cwd / "opencode.json",
                    cwd / "opencode.jsonc",
                    cwd / ".opencode" / "opencode.json",
                    cwd / ".opencode" / "opencode.jsonc",
                ]
            )
        base = _xdg_config() / "opencode"
        return _first_existing([base / "opencode.json", base / "opencode.jsonc"])
    if client == "claude-code":
        if scope == "project":
            return cwd / ".mcp.json"
        cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
        return (Path(cfg_dir) if cfg_dir else _home()) / ".claude.json"
    raise InstallError(f"Unknown client {client!r}; choose one of: {', '.join(CLIENTS)}.")


def default_scope(client: str) -> str:
    return "project" if client == "vscode" else "user"


# --------------------------------------------------------------------------- wrapper


def find_wrapper() -> list[str]:
    """Absolute path to the ``mcp-glassbox`` executable, else ``uvx mcp-glassbox``."""
    exe = shutil.which("mcp-glassbox")
    if exe:
        return [str(Path(exe).resolve())]
    return ["uvx", "mcp-glassbox"]


def _basename(token: str) -> str:
    # Split on both separators so Windows paths are recognised on any host OS.
    name = re.split(r"[\\/]", token)[-1].lower()
    for suffix in _EXE_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _is_glassbox_token(token: str) -> bool:
    name = _basename(token)
    return name == "mcp-glassbox" or name.startswith("mcp-glassbox@")


def unwrap_argv(argv: list[str]) -> list[str] | None:
    """If ``argv`` is an ``mcp-glassbox ... wrap ... -- <cmd>`` invocation, return ``<cmd>``."""
    if not argv:
        return None
    if _is_glassbox_token(argv[0]):
        start = 1
    elif _basename(argv[0]) in {"uvx", "uv"} and len(argv) > 1:
        rest = argv[1:]
        if rest and rest[0] == "tool" and len(rest) > 1 and rest[1] == "run":
            rest = rest[2:]
        # Option values (e.g. `--from <spec>`) may precede the tool name.
        head = rest[: rest.index("--")] if "--" in rest else rest
        idx = next((i for i, t in enumerate(head) if _is_glassbox_token(t)), None)
        if idx is None or "wrap" not in head[idx + 1 :]:
            return None
        start = len(argv) - len(rest) + idx + 1
    else:
        return None
    try:
        w = argv.index("wrap", start)
        dd = argv.index("--", w + 1)
    except ValueError:
        return None
    original = argv[dd + 1 :]
    return original or None


def build_wrapper_prefix(wrapper: list[str], trace_dir: str | None = None) -> list[str]:
    prefix = list(wrapper)
    if trace_dir:
        prefix += ["--trace-dir", trace_dir]
    return prefix + ["wrap", "--"]


# --------------------------------------------------------------------------- JSON io


def _find_comment(text: str) -> int | None:
    """Return the offset of the first ``//`` or ``/* */`` comment outside a string."""
    in_str = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "/" and i + 1 < n and text[i + 1] in "/*":
            return i
        i += 1
    return None


def _detect_indent(text: str) -> int | str:
    for line in text.splitlines()[1:]:
        stripped = line.lstrip(" \t")
        if stripped and len(stripped) != len(line):
            lead = line[: len(line) - len(stripped)]
            return "\t" if lead.startswith("\t") else len(lead)
    return 2


@dataclass
class LoadedConfig:
    path: Path
    text: str
    data: dict[str, Any]
    indent: int | str
    newline: str
    trailing_newline: bool

    def dumps(self) -> str:
        out = json.dumps(self.data, indent=self.indent, ensure_ascii=False)
        if self.trailing_newline:
            out += "\n"
        if self.newline != "\n":
            out = out.replace("\n", self.newline)
        return out


def load_config(path: Path) -> LoadedConfig:
    if not path.exists():
        raise InstallError(f"Config file not found: {path}")
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig")
    pos = _find_comment(text)
    if pos is not None:
        line = text.count("\n", 0, pos) + 1
        raise InstallError(
            f"{path} contains comments (JSONC, first at line {line}). Refusing to rewrite it "
            "because comments would be lost. Remove the comments or edit the file by hand: "
            "change each server to run `mcp-glassbox wrap -- <original command>`."
        )
    try:
        data = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError as exc:
        raise InstallError(
            f"{path} is not strict JSON ({exc.msg} at line {exc.lineno}, column {exc.colno}); "
            "trailing commas and other JSONC extensions are not supported."
        ) from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path}: top-level JSON value must be an object.")
    newline = "\r\n" if "\r\n" in text else "\n"
    return LoadedConfig(
        path=path,
        text=text,
        data=data,
        indent=_detect_indent(text),
        newline=newline,
        trailing_newline=text.endswith(("\n", "\r\n")) or not text,
    )


def backup_path(path: Path, now: datetime | None = None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.glassbox-backup-{stamp}")
    n = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.glassbox-backup-{stamp}-{n}")
        n += 1
    return candidate


def atomic_write(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            shutil.copymode(path, tmp)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# --------------------------------------------------------------------------- formats


@dataclass
class ServerRef:
    label: str
    name: str
    entry: dict[str, Any]
    style: str  # "split" (command str + args list) or "list" (OpenCode command array)


def _iter_container(container: Any, prefix: str, style: str) -> Iterator[ServerRef]:
    if not isinstance(container, dict):
        return
    for name, entry in container.items():
        if isinstance(entry, dict):
            yield ServerRef(label=f"{prefix}{name}", name=name, entry=entry, style=style)


def iter_servers(client: str, data: dict[str, Any]) -> Iterator[ServerRef]:
    if client in {"claude-desktop", "cursor", "antigravity", "claude-code"}:
        yield from _iter_container(data.get("mcpServers"), "", "split")
        if client == "claude-code" and isinstance(data.get("projects"), dict):
            for proj, pdata in data["projects"].items():
                if isinstance(pdata, dict):
                    yield from _iter_container(pdata.get("mcpServers"), f"{proj}: ", "split")
    elif client == "vscode":
        yield from _iter_container(data.get("servers"), "", "split")
    elif client == "opencode":
        mcp = data.get("mcp")
        if not isinstance(mcp, dict):
            return
        servers = mcp.get("servers")
        if isinstance(servers, dict) and "type" not in servers and "command" not in servers:
            yield from _iter_container(servers, "", "list")
        else:
            yield from _iter_container(mcp, "", "list")


def _is_remote(entry: dict[str, Any]) -> bool:
    t = str(entry.get("type", "")).lower()
    return t in REMOTE_TYPES or (
        ("url" in entry or "serverUrl" in entry) and "command" not in entry
    )


def _entry_argv(ref: ServerRef) -> list[str] | None:
    cmd = ref.entry.get("command")
    if ref.style == "list":
        if isinstance(cmd, list) and cmd and all(isinstance(t, str) for t in cmd):
            return list(cmd)
        if isinstance(cmd, str) and cmd:
            return [cmd]
        return None
    if not isinstance(cmd, str) or not cmd:
        return None
    args = ref.entry.get("args", [])
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return None
    return [cmd, *args]


def _set_entry_argv(ref: ServerRef, argv: list[str]) -> None:
    if ref.style == "list":
        ref.entry["command"] = argv
        return
    ref.entry["command"] = argv[0]
    if len(argv) > 1 or "args" in ref.entry:
        ref.entry["args"] = argv[1:]


# --------------------------------------------------------------------------- core


@dataclass
class InstallResult:
    changed: bool
    messages: list[str]
    diff: str
    backup: Path | None


def transform(
    client: str,
    data: dict[str, Any],
    *,
    servers: list[str] | None,
    all_servers: bool,
    uninstall: bool,
    prefix: list[str],
) -> tuple[bool, list[str]]:
    """Mutate ``data`` in place. Return ``(changed, messages)``."""
    refs = list(iter_servers(client, data))
    if not refs:
        raise InstallError("No MCP servers found in this config.")
    wanted = set(servers or [])
    if not all_servers and not wanted:
        names = ", ".join(sorted({r.name for r in refs}))
        raise InstallError(f"Choose servers with --server NAME or --all. Available: {names}")
    unknown = wanted - {r.name for r in refs}
    if unknown:
        raise InstallError(f"Unknown server(s): {', '.join(sorted(unknown))}")

    changed = False
    messages: list[str] = []
    for ref in refs:
        if not all_servers and ref.name not in wanted:
            continue
        if _is_remote(ref.entry):
            messages.append(f"skip   {ref.label}: remote/HTTP server (use `proxy-http` instead)")
            continue
        argv = _entry_argv(ref)
        if argv is None:
            messages.append(f"skip   {ref.label}: no usable stdio command")
            continue
        original = unwrap_argv(argv)
        if uninstall:
            if original is None:
                messages.append(f"ok     {ref.label}: not wrapped")
                continue
            _set_entry_argv(ref, original)
            if ref.style == "split" and not original[1:] and ref.entry.get("args") == []:
                del ref.entry["args"]
            messages.append(f"unwrap {ref.label}: {' '.join(original)}")
            changed = True
        else:
            if original is not None:
                messages.append(f"ok     {ref.label}: already wrapped")
                continue
            _set_entry_argv(ref, prefix + argv)
            messages.append(f"wrap   {ref.label}: {' '.join(argv)}")
            changed = True
    return changed, messages


def run_install(
    client: str,
    config_path: Path,
    *,
    servers: list[str] | None = None,
    all_servers: bool = False,
    dry_run: bool = False,
    uninstall: bool = False,
    wrapper: list[str] | None = None,
    trace_dir: str | None = None,
    now: datetime | None = None,
) -> InstallResult:
    client = CLIENT_ALIASES.get(client, client)
    if client not in CLIENTS:
        raise InstallError(f"Unknown client {client!r}; choose one of: {', '.join(CLIENTS)}.")
    cfg = load_config(config_path)
    prefix = build_wrapper_prefix(wrapper if wrapper is not None else find_wrapper(), trace_dir)
    changed, messages = transform(
        client,
        cfg.data,
        servers=servers,
        all_servers=all_servers,
        uninstall=uninstall,
        prefix=prefix,
    )
    new_text = cfg.dumps() if changed else cfg.text
    diff = "".join(
        difflib.unified_diff(
            cfg.text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=str(config_path),
            tofile=f"{config_path} (new)",
        )
    )
    backup: Path | None = None
    if changed and not dry_run:
        backup = backup_path(config_path, now)
        shutil.copy2(config_path, backup)
        atomic_write(config_path, new_text)
    return InstallResult(changed=changed, messages=messages, diff=diff, backup=backup)


# --------------------------------------------------------------------------- CLI


def add_install_parser(sub: Any) -> None:
    p = sub.add_parser(
        "install",
        help="Rewrite an MCP client config so stdio servers run through `mcp-glassbox wrap`.",
    )
    p.add_argument(
        "client", choices=[*CLIENTS, *CLIENT_ALIASES], help="MCP client whose config to edit."
    )
    p.add_argument(
        "--server",
        action="append",
        default=None,
        metavar="NAME",
        help="Server to (un)wrap; repeatable.",
    )
    p.add_argument("--all", action="store_true", help="(Un)wrap every stdio server.")
    p.add_argument("--config", default=None, help="Explicit config file path.")
    p.add_argument(
        "--scope",
        choices=["user", "project"],
        default=None,
        help="User-level or project-level (cwd) config (default: project for vscode, else user).",
    )
    p.add_argument("--dry-run", action="store_true", help="Print a unified diff; change nothing.")
    p.add_argument("--uninstall", action="store_true", help="Restore the original commands.")
    p.set_defaults(func=cmd_install)


def cmd_install(args: argparse.Namespace, out: TextIO | None = None) -> int:
    out = out or sys.stdout
    client = CLIENT_ALIASES.get(args.client, args.client)
    try:
        if args.config:
            path = Path(args.config).expanduser()
        else:
            path = default_config_path(client, args.scope or default_scope(client))
        result = run_install(
            client,
            path,
            servers=args.server,
            all_servers=args.all,
            dry_run=args.dry_run,
            uninstall=args.uninstall,
            trace_dir=getattr(args, "trace_dir", None),
        )
    except InstallError as exc:
        print(f"mcp-glassbox install: {exc}", file=sys.stderr)
        return 1
    for msg in result.messages:
        print(msg, file=out)
    if args.dry_run:
        out.write(result.diff or "(no changes)\n")
    elif result.changed:
        print(f"Updated {path}", file=out)
        print(f"Backup  {result.backup}", file=out)
        print("Restart the client to pick up the change.", file=out)
    else:
        print(f"No changes to {path}", file=out)
    return 0
