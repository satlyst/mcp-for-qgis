# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Command line: ``mcp-for-qgis`` with ``serve``, ``install``, ``doctor`` and ``version``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
import time
from typing import Any

from mcp_for_qgis import __version__
from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.discovery import find_qgis_python
from mcp_for_qgis.hosts import HostClient, HostError, RpcHost

log = logging.getLogger("mcp_for_qgis")


def host_command(python: str) -> list[str]:
    """The command that starts the headless QGIS host."""
    return [python, "-m", "mcp_for_qgis_host.headless"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp-for-qgis", description="MCP for QGIS server.")
    parser.add_argument("--version", action="version", version=f"mcp-for-qgis {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser(
        "serve", help="Run the MCP server (stdio, what MCP clients launch, or Streamable HTTP)."
    )
    serve.add_argument("--qgis-python", help="Python interpreter with PyQGIS + mcp-for-qgis-host.")
    serve.add_argument(
        "--desktop",
        action="store_true",
        help="Work in the user's running QGIS Desktop (needs the MCP for QGIS plugin) instead of a "
        "headless QGIS.",
    )
    serve.add_argument(
        "--instance",
        help="With --desktop: the QGIS instance (name or process id) when several are running.",
    )
    serve.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    serve.add_argument(
        "--host", default="127.0.0.1", help="HTTP: loopback address to bind (127.0.0.1 or ::1)."
    )
    serve.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP: port (default 8410, trying the next ports if taken; 0 = any free port).",
    )
    serve.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="HTTP: extra browser Origin to accept (loopback origins are always accepted).",
    )
    serve.add_argument(
        "--session-idle-timeout",
        type=float,
        default=1800.0,
        help="HTTP: close a session after this many idle seconds (0 = never).",
    )
    serve.add_argument(
        "--max-sessions", type=int, default=16, help="HTTP: most concurrent sessions."
    )
    serve.add_argument(
        "--skills-dir", action="append", default=[], help="Extra folder of skills (repeatable)."
    )
    serve.add_argument("--mode", choices=("progressive", "eager"), default="progressive")
    serve.add_argument(
        "--permission",
        choices=("read-only", "ask", "allow"),
        help="read-only: no changes; ask: the user approves each tool that can delete or "
        "overwrite (needs a client with MCP elicitation); allow (default unless a policy "
        "file says otherwise).",
    )
    serve.add_argument(
        "--policy",
        help="Project policy file (default: ./mcp-for-qgis.toml if present). The user policy is "
        "~/.config/mcp-for-qgis/policy.toml.",
    )
    serve.add_argument(
        "--allow-python",
        action="store_true",
        help="Enable python_execute (runs agent-written PyQGIS code in the QGIS host).",
    )
    serve.add_argument("--call-timeout", type=float, default=600.0, help="Seconds per tool call.")
    serve.add_argument(
        "--workers",
        type=int,
        default=2,
        help="Background QGIS worker processes for Processing jobs (0: run on the main host).",
    )
    serve.add_argument(
        "--job-wait",
        type=float,
        default=45.0,
        help="Seconds processing_run waits before returning a job handle.",
    )
    serve.add_argument(
        "--job-timeout", type=float, default=6 * 3600.0, help="Seconds a job may run."
    )
    serve.add_argument("--log-level", default=os.environ.get("MCP_FOR_QGIS_LOG_LEVEL", "INFO"))

    doctor = sub.add_parser("doctor", help="Check the QGIS installation and the host.")
    doctor.add_argument("--qgis-python")
    doctor.add_argument(
        "--network", action="store_true", help="Also time a read of a public remote raster."
    )

    desktop = sub.add_parser(
        "desktop", help="QGIS Desktop instances running the MCP for QGIS plugin."
    )
    desktop_sub = desktop.add_subparsers(dest="desktop_command")
    desktop_sub.add_parser("list", help="List running QGIS instances MCP for QGIS can attach to.")

    from mcp_for_qgis.install import add_parser as add_install_parser

    add_install_parser(sub)
    sub.add_parser("version", help="Print the version.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``mcp-for-qgis`` command."""
    args = _parser().parse_args(argv)
    if args.command == "serve":
        return _serve(args)
    if args.command == "install":
        from mcp_for_qgis.install import run as run_install

        return run_install(args)
    if args.command == "doctor":
        return asyncio.run(_doctor(args.qgis_python, network=args.network))
    if args.command == "desktop":
        return _desktop(args)
    if args.command == "version":
        print(f"mcp-for-qgis {__version__}")
        return 0
    _parser().print_help()
    return 2


def _serve(args: Any) -> int:
    # stdout belongs to the MCP protocol; all logging goes to stderr.
    logging.basicConfig(
        level=args.log_level.upper(),
        stream=sys.stderr,
        format="%(asctime)s mcp-for-qgis %(levelname)s %(name)s: %(message)s",
    )
    listener = None
    token = ""
    if args.transport == "http":
        from mcp_for_qgis.http_transport import BindError, bind, make_token

        try:  # bind first: a port problem is reported before QGIS spends seconds starting
            token = make_token()
            listener = bind(args.host, args.port)
        except BindError as exc:
            print(f"mcp-for-qgis: {exc}", file=sys.stderr)
            return 1
    from mcp_for_qgis.policy import PolicyError, load_policy

    try:
        policy = load_policy(project_file=args.policy, mode=args.permission,
                             allow_python=args.allow_python)  # fmt: skip
    except PolicyError as exc:
        print(f"mcp-for-qgis: {exc}", file=sys.stderr)
        return 1
    log.info("safety policy: %s", policy.summary())
    python, probes = find_qgis_python(args.qgis_python)
    workers = args.workers
    host: RpcHost
    if args.desktop:
        from mcp_for_qgis.desktop import DesktopHostClient

        host = DesktopHostClient(args.instance, call_timeout=args.call_timeout)
        if python is None:  # no headless QGIS for workers: Processing runs in QGIS Desktop
            log.warning("no QGIS Python for background workers; Processing runs in QGIS Desktop")
            workers = 0
    else:
        if python is None:
            for p in probes:
                log.error("QGIS Python %s rejected: %s", p.python, "; ".join(p.problems))
            python = args.qgis_python or sys.executable  # start anyway; errors reach the agent
        host = HostClient(host_command(python), call_timeout=args.call_timeout)
    app = McpForQgisApp(
        host,
        workers=workers,
        job_wait=args.job_wait,
        job_timeout=args.job_timeout,
        policy=policy,
        worker_command=host_command(python) if python else None,
    )
    if listener is not None:
        from mcp_for_qgis.http_transport import serve as serve_http

        idle = args.session_idle_timeout or None
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(
                serve_http(
                    app,
                    listener,
                    mode=args.mode,
                    token=token,
                    session_idle_timeout=idle,
                    max_sessions=args.max_sessions,
                    allow_origins=args.allow_origin,
                    skills_dirs=args.skills_dir,
                )
            )
        return 0
    asyncio.run(_run_stdio(app, args.mode, args.skills_dir))
    return 0


def _desktop(args: Any) -> int:
    from mcp_for_qgis_protocol import discovery

    if args.desktop_command != "list":
        _parser().parse_args(["desktop", "--help"])
        return 2
    found = discovery.instances()
    if not found:
        print("No QGIS Desktop with the MCP for QGIS plugin is running (or its server is stopped).")
        return 1
    for inst in found:
        project = inst.project or "(unsaved project)"
        print(f"{inst.name}\tpid {inst.pid}\tport {inst.port}\tQGIS {inst.qgis_version}"
              f"\t{project}")  # fmt: skip
    return 0


async def _run_stdio(app: McpForQgisApp, mode: Any, skills_dirs: list[str] | None = None) -> None:
    from mcp.server.stdio import stdio_server

    from mcp_for_qgis import skills as skill_files
    from mcp_for_qgis.mcp_server import build_server, initialization_options

    server = build_server(
        app, mode=mode, skills=skill_files.load(skill_files.search_path(skills_dirs or []))
    )
    app.start_in_background()  # answer the handshake now; tool calls wait for QGIS
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, initialization_options(server))
    finally:
        await app.close()


