# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
r"""Finding running QGIS Desktop hosts (live mode).

The MCP for QGIS plugin in QGIS Desktop serves the host protocol on a loopback TCP port. It
announces itself with a small JSON *connection file*, readable only by the user, in a per-user state
folder:

- Linux and other POSIX: ``$XDG_STATE_HOME/mcp-for-qgis/desktop`` (default ``~/.local/state/...``);
- macOS: ``~/Library/Application Support/mcp-for-qgis/desktop``;
- Windows: ``%LOCALAPPDATA%\mcp-for-qgis\desktop``.

The file holds the port and a random per-launch token. The server reads it to attach. Both sides
use this module, so the format has one definition. ``MCP_FOR_QGIS_DESKTOP_DIR`` overrides the folder
(tests, sandboxes).
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

#: Bumped if the connection-file format changes incompatibly.
FORMAT = 1


@dataclass(frozen=True)
class Instance:
    """One running QGIS Desktop with the MCP for QGIS plugin listening."""

    name: str
    pid: int
    port: int
    token: str
    host: str = "127.0.0.1"
    qgis_version: str = ""
    project: str = ""
    started: float = field(default_factory=time.time)
    format: int = FORMAT
    path: str = field(default="", compare=False)

    def public(self) -> dict[str, Any]:
        """The instance without its secret (for listings and logs)."""
        data = asdict(self)
        data.pop("token")
        data.pop("path")
        return data


def directory() -> Path:
    """The folder that holds connection files."""
    override = os.environ.get("MCP_FOR_QGIS_DESKTOP_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "mcp-for-qgis" / "desktop"


def write(instance: Instance) -> Path:
    """Write ``instance``'s connection file atomically, readable only by this user."""
    folder = directory()
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        folder.chmod(0o700)
    target = folder / f"{instance.pid}.json"
    data = asdict(instance)
    data.pop("path")
    fd, tmp = tempfile.mkstemp(prefix=".mcp-for-qgis-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target


def remove(pid: int | None = None) -> None:
    """Remove this process's (or ``pid``'s) connection file, if present."""
    with contextlib.suppress(OSError):
        (directory() / f"{os.getpid() if pid is None else pid}.json").unlink()


def read(path: Path) -> Instance | None:
    """Read one connection file; ``None`` if it is not a valid MCP for QGIS connection file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("format") != FORMAT:
            return None
        return Instance(
            name=str(data["name"]), pid=int(data["pid"]), port=int(data["port"]),
            token=str(data["token"]), host=str(data.get("host", "127.0.0.1")),
            qgis_version=str(data.get("qgis_version", "")), project=str(data.get("project", "")),
            started=float(data.get("started", 0.0)), path=str(path),
        )  # fmt: skip
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _windows_pid_alive(pid: int) -> bool:  # pragma: no cover - Windows
    """``pid_alive`` for Windows, where ``os.kill(pid, 0)`` would terminate the process.

    A process that has exited keeps its id while anyone holds a handle to it (its parent's
    ``Popen`` object, for one), so opening it is not enough: it must not be signalled yet.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)
    if not handle:
        # ERROR_ACCESS_DENIED: it exists but belongs to someone else (a service, another user)
        return bool(ctypes.get_last_error() == 5)  # type: ignore[attr-defined,unused-ignore]
    try:
        return bool(kernel32.WaitForSingleObject(handle, 0) == 0x102)  # WAIT_TIMEOUT: running
    finally:
        kernel32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    """Whether a process with this id exists (best effort, no signal is delivered)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":  # pragma: no cover - Windows
        alive = _windows_pid_alive(pid)
    else:
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
    return alive


def reachable(instance: Instance, timeout: float = 0.5) -> bool:
    """Whether something accepts connections on the instance's port."""
    try:
        with socket.create_connection((instance.host, instance.port), timeout=timeout):
            return True
    except OSError:
        return False


def instances(*, check_port: bool = True, clean: bool = True) -> list[Instance]:
    """Running instances, newest first.

    Files of processes that have exited are skipped (and deleted when ``clean``). With
    ``check_port``, instances whose port refuses connections are skipped too.
    """
    folder = directory()
    found: list[Instance] = []
    if not folder.is_dir():
        return found
    for path in folder.glob("*.json"):
        instance = read(path)
        if instance is None:
            continue
        if not pid_alive(instance.pid):
            if clean:
                with contextlib.suppress(OSError):
                    path.unlink()
            continue
        if check_port and not reachable(instance):
            continue
        found.append(instance)
    return sorted(found, key=lambda i: i.started, reverse=True)


class DiscoveryError(Exception):
    """No instance, or no single instance, matches."""


def choose(name: str | None = None, *, check_port: bool = True) -> Instance:
    """The instance to attach to: the one named ``name`` (name or pid), else the only one.

    Raises:
        DiscoveryError: With a message that says what is running and what to do.
    """
    running = instances(check_port=check_port)
    if name:
        matches = [i for i in running if name in (i.name, str(i.pid))]
        if len(matches) == 1:
            return matches[0]
        listing = ", ".join(f"'{i.name}' (pid {i.pid})" for i in running) or "none"
        raise DiscoveryError(f"No QGIS instance named '{name}' is running. Running: {listing}.")
    if not running:
        raise DiscoveryError(
            "No QGIS Desktop with the MCP for QGIS plugin is running. Open QGIS and start the "
            "server from the MCP for QGIS panel (or enable auto-start in its settings)."
        )
    if len(running) > 1:
        listing = ", ".join(f"'{i.name}' (pid {i.pid})" for i in running)
        raise DiscoveryError(
            f"{len(running)} QGIS instances are running: {listing}. Choose one with "
            "--instance NAME."
        )
    return running[0]
