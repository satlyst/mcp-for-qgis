# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Client side of the MCP for QGIS Host Protocol: start a host process and talk to it.

The server never imports QGIS. It runs QGIS in a separate host process (headless worker or
QGIS Desktop plugin) and exchanges JSON-RPC messages with it. This keeps the server free
of QGIS imports and means a QGIS crash or out-of-memory kill cannot take the MCP session down
(ADR-0012).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import itertools
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from mcp_for_qgis import __version__, hostlib, qgis_env
from mcp_for_qgis_protocol import PROTOCOL_VERSION, framing, jsonrpc
from mcp_for_qgis_protocol.errors import ErrorCode, ProtocolError

log = logging.getLogger(__name__)

ProgressCallback = Callable[[float, float | None, str | None], None]

#: Lines of host stderr kept for error reports.
STDERR_TAIL = 40


class HostError(Exception):
    """The host could not be reached, crashed, timed out or answered with a protocol error."""

    def __init__(
        self, message: str, *, code: ErrorCode = ErrorCode.HOST_UNAVAILABLE, stderr: str = ""
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.stderr = stderr


class RpcHost:
    """The JSON-RPC side shared by every host transport: requests, responses and progress.

    Subclasses provide the transport (:meth:`_write`), the lifecycle (``start`` / ``stop`` /
    ``alive``) and feed received lines to :meth:`_handle_line`.
    """

    #: What kind of host this is: ``"subprocess"`` (a QGIS the server owns) or ``"desktop"``
    #: (the user's QGIS window, which the server never closes).
    kind = "subprocess"

    def __init__(self, *, start_timeout: float, call_timeout: float) -> None:
        self.start_timeout = start_timeout
        self.call_timeout = call_timeout
        self.host_info: dict[str, Any] = {}
        self.restarts = 0
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._progress: dict[str, ProgressCallback] = {}
        self._start_lock = asyncio.Lock()
        #: ``tools.cancel`` messages on their way (kept so they are not garbage-collected).
        self._cancels: set[asyncio.Future[None]] = set()
        #: Safety policy sent in the handshake, for hosts that do not take it from their
        #: environment (QGIS Desktop is already running).
        self.handshake_policy: dict[str, Any] | None = None

    # ------------------------------------------------------------------ lifecycle (subclass)

    @property
    def alive(self) -> bool:
        """True while the host can take requests."""
        raise NotImplementedError

    async def start(self) -> dict[str, Any]:
        """Connect (starting the host if needed), shake hands and return the host info."""
        raise NotImplementedError

    async def stop(self) -> None:
        """Disconnect (and, for a host the server owns, stop it)."""
        raise NotImplementedError

    async def kill(self) -> None:
        """Stop at once (cancellation, runaway job)."""
        await self.stop()

    def stderr_tail(self) -> str:
        """The host's recent diagnostic output, if the transport has any."""
        return ""

    async def _write(self, data: bytes) -> None:
        raise NotImplementedError

    async def ensure_started(self) -> bool:
        """Start the host if it is not running. Returns True if a (re)start happened."""
        if self.alive and self.host_info:
            return False
        was_started = bool(self.host_info)
        await self.start()
        if was_started:
            self.restarts += 1
        return True

    async def _hello(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        hello = await self.request(
            "host.hello",
            {
                "protocol_versions": [PROTOCOL_VERSION],
                "client": {"name": "mcp-for-qgis", "version": __version__},
                **({"policy": self.handshake_policy} if self.handshake_policy else {}),
                **(extra or {}),
            },
            timeout=self.start_timeout,
        )
        self.host_info = dict(hello.get("host", {}))
        return self.host_info

    # ------------------------------------------------------------------ requests

    async def request(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None
    ) -> Any:
        """Send a request and wait for its result.

        Raises:
            HostError: On timeout, host exit or a JSON-RPC error response.
        """
        if not self.alive:
            raise HostError("The QGIS host is not running.", stderr=self.stderr_tail())
        msg_id = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = future
        try:
            await self._write(framing.encode(jsonrpc.request(msg_id, method, params)))
        except (ConnectionError, RuntimeError, OSError) as exc:
            self._pending.pop(msg_id, None)
            raise HostError(f"Lost the connection to the QGIS host: {exc}") from exc
        wait = self.call_timeout if timeout is None else timeout
        try:
            return await asyncio.wait_for(future, timeout=wait)
        except asyncio.TimeoutError:
            raise HostError(
                f"The QGIS host did not answer '{method}' within {wait:.0f} s. It may still be "
                "working; later calls will queue behind it.",
                code=ErrorCode.TIMEOUT,
            ) from None
        finally:
            self._pending.pop(msg_id, None)

    async def list_toolsets(self) -> list[dict[str, Any]]:
        """Return the host's toolsets with tool schemas (``tools.list``)."""
        result = await self.request("tools.list", timeout=self.start_timeout)
        return list(result.get("toolsets", []))

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        progress: ProgressCallback | None = None,
        timeout: float | None = None,
        confirm: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run a tool on the host and return its wire-form result.

        ``confirm`` asks a host that can show dialogs (QGIS Desktop) to get the user's approval
        first; see ADR-0027.
        """
        call_id = f"c{next(self._ids)}"
        if progress is not None:
            self._progress[call_id] = progress
        params: dict[str, Any] = {"name": name, "arguments": arguments or {}, "call_id": call_id}
        if confirm is not None:
            params["confirm"] = confirm
        try:
            result = await self.request("tools.call", params, timeout=timeout)
        except asyncio.CancelledError:
            self._cancel_on_host(call_id)  # the client gave up: stop the work in QGIS too
            raise
        except HostError as exc:
            if exc.code == ErrorCode.TIMEOUT:
                self._cancel_on_host(call_id)
            raise
        finally:
            self._progress.pop(call_id, None)
        if not isinstance(result, dict) or "is_error" not in result:
            raise HostError(f"Malformed tool result from host: {result!r:.200}")
        return result

    def _cancel_on_host(self, call_id: str) -> None:
        """Tell a host that listens while it works (QGIS Desktop) to stop a call.

        Sent without waiting: the caller is being cancelled itself. Other hosts read their
        next message only after the call, so nothing is sent to them.
        """
        if not self.host_info.get("cancel") or not self.alive:
            return

        async def send() -> None:
            message = jsonrpc.notification("tools.cancel", {"call_id": call_id})
            with contextlib.suppress(ConnectionError, RuntimeError, OSError):
                await self._write(framing.encode(message))

        task = asyncio.ensure_future(send())
        self._cancels.add(task)
        task.add_done_callback(self._cancels.discard)

    # ------------------------------------------------------------------ incoming

    def _handle_line(self, line: bytes) -> None:
        try:
            msg = jsonrpc.validate_message(framing.decode(line))
        except ProtocolError as exc:
            log.warning("bad frame from host: %s", exc.message)
            return
        if jsonrpc.is_response(msg):
            future = self._pending.get(msg["id"]) if isinstance(msg.get("id"), int) else None
            if future is None or future.done():
                return
            if "error" in msg:
                err = msg["error"]
                future.set_exception(
                    HostError(
                        f"Host error {err.get('code')}: {err.get('message')}",
                        code=_error_code(err.get("code")),
                    )
                )
            else:
                future.set_result(msg["result"])
        elif msg.get("method") == "progress":
            params = msg.get("params") or {}
            callback = self._progress.get(str(params.get("call_id")))
            if callback is not None:
                callback(
                    float(params.get("progress", 0)), params.get("total"), params.get("message")
                )

    def _fail_pending(self, exc: HostError) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()


class HostClient(RpcHost):
    """Runs one host subprocess and multiplexes requests to it.

    Args:
        command: Command that starts the host and makes it speak the protocol on stdio,
            e.g. ``[qgis_python, "-m", "mcp_for_qgis_host.headless"]``.
        env: Extra environment variables for the host.
        start_timeout: Seconds to wait for the handshake.
        call_timeout: Default seconds to wait for a tool call.
        temp_dir: Private temporary folder for the host (QGIS and GRASS scratch files). It is
            deleted when the host stops, even if it was killed. ``None`` uses the system one.
    """

    def __init__(
        self,
        command: list[str],
        *,
        env: Mapping[str, str] | None = None,
        start_timeout: float = 120.0,
        call_timeout: float = 600.0,
        temp_dir: str | None = None,
    ) -> None:
        super().__init__(start_timeout=start_timeout, call_timeout=call_timeout)
        self.command = command
        self.env = dict(env or {})
        self.temp_dir = temp_dir
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL)
        self._tasks: list[asyncio.Task[None]] = []

    # ------------------------------------------------------------------ lifecycle

    @property
    def alive(self) -> bool:
        """True while the host process is running."""
        return self._proc is not None and self._proc.returncode is None

    def stderr_tail(self) -> str:
        """The last lines the host wrote to stderr (for diagnostics)."""
        return "\n".join(self._stderr)

    async def start(self) -> dict[str, Any]:
        """Start the host (if not running) and perform the handshake; return the host info.

        Raises:
            HostError: If the process cannot start or the handshake fails.
        """
        async with self._start_lock:
            if self.alive and self.host_info:
                return self.host_info
            await self._spawn()
            try:
                return await self._hello()
            except HostError:
                await self.stop()
                raise

    async def _spawn(self) -> None:
        # Windows: QGIS's DLL paths and data folders (runs QGIS's launcher once, then cached).
        extra = await asyncio.to_thread(qgis_env.environment_for, self.command[0])
        env = {
            **os.environ,
            **extra,
            "PYTHONNOUSERSITE": "1",
            **self.env,
        }
        env = hostlib.with_host_path(env)
        if self.temp_dir:
            Path(self.temp_dir).mkdir(parents=True, exist_ok=True)
            env.update(TMPDIR=self.temp_dir, TEMP=self.temp_dir, TMP=self.temp_dir)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=framing.MAX_FRAME_BYTES,
                # Own process group, so killing the host also kills GRASS/GDAL child processes.
                start_new_session=sys.platform != "win32",
            )
        except OSError as exc:
            raise HostError(f"Could not start the QGIS host {self.command[0]!r}: {exc}") from exc
        self.host_info = {}
        self._stderr.clear()
        self._tasks = [
            asyncio.create_task(self._read_stdout(self._proc)),
            asyncio.create_task(self._read_stderr(self._proc)),
        ]

    async def _write(self, data: bytes) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise ConnectionError("no host process")
        proc.stdin.write(data)
        await proc.stdin.drain()

    async def stop(self) -> None:
        """Ask the host to exit, then make sure it has."""
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            with contextlib.suppress(Exception):
                await self.request("host.shutdown", timeout=5)
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                _kill_tree(proc)
                await proc.wait()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        self._proc = None
        if self.temp_dir:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        # The reader may have been cancelled before it could fail outstanding requests.
        self._fail_pending(
            HostError(f"The QGIS host stopped (code {proc.returncode}).", stderr=self.stderr_tail())
        )

    async def kill(self) -> None:
        """Kill the host at once (cancellation, runaway job), then clean up."""
        proc = self._proc
        if proc is not None and proc.returncode is None:
            _kill_tree(proc)
            await proc.wait()
        elif proc is not None:
            _kill_tree(proc)  # the host is gone, but its children may not be
        await self.stop()

    # ------------------------------------------------------------------ readers

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:  # frame over the limit
                    log.error("host sent an oversized frame; dropping it")
                    continue
                if not line:
                    break
                if line.strip():
                    self._handle_line(line)
        finally:
            code = await proc.wait()
            self._fail_pending(
                HostError(
                    f"The QGIS host exited (code {code}). Any unsaved project state is lost.",
                    stderr=self.stderr_tail(),
                )
            )

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip()
            if text:
                self._stderr.append(text)
                log.debug("host: %s", text)


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill a host and every process it started (GRASS modules, GDAL utilities)."""
    if sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    elif proc.returncode is None:  # pragma: no cover - Windows
        # No process groups: taskkill /T walks the tree (a venv's python.exe is a launcher
        # whose child is the real interpreter, and GRASS/GDAL tools are its children). Only
        # while the host runs: afterwards its process id may belong to another program.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(  # noqa: S603 - fixed argv
                [_taskkill(), "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                check=False,
            )
    with contextlib.suppress(ProcessLookupError):
        proc.kill()


def _taskkill() -> str:  # pragma: no cover - Windows
    root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    path = os.path.join(root, "System32", "taskkill.exe")
    return path if os.path.isfile(path) else "taskkill"


def _error_code(value: Any) -> ErrorCode:
    try:
        return ErrorCode(int(value))
    except (TypeError, ValueError):
        return ErrorCode.INTERNAL_ERROR
