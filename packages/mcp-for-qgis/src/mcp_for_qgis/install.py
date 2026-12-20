# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""``mcp-for-qgis install``: add MCP for QGIS to an MCP client's configuration.

Formats were checked against each client's documentation on 2026-12-10
(``docs/research/mcp-transports-and-clients-research.md``):

======== =================================== ============================= ===================
Client   Project scope                       User scope                    Notes
======== =================================== ============================= ===================
claude   ``.mcp.json`` (``mcpServers``)      ``claude mcp add-json``       HTTP needs ``type``
cursor   ``.cursor/mcp.json``                ``~/.cursor/mcp.json``        ``${env:VAR}``
vscode   ``.vscode/mcp.json`` (``servers``)  ``code --add-mcp``            path not documented
codex    ``.codex/config.toml`` (trusted)    ``~/.codex/config.toml``      10 s start default
gemini   ``.gemini/settings.json``           ``~/.gemini/settings.json``   blanks *TOKEN* vars
======== =================================== ============================= ===================

The stdio entry runs this interpreter (``python -m mcp_for_qgis serve``) and pins the QGIS Python
found now, so the client's PATH does not matter. HTTP entries read the bearer token from
``MCP_FOR_QGIS_HTTP_BEARER``; the token never lands in a config file. Existing files are merged
(other servers kept); a different entry with the same name is replaced only with ``--force``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp_for_qgis.http_transport import DEFAULT_PORT, MCP_PATH, TOKEN_ENV

CLIENTS = ("claude-code", "cursor", "vscode", "codex", "gemini")
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: Seconds a client should wait for start-up (QGIS takes several seconds; CI longer).
STARTUP_S = 120
#: Seconds a client should wait for one tool call (just over the server's 600 s call timeout).
TOOL_S = 660


class InstallError(RuntimeError):
    """The entry could not be installed; the message says what to do."""


@dataclass(frozen=True)
class Launch:
    """What the client should start or connect to."""

    transport: str
    command: str = ""
    args: tuple[str, ...] = ()
    url: str = ""


def add_parser(sub: Any) -> None:
    """Register ``mcp-for-qgis install``."""
    p = sub.add_parser("install", help="Add MCP for QGIS to an MCP client's configuration.")
    p.add_argument("--client", required=True, choices=CLIENTS)
    p.add_argument(
        "--scope",
        choices=("project", "user"),
        default="project",
        help="project: a file in --project-dir (default); user: the client's user config.",
    )
    p.add_argument("--project-dir", default=".", help="Project folder (project scope).")
    p.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    p.add_argument(
        "--url",
        default=f"http://127.0.0.1:{DEFAULT_PORT}{MCP_PATH}",
        help="HTTP: the server's MCP URL.",
    )
    p.add_argument("--name", help="Server name in the client (default: mcp-for-qgis, or "
                   "mcp-for-qgis-desktop with --desktop).")  # fmt: skip
    p.add_argument(
        "--desktop",
        action="store_true",
        help="Work in the user's running QGIS Desktop (needs the MCP for QGIS plugin).",
    )
    p.add_argument("--instance", help="With --desktop: always attach to this QGIS instance.")
    p.add_argument("--qgis-python", help="Pin this QGIS Python (default: the one found now).")
    p.add_argument("--mode", choices=("progressive", "eager"), default="progressive")
    p.add_argument("--permission", choices=("read-only", "ask", "allow"),
                   help="Permission mode passed to mcp-for-qgis serve.")  # fmt: skip
    p.add_argument("--allow-python", action="store_true",
                   help="Pass --allow-python to mcp-for-qgis serve.")  # fmt: skip
    p.add_argument("--print", dest="dry_run", action="store_true", help="Show, do not write.")
    p.add_argument("--force", action="store_true", help="Replace a different existing entry.")


def run(args: argparse.Namespace) -> int:
    """Run ``mcp-for-qgis install``; returns the exit code."""
    try:
        message = install(
            args.client,
            scope=args.scope,
            project_dir=Path(args.project_dir),
            launch=launch_for(args),
            name=args.name
            or ("mcp-for-qgis-desktop" if getattr(args, "desktop", False) else "mcp-for-qgis"),
            dry_run=args.dry_run,
            force=args.force,
        )
    except InstallError as exc:
        print(f"mcp-for-qgis install: {exc}", file=sys.stderr)
        return 1
    print(message)
    return 0