async def _doctor(explicit: str | None, *, network: bool = False) -> int:
    print(f"mcp-for-qgis {__version__} on Python {sys.version.split()[0]} ({sys.executable})")
    python, probes = find_qgis_python(explicit)
    for p in probes:
        mark = "OK  " if p.ok else "FAIL"
        print(f"[{mark}] {p.python}")
        for key in ("qgis_version", "gdal_version", "python_version", "mcp_for_qgis_host_version"):
            if key in p.info:
                print(f"        {key}: {p.info[key]}")
        for problem in p.problems:
            print(f"        problem: {problem}")
    if python is None:
        print("\nNo usable QGIS Python found. Install QGIS 3.40+ and mcp-for-qgis-host, or pass "
              "--qgis-python.")  # fmt: skip
        return 1
    print(f"\nStarting the headless host with {python} ...")
    host = HostClient(host_command(python), start_timeout=120)
    started = time.monotonic()
    try:
        info = await host.start()
        toolsets = await host.list_toolsets()
        tools = sum(len(ts.get("tools", [])) for ts in toolsets)
        print(f"[OK  ] host started in {time.monotonic() - started:.1f} s: QGIS "
              f"{info.get('qgis_version')}, GDAL {info.get('gdal_version')}, "
              f"{len(toolsets)} toolsets, {tools} tools")  # fmt: skip
        diagnosis = await host.call_tool("system.diagnose", {"network": network}, timeout=120)
    except HostError as exc:
        print(f"[FAIL] host did not start: {exc.message}")
        if exc.stderr:
            print(
                "       host stderr (last lines):\n       " + exc.stderr.replace("\n", "\n       ")
            )
        return 1
    finally:
        await host.stop()
    return _print_diagnosis(diagnosis)


def _print_diagnosis(result: dict[str, Any]) -> int:
    if result.get("is_error"):
        print(f"[FAIL] diagnose failed: {result.get('error', {}).get('message')}")
        return 1
    data = result.get("data") or {}
    versions = ", ".join(f"{k} {v}" for k, v in (data.get("versions") or {}).items())
    print(f"\nVersions: {versions}")
    providers = ", ".join(f"{k} {v}" for k, v in (data.get("providers") or {}).items())
    print(f"Processing providers: {providers or 'none'}\n")
    marks = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL", "skip": "SKIP"}
    for check in data.get("checks") or []:
        print(f"[{marks.get(check['status'], '?   ')}] {check['name']}: {check['detail']}")
        if check.get("fix"):
            print(f"        fix: {check['fix']}")
    return 0 if data.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
