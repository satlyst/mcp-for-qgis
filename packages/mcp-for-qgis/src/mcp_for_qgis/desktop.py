# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Attach to the user's QGIS Desktop (live mode, ADR-0027).

The MCP for QGIS plugin inside QGIS serves the host protocol on a loopback port and announces it in
a connection file (:mod:`mcp_for_qgis_protocol.discovery`). This client finds it, connects, presents
the per-launch token, and then behaves like any other host. Two differences from a headless
host matter:

- The server does **not** own this QGIS. Stopping the server only disconnects; it never asks
  QGIS to quit.
- When the connection drops (the user closed QGIS, or turned the plugin's server off), the next
  call reconnects. If it reaches a *different* QGIS session, the result says so loudly, because
  the project the agent knew is gone.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from mcp_for_qgis.hosts import HostError, RpcHost
from mcp_for_qgis_protocol import discovery, framing
from mcp_for_qgis_protocol.errors import ErrorCode

log = logging.getLogger(__name__)


class DesktopHostClient(RpcHost):
    """A connection to the MCP for QGIS plugin in a running QGIS Desktop.

    Args:
        instance: Name or process id of the QGIS instance; ``None`` attaches to the only one.
        start_timeout: Seconds for connecting and the handshake.
        call_timeout: Default seconds to wait for a tool call.
    """

    kind = "desktop"

    def __init__(
        self,
        instance: str | None = None,
        *,
        start_timeout: float = 20.0,
        call_timeout: float = 600.0,
    ) -> None:
        super().__init__(start_timeout=start_timeout, call_timeout=call_timeout)
        self.instance_name = instance
        self.instance: discovery.Instance | None = None
        #: True after a reconnect reached a different QGIS session than before.
        self.new_session = False
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._last_error = ""

    @property
    def alive(self) -> bool:
        """True while connected."""
        return (
            self._writer is not None
            and not self._writer.is_closing()
            and self._task is not None
            and not self._task.done()
        )

    def stderr_tail(self) -> str:
        """Why the last connection ended, if known."""
        return self._last_error

    async def start(self) -> dict[str, Any]:
        """Find the QGIS instance, connect and shake hands.

        Raises:
            HostError: If no matching QGIS is running, or it refuses the connection or token.
        """
        async with self._start_lock:
            if self.alive and self.host_info:
                return self.host_info
            try:
                found = await asyncio.to_thread(discovery.choose, self.instance_name)
            except discovery.DiscoveryError as exc:
                raise HostError(str(exc), code=ErrorCode.HOST_UNAVAILABLE) from None
            previous = self.instance
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(found.host, found.port, limit=framing.MAX_FRAME_BYTES),
                    timeout=self.start_timeout,
                )
            except (OSError, asyncio.TimeoutError) as exc:
                raise HostError(
                    f"QGIS '{found.name}' (pid {found.pid}) did not accept a connection on port "
                    f"{found.port}: {exc or 'timed out'}."
                ) from None
            self._reader, self._writer = reader, writer
            self._task = asyncio.create_task(self._read(reader))
            try:
                info = await self._hello({"token": found.token})
            except HostError as exc:
                await self.stop()
                raise HostError(
                    f"QGIS '{found.name}' refused the handshake: {exc.message}", code=exc.code
                ) from None
            self.instance = found
            self.new_session = previous is not None and (
                previous.pid != found.pid or previous.started != found.started
            )
            log.info("attached to QGIS '%s' (pid %d, port %d)", found.name, found.pid, found.port)
            return info

    async def _write(self, data: bytes) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            raise ConnectionError("not connected to QGIS")
        writer.write(data)
        await writer.drain()

    async def _read(self, reader: asyncio.StreamReader) -> None:
        reason = "QGIS closed the connection"
        try:
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    log.error("QGIS sent an oversized frame; dropping it")
                    continue
                if not line:
                    break
                if line.strip():
                    self._handle_line(line)
        except (ConnectionError, OSError) as exc:
            reason = f"connection to QGIS lost: {exc}"
        finally:
            self._last_error = reason
            self._fail_pending(
                HostError(
                    f"The connection to QGIS Desktop ended ({reason}). The call may or may not "
                    "have run; check the project before repeating a change."
                )
            )

    async def stop(self) -> None:
        """Disconnect. QGIS keeps running: the user owns it."""
        writer, task = self._writer, self._task
        self._writer = self._reader = None
        self._task = None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._fail_pending(HostError("Disconnected from QGIS Desktop."))
