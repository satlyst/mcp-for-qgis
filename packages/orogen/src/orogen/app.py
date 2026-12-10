# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The Orogen application core: host management, catalogue and validated tool dispatch.

Transport-agnostic: the MCP adapter (:mod:`orogen.mcp_server`) and tests both drive it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from orogen.catalog import Catalog
from orogen.hosts import HostClient, HostError, ProgressCallback
from orogen.job_tools import JOB_TOOLS, JOBS_TOOLSET, run_job_tool, with_wait_argument
from orogen.jobs import JobManager, WorkerPool
from orogen.results import error_result

log = logging.getLogger(__name__)


class OrogenApp:
    """Owns the QGIS host connection, the tool catalogue and the job engine.

    Args:
        host: The interactive QGIS host (holds the project).
        workers: Maximum background worker hosts for Processing jobs; 0 runs Processing on
            the interactive host (no jobs).
        job_wait: Default seconds a ``processing.run`` call waits before returning a job handle.
        job_timeout: Seconds a job may run before it is killed.
        worker_idle: Seconds an idle worker is kept.
    """

    def __init__(
        self,
        host: HostClient,
        *,
        workers: int = 0,
        job_wait: float = 45.0,
        job_timeout: float = 6 * 3600.0,
        worker_idle: float = 300.0,
    ) -> None:
        self.host = host
        self.catalog = Catalog()
        self.startup_error: str | None = None
        self.jobs: JobManager | None = None
        self._start_task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[], Awaitable[None]]] = []
        self._fingerprint = self.catalog.fingerprint()
        if workers > 0:

            def make_worker() -> HostClient:
                assert self.jobs is not None
                return HostClient(
                    host.command,
                    env=host.env,
                    start_timeout=host.start_timeout,
                    call_timeout=host.call_timeout,
                    temp_dir=str(self.jobs.root / "workers" / uuid.uuid4().hex[:8]),
                )

            pool = WorkerPool(make_worker, size=workers, idle_timeout=worker_idle)
            self.jobs = JobManager(self.call_host, pool, wait=job_wait, timeout=job_timeout)
            self.catalog.add_local(JOBS_TOOLSET)
            self.catalog.patch("processing.run", with_wait_argument)

    async def start(self) -> None:
        """Start the host and load its catalogue.

        Failures are kept, not raised, so the MCP server still comes up and can explain the
        problem to the agent.
        """
        try:
            await self.host.start()
            await self._load_catalog()
            self.startup_error = None
            log.info("host ready: %s, %d tools", self.host.host_info, len(self.catalog))
        except HostError as exc:
            self.startup_error = _describe_host_error(exc)
            log.error("QGIS host failed to start: %s", self.startup_error)

    def start_in_background(self) -> asyncio.Task[None]:
        """Start the host without blocking, so the MCP handshake is answered at once.

        QGIS takes seconds to start (longer than some clients wait for a server, e.g. Codex's
        10 s default); calls made meanwhile wait for the start (:meth:`ready`).
        """
        if self._start_task is None:
            self._start_task = asyncio.ensure_future(self.start())
        return self._start_task

    async def ready(self) -> None:
        """Wait for a background start, if one is running."""
        task = self._start_task
        if task is not None and not task.done():
            await asyncio.shield(task)

    def on_catalog_change(self, listener: Callable[[], Awaitable[None]]) -> None:
        """Call ``listener`` (a coroutine function) whenever the tool list changes."""
        self._listeners.append(listener)

    async def _load_catalog(self) -> None:
        self.catalog.load(await self.host.list_toolsets())
        fingerprint = self.catalog.fingerprint()
        if fingerprint == self._fingerprint:
            return
        self._fingerprint = fingerprint
        for listener in list(self._listeners):
            try:
                await listener()
            except Exception:
                log.warning("catalog change listener failed", exc_info=True)

    async def close(self) -> None:
        """Stop jobs, workers and the host."""
        if self._start_task is not None and not self._start_task.done():
            self._start_task.cancel()
        if self.jobs is not None:
            await self.jobs.close()
        await self.host.stop()

    async def call_host(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Run a host tool by qualified name, turning host failures into error results."""
        try:
            return await self.host.call_tool(name, arguments, progress=progress)
        except HostError as exc:
            return error_result(
                "host_error",
                exc.message,
                "If the host crashed, the next call restarts it with an empty project.",
                stderr=exc.stderr[-2000:] if exc.stderr else None,
            )

    async def call(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        """Run a tool by any accepted name; always return a wire-form result."""
        await self.ready()
        restarted = False
        if not self.host.alive or not len(self.catalog):
            try:
                restarted = await self.host.ensure_started()
                if not len(self.catalog) or restarted:
                    await self._load_catalog()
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
        qualified = spec.qualified_name
        if qualified in JOB_TOOLS and self.jobs is not None:
            return await run_job_tool(self.jobs, qualified, dict(arguments or {}), spec, progress)
        if qualified == "processing.run" and self.jobs is not None:
            problems = _wait_problems(arguments or {})
            if problems:
                return error_result("invalid_arguments", problems)
            result = await self.jobs.run_processing(dict(arguments or {}), progress=progress)
            return self._mark_restart(result, restarted)
        try:
            result = await self.host.call_tool(qualified, arguments, progress=progress)
        except HostError as exc:
            if spec.read_only and not restarted and not self.host.alive:
                # The host died (often before it even read the call). A read-only call is safe
                # to repeat once on a fresh host; the restart warning tells the agent what it lost.
                return await self.call(name, arguments, progress=progress)
            return error_result(
                "host_error",
                exc.message,
                "If the host crashed, the next call restarts it with an empty project.",
                stderr=exc.stderr[-2000:] if exc.stderr else None,
            )
        return self._mark_restart(result, restarted)

    def _mark_restart(self, result: dict[str, Any], restarted: bool) -> dict[str, Any]:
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


def _wait_problems(arguments: dict[str, Any]) -> str | None:
    wait = arguments.get("wait")
    if wait is None or (
        isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait >= 0
    ):
        return None
    return f"wait must be a number of seconds >= 0, got {wait!r}."


def _describe_host_error(exc: HostError) -> str:
    tail = exc.stderr.strip().splitlines()[-5:] if exc.stderr else []
    return exc.message + (("\nHost stderr:\n" + "\n".join(tail)) if tail else "")
