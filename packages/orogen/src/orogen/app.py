# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The Orogen application core: host management, catalogue and validated tool dispatch.

Transport-agnostic: the MCP adapter (:mod:`orogen.mcp_server`) and tests both drive it.
"""

from __future__ import annotations

import logging
from typing import Any

from orogen.catalog import Catalog
from orogen.hosts import HostClient, HostError
from orogen.results import error_result

log = logging.getLogger(__name__)


class OrogenApp:
    """Owns the QGIS host connection and the tool catalogue."""

    def __init__(self, host: HostClient) -> None:
        self.host = host
        self.catalog = Catalog()
        self.startup_error: str | None = None

    async def start(self) -> None:
        """Start the host and load its catalogue.

        Failures are kept, not raised, so the MCP server still comes up and can explain the
        problem to the agent.
        """
        try:
            await self.host.start()
            self.catalog.load(await self.host.list_toolsets())
            self.startup_error = None
            log.info("host ready: %s, %d tools", self.host.host_info, len(self.catalog))
        except HostError as exc:
            self.startup_error = _describe_host_error(exc)
            log.error("QGIS host failed to start: %s", self.startup_error)

    async def close(self) -> None:
        """Stop the host."""
        await self.host.stop()

    async def call(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """Run a tool by any accepted name; always return a wire-form result."""
        restarted = False
        if not self.host.alive or not len(self.catalog):
            try:
                restarted = await self.host.ensure_started()
                if not len(self.catalog):
                    self.catalog.load(await self.host.list_toolsets())
                self.startup_error = None
            except HostError as exc:
                self.startup_error = _describe_host_error(exc)
                return error_result(
                    "host_unavailable",
                    f"The QGIS host is not available: {exc.message}",
                    "Run `orogen doctor` in a terminal to diagnose the QGIS installation.",
                    stderr=exc.stderr[-2000:] if exc.stderr else None,
                )

        spec = self.catalog.get(name)
        if spec is None:
            close = self.catalog.suggest(name)
            return error_result(
                "unknown_tool",
                f"Unknown tool '{name}'.",
                f"Did you mean: {', '.join(close)}?"
                if close
                else "Use search_tools or list_toolsets to find tools.",
                close=close,
            )
        try:
            result = await self.host.call_tool(spec.qualified_name, arguments)
        except HostError as exc:
            if spec.read_only and not restarted and not self.host.alive:
                # The host died (often before it even read the call). A read-only call is safe
                # to repeat once on a fresh host; the restart warning tells the agent what it lost.
                return await self.call(name, arguments)
            return error_result(
                "host_error",
                exc.message,
                "If the host crashed, the next call restarts it with an empty project.",
                stderr=exc.stderr[-2000:] if exc.stderr else None,
            )
        if restarted and self.host.restarts:
            result.setdefault("warnings", []).insert(
                0,
                {
                    "code": "host_restarted",
                    "severity": "critical",
                    "message": "The QGIS host had stopped and was restarted before this call. "
                    "Layers and unsaved changes from before are gone; reload what you need.",
                },
            )
        return result


def _describe_host_error(exc: HostError) -> str:
    tail = exc.stderr.strip().splitlines()[-5:] if exc.stderr else []
    return exc.message + (("\nHost stderr:\n" + "\n".join(tail)) if tail else "")
