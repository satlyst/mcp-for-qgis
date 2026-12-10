# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Command line: ``orogen serve``, ``orogen doctor``, ``orogen version``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from typing import Any

from orogen import __version__
from orogen.app import OrogenApp
from orogen.discovery import find_qgis_python
from orogen.hosts import HostClient, HostError

log = logging.getLogger("orogen")


def host_command(python: str) -> list[str]:
    """The command that starts the headless QGIS host."""
    return [python, "-m", "orogen_qgis.headless"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orogen", description="Orogen MCP server for QGIS.")
    parser.add_argument("--version", action="version", version=f"orogen {__version__}")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="Run the MCP server on stdio (what MCP clients launch).")
    serve.add_argument("--qgis-python", help="Python interpreter with PyQGIS + orogen-qgis.")
    serve.add_argument("--mode", choices=("progressive", "eager"), default="progressive")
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
    serve.add_argument("--log-level", default=os.environ.get("OROGEN_LOG_LEVEL", "INFO"))

    doctor = sub.add_parser("doctor", help="Check the QGIS installation and the host.")
    doctor.add_argument("--qgis-python")
    doctor.add_argument(
        "--network", action="store_true", help="Also time a read of a public remote raster."
    )

    sub.add_parser("version", help="Print the version.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Entry point for the ``orogen`` command."""
    args = _parser().parse_args(argv)
    if args.command == "serve":
        return _serve(args)
    if args.command == "doctor":
        return asyncio.run(_doctor(args.qgis_python, network=args.network))
    if args.command == "version":
        print(f"orogen {__version__}")
        return 0
    _parser().print_help()
    return 2


def _serve(args: Any) -> int:
    # stdout belongs to the MCP protocol; all logging goes to stderr.
    logging.basicConfig(
        level=args.log_level.upper(),
        stream=sys.stderr,
        format="%(asctime)s orogen %(levelname)s %(name)s: %(message)s",
    )
    python, probes = find_qgis_python(args.qgis_python)
    if python is None:
        for p in probes:
            log.error("QGIS Python %s rejected: %s", p.python, "; ".join(p.problems))
        python = args.qgis_python or sys.executable  # start anyway; errors reach the agent
    host = HostClient(host_command(python), call_timeout=args.call_timeout)
    app = OrogenApp(
        host, workers=args.workers, job_wait=args.job_wait, job_timeout=args.job_timeout
    )
    asyncio.run(_run_stdio(app, args.mode))
    return 0


async def _run_stdio(app: OrogenApp, mode: Any) -> None:
    from mcp.server.stdio import stdio_server

    from orogen.mcp_server import build_server, initialization_options

    await app.start()
    server = build_server(app, mode=mode)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, initialization_options(server))
    finally:
        await app.close()


async def _doctor(explicit: str | None, *, network: bool = False) -> int:
    print(f"orogen {__version__} on Python {sys.version.split()[0]} ({sys.executable})")
    python, probes = find_qgis_python(explicit)
    for p in probes:
        mark = "OK  " if p.ok else "FAIL"
        print(f"[{mark}] {p.python}")
        for key in ("qgis_version", "gdal_version", "python_version", "orogen_qgis_version"):
            if key in p.info:
                print(f"        {key}: {p.info[key]}")
        for problem in p.problems:
            print(f"        problem: {problem}")
    if python is None:
        print("\nNo usable QGIS Python found. Install QGIS 3.40+ and orogen-qgis, or pass "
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