def launch_for(args: argparse.Namespace) -> Launch:
    """The Launch for parsed arguments (finds the QGIS Python for stdio)."""
    if args.transport == "http":
        return Launch("http", url=args.url)
    from mcp_for_qgis.discovery import find_qgis_python

    serve = ["-m", "mcp_for_qgis", "serve"]
    python, _probes = find_qgis_python(args.qgis_python)
    if python is not None:
        serve += ["--qgis-python", python]
    elif args.qgis_python:
        raise InstallError(
            f"{args.qgis_python} is not a usable QGIS Python (see mcp-for-qgis doctor)."
        )
    elif getattr(args, "desktop", False):
        pass  # QGIS Desktop does the work; a QGIS Python only adds background workers
    else:
        print(
            "warning: no QGIS Python found now; the server will search again when it starts "
            "(run `mcp-for-qgis doctor`).",
            file=sys.stderr,
        )
    if getattr(args, "desktop", False):
        serve += ["--desktop"]
        if getattr(args, "instance", None):
            serve += ["--instance", args.instance]
    if args.mode != "progressive":
        serve += ["--mode", args.mode]
    if getattr(args, "permission", None):
        serve += ["--permission", args.permission]
    if getattr(args, "allow_python", False):
        serve += ["--allow-python"]
    return Launch("stdio", command=sys.executable, args=tuple(serve))


# --------------------------------------------------------------------------- entries


def entry(client: str, launch: Launch) -> dict[str, Any]:
    """The client's JSON entry for ``launch`` (Codex: the TOML table as a dict)."""
    if launch.transport == "stdio":
        base: dict[str, Any] = {"command": launch.command, "args": list(launch.args)}
        if client in ("claude-code", "cursor", "vscode"):
            return {"type": "stdio", **base}
        if client == "codex":
            return {**base, "startup_timeout_sec": STARTUP_S, "tool_timeout_sec": TOOL_S}
        return {**base, "timeout": TOOL_S * 1000}  # gemini
    url = launch.url
    if client == "claude-code":
        return {"type": "http", "url": url, "headers": _bearer(f"${{{TOKEN_ENV}}}")}
    if client == "cursor":
        return {"url": url, "headers": _bearer(f"${{env:{TOKEN_ENV}}}")}
    if client == "vscode":
        return {"type": "http", "url": url, "headers": _bearer(f"${{env:{TOKEN_ENV}}}")}
    if client == "codex":
        return {
            "url": url,
            "bearer_token_env_var": TOKEN_ENV,
            "startup_timeout_sec": STARTUP_S,
            "tool_timeout_sec": TOOL_S,
        }
    return {  # gemini: url + type (httpUrl is deprecated)
        "url": url,
        "type": "http",
        "headers": _bearer(f"${TOKEN_ENV}"),
        "timeout": TOOL_S * 1000,
    }


def _bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


# --------------------------------------------------------------------------- install


def install(
    client: str,
    *,
    scope: str,
    project_dir: Path,
    launch: Launch,
    name: str = "mcp-for-qgis",
    dry_run: bool = False,
    force: bool = False,
) -> str:
    """Install (or, with ``dry_run``, show) the entry; returns a message for the user.

    Raises:
        InstallError: Unknown client, bad name, unreadable file, conflicting entry, or a
            missing client CLI for a user-scope install that needs it.
    """
    if client not in CLIENTS:
        raise InstallError(f"Unknown client {client!r}; choose from {', '.join(CLIENTS)}.")
    if not NAME_RE.match(name):
        raise InstallError("--name may hold letters, digits, '_' and '-' only.")
    item = entry(client, launch)
    if scope == "user" and client == "claude-code":
        command = ["claude", "mcp", "add-json", name, json.dumps(item), "--scope", "user"]
        return _run_cli(command, dry_run, force, ["claude", "mcp", "remove", name, "-s", "user"])
    if scope == "user" and client == "vscode":
        command = ["code", "--add-mcp", json.dumps({"name": name, **item})]
        return _run_cli(command, dry_run, force, None)
    path = config_path(client, scope, project_dir)
    if client == "codex":
        text = toml_table(name, item)
        if dry_run:
            return f"Would add to {path}:\n\n{text}"
        _write_toml(path, name, text, force)
    else:
        key = "servers" if client == "vscode" else "mcpServers"
        if dry_run:
            return f"Would add to {path}:\n\n" + json.dumps({key: {name: item}}, indent=2)
        _write_json(path, key, name, item, force)
    return f"Added '{name}' to {path}.\n" + next_steps(client, launch)


def config_path(client: str, scope: str, project_dir: Path) -> Path:
    """The file an install writes."""
    home = Path.home()
    project = project_dir.expanduser().resolve()
    files = {
        ("claude-code", "project"): project / ".mcp.json",
        ("cursor", "project"): project / ".cursor" / "mcp.json",
        ("cursor", "user"): home / ".cursor" / "mcp.json",
        ("vscode", "project"): project / ".vscode" / "mcp.json",
        ("codex", "project"): project / ".codex" / "config.toml",
        ("codex", "user"): home / ".codex" / "config.toml",
        ("gemini", "project"): project / ".gemini" / "settings.json",
        ("gemini", "user"): home / ".gemini" / "settings.json",
    }
    return files[(client, scope)]


def next_steps(client: str, launch: Launch) -> str:
    """What the user does after the install."""
    lines = []
    if launch.transport == "http":
        lines.append(
            f"Start the server with `mcp-for-qgis serve --transport http` and set {TOKEN_ENV} to "
            "the same value for the server and the client (or copy the token it prints)."
        )
    if client == "codex":
        lines.append("A project .codex/config.toml applies only to trusted projects.")
    if client == "gemini" and launch.transport == "stdio":
        lines.append("Gemini CLI starts stdio servers only in trusted folders.")
    lines.append("Restart the client (or reload its MCP servers) to connect.")
    return "\n".join(lines)


