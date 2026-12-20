# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Headless host: a QGIS process that serves the MCP for QGIS Host Protocol on stdin/stdout.

Started by the MCP for QGIS server (``python -m mcp_for_qgis_host.headless``). Protocol frames go to
the original stdout; everything else that QGIS, GDAL or Python libraries print is redirected to
stderr, so stray output can never corrupt the protocol stream.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import time
from typing import Any, BinaryIO

from mcp_for_qgis_host import policy, runtime, safety
from mcp_for_qgis_host.toolsets import default_toolsets
from mcp_for_qgis_host.toolsets.python import PythonToolset
from mcp_for_qgis_protocol.dispatcher import HostDispatcher, serve_stream
from mcp_for_qgis_protocol.registry import ToolRegistry

log = logging.getLogger("mcp_for_qgis_host")


def claim_stdout() -> BinaryIO:
    """Reserve the real stdout for protocol frames and point fd 1 at stderr.

    C libraries (GDAL, Qt, GRASS) write to file descriptor 1 directly, so redirecting
    ``sys.stdout`` alone is not enough.
    """
    sys.stdout.flush()
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    return os.fdopen(proto_fd, "wb", buffering=0)


def build_registry() -> ToolRegistry:
    """Create the registry with every built-in toolset."""
    registry = ToolRegistry()
    for toolset in default_toolsets():
        registry.register(toolset)
    if policy.current().python:
        registry.register(PythonToolset())
    safety.install(registry)
    return registry


def watch_parent(interval: float = 2.0, exit_now: Any = os._exit) -> threading.Thread | None:
    """Exit when the process that started this host is gone.

    The host notices a closed stdin only between calls. Inside a long GDAL or Processing call
    it would outlive a killed server and keep its files locked (audit 2026-12-12), so a
    daemon thread watches the parent's pid. ``MCP_FOR_QGIS_HOST_WATCH_PARENT=0`` turns it off.
    """
    if os.environ.get("MCP_FOR_QGIS_HOST_WATCH_PARENT", "1") == "0":
        return None
    parent = os.getppid()
    alive = _windows_parent_alive(parent) if sys.platform == "win32" else None

    def watch() -> None:
        if alive is not None:  # Windows: os.getppid() never changes when the parent exits
            while alive():
                time.sleep(interval)
        else:
            while os.getppid() == parent:
                time.sleep(interval)
        log.error("the MCP for QGIS server (pid %d) is gone: stopping this host", parent)
        exit_now(0)

    thread = threading.Thread(target=watch, name="mcp-for-qgis-parent-watch", daemon=True)
    thread.start()
    return thread


def _windows_parent_alive(parent: int) -> Any:
    """A check that the processes this host must not outlive are still running (Windows).

    Holds process handles opened now, so a reused pid cannot fool it. When the parent is a
    virtualenv's ``python.exe`` (a launcher that starts the real interpreter as its child and
    outlives a killed server), the launcher's own parent, the server, is watched as well.
    Returns None if the handles cannot be opened (the POSIX check is then used, harmlessly).
    """
    check: Any = None
    if sys.platform == "win32":  # a block, so that type checkers skip it elsewhere
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        synchronize, query = 0x00100000, 0x1000  # SYNCHRONIZE, PROCESS_QUERY_LIMITED_INFORMATION
        wait_timeout = 0x102

        def open_process(pid: int) -> Any:
            return kernel32.OpenProcess(synchronize | query, False, pid) or None

        def image(handle: Any) -> str:
            buf = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buf))
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
            return buf.value if ok else ""

        def parent_of(pid: int) -> int:
            class Entry(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
                ]  # fmt: skip

            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
            if not snap or snap == wintypes.HANDLE(-1).value:
                return 0
            try:
                entry = Entry()
                entry.dwSize = ctypes.sizeof(Entry)
                more = kernel32.Process32FirstW(snap, ctypes.byref(entry))
                while more:
                    if entry.th32ProcessID == pid:
                        return int(entry.th32ParentProcessID)
                    more = kernel32.Process32NextW(snap, ctypes.byref(entry))
            finally:
                kernel32.CloseHandle(snap)
            return 0

        first = open_process(parent)
        if first is None:
            return None
        handles = [first]
        launcher = os.path.normcase(os.path.abspath(sys.executable))
        real = os.path.normcase(os.path.abspath(getattr(sys, "_base_executable", sys.executable)))
        if launcher != real and os.path.normcase(image(first)) == launcher:
            grand = open_process(parent_of(parent))
            if grand is not None:
                handles.append(grand)

        def alive() -> bool:
            return all(kernel32.WaitForSingleObject(h, 0) == wait_timeout for h in handles)

        check = alive
    return check


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``mcp-for-qgis-host``."""
    parser = argparse.ArgumentParser(prog="mcp-for-qgis-host", description=__doc__)
    parser.add_argument("--log-level", default=os.environ.get("MCP_FOR_QGIS_LOG_LEVEL", "WARNING"))
    args = parser.parse_args(argv)

    proto_out = claim_stdout()
    logging.basicConfig(
        level=args.log_level.upper(),
        stream=sys.stderr,
        format="%(asctime)s mcp-for-qgis-host %(levelname)s %(name)s: %(message)s",
    )
    watch_parent()
    runtime.start_qgis()
    try:
        dispatcher = HostDispatcher(build_registry(), runtime.host_info("headless"))
        log.info("headless host ready (%d tools)", len(dispatcher.registry))
        serve_stream(dispatcher, sys.stdin.buffer, proto_out)
    finally:
        runtime.stop_qgis()
    return 0


if __name__ == "__main__":
    sys.exit(main())