def _run_cli(command: list[str], dry_run: bool, force: bool, remove: list[str] | None) -> str:
    shown = " ".join(_quote(c) for c in command)
    if dry_run:
        return f"Would run:\n\n{shown}"
    env = _user_environment()
    exe = shutil.which(command[0], path=env.get("PATH"))
    if exe is None:
        raise InstallError(f"`{command[0]}` is not on PATH. Run this yourself:\n{shown}")
    if exe.lower().endswith((".cmd", ".bat")) and any(c in a for a in command for c in "&|<>^%"):
        # Windows: the client's command is a batch file (code.cmd, an npm claude.cmd), and
        # cmd.exe would read these characters in the entry as its own syntax.
        raise InstallError(
            f"`{command[0]}` is a batch file here, and the entry holds characters that "
            f"cmd.exe would change (& | < > ^ %). Run this yourself:\n{shown}"
        )
    if force and remove:
        _client_cli([exe, *remove[1:]], env)
    done = _client_cli([exe, *command[1:]], env)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()
        hint = " (use --force to replace an existing entry)" if not force else ""
        raise InstallError(f"`{shown}` failed{hint}: {detail}")
    return f"Ran: {shown}\n{(done.stdout or '').strip()}".rstrip()


def _client_cli(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        argv, capture_output=True, text=True, check=False, env=env, stdin=subprocess.DEVNULL
    )


def _user_environment() -> dict[str, str]:
    """The environment for the client's own CLI: the user's ``PATH``, not QGIS's.

    A Python started with QGIS's environment on Windows has QGIS's short, clean ``PATH`` (see
    :mod:`mcp_for_qgis.qgis_env`); the user's own is then kept in ``MCP_FOR_QGIS_USER_PATH``.
    ``claude`` and ``code`` (and the ``node`` they may need) are found on the user's.
    """
    env = dict(os.environ)
    user_path = env.get("MCP_FOR_QGIS_USER_PATH")
    if user_path:
        for key in [k for k in env if k.upper() == "PATH"]:
            del env[key]
        env["PATH"] = user_path
    return env


def _quote(text: str) -> str:
    return text if re.fullmatch(r"[\w./:=@-]+", text) else "'" + text.replace("'", "'\\''") + "'"


def _write_json(path: Path, key: str, name: str, item: dict[str, Any], force: bool) -> None:
    data: dict[str, Any] = {}
    if path.exists():
        raw = path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as exc:
            raise InstallError(
                f"{path} is not plain JSON ({exc.msg}, line {exc.lineno}; comments are not "
                f'supported). Add this under "{key}" by hand:\n'
                + json.dumps({name: item}, indent=2)
            ) from exc
        if not isinstance(data, dict):
            raise InstallError(f"{path} does not hold a JSON object.")
    servers = data.setdefault(key, {})
    if not isinstance(servers, dict):
        raise InstallError(f'"{key}" in {path} is not an object.')
    current = servers.get(name)
    if current == item:
        return
    if current is not None and not force:
        raise InstallError(
            f"{path} already has a different '{name}' entry:\n{json.dumps(current, indent=2)}\n"
            "Pass --force to replace it, or --name for a second entry."
        )
    servers[name] = item
    _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def toml_table(name: str, item: dict[str, Any]) -> str:
    """A Codex ``[mcp_servers.<name>]`` table (values are JSON-compatible TOML)."""
    lines = [f"[mcp_servers.{name}]"]
    lines += [f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in item.items()]
    return "\n".join(lines) + "\n"


def _write_toml(path: Path, name: str, table: str, force: bool) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    header = re.compile(
        rf"^\s*\[mcp_servers\.(?:{re.escape(name)}|\"{re.escape(name)}\")(\.[^\]]*)?\]"
    )
    lines = text.splitlines()
    ours = [i for i, ln in enumerate(lines) if header.match(ln)]
    if ours:
        start = ours[0]
        end = next(
            (
                j
                for j in range(start + 1, len(lines))
                if re.match(r"^\s*\[", lines[j]) and not header.match(lines[j])
            ),
            len(lines),
        )
        block = "\n".join(lines[start:end]).strip() + "\n"
        if block == table:
            return
        if not force:
            raise InstallError(
                f"{path} already has a different [mcp_servers.{name}] table:\n{block}"
                "Pass --force to replace it, or --name for a second entry."
            )
        kept = lines[:start] + lines[end:]
        text = "\n".join(kept).rstrip() + ("\n" if kept else "")
    separator = "\n" if text.strip() else ""
    _atomic_write(path, (text.rstrip() + "\n" + separator if text.strip() else "") + table)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


__all__ = ["CLIENTS", "InstallError", "Launch", "config_path", "entry", "install", "toml_table"]
