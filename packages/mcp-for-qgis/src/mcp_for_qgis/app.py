# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The MCP for QGIS application core: host management, catalogue and validated tool dispatch.

Transport-agnostic: the MCP adapter (:mod:`mcp_for_qgis.mcp_server`) and tests both drive it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from mcp_for_qgis.batch import BATCH_RUN, BATCH_TOOLSET, run_batch
from mcp_for_qgis.catalog import Catalog, ToolsetEntry
from mcp_for_qgis.hosts import HostClient, HostError, ProgressCallback, RpcHost
from mcp_for_qgis.job_tools import JOB_TOOLS, JOBS_TOOLSET, run_job_tool, with_wait_argument
from mcp_for_qgis.jobs import JobManager, WorkerPool
from mcp_for_qgis.policy import Policy
from mcp_for_qgis.results import error_result
from mcp_for_qgis_protocol import ToolSpec

#: Checks a call before it runs; returns a wire-form refusal or None (see mcp_for_qgis.gate).
CallCheck = Callable[[ToolSpec], Awaitable[dict[str, Any] | None]]

SAFETY_TOOLSET = ToolsetEntry(
    name="safety",
    version="1",
    description="The safety policy this server runs under: permission mode and restrictions.",
    tools=(
        ToolSpec(
            toolset="safety",
            name="status",
            description=(
                "The safety policy in force: permission mode (read-only, ask, allow), whether "
                "python_execute and the network are allowed, folders files may be written to, "
                "blocked tools and protected layers, and the policy files they come from. "
                "Refusals with codes tool_blocked, read_only_mode, approval_required, "
                "not_approved, network_disabled, protected_layer or path_not_allowed come from "
                "this policy: tell the user rather than working around them."
            ),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            title="Safety policy",
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    ),
)

log = logging.getLogger(__name__)


class McpForQgisApp:
    """Owns the QGIS host connection, the tool catalogue and the job engine.

    Args:
        host: The interactive QGIS host (holds the project): a headless subprocess, or the
            user's QGIS Desktop.
        workers: Maximum background worker hosts for Processing jobs; 0 runs Processing on
            the interactive host (no jobs).
        job_wait: Default seconds a ``processing.run`` call waits before returning a job handle.
        job_timeout: Seconds a job may run before it is killed.
        worker_idle: Seconds an idle worker is kept.
        policy: The safety policy.
        worker_command: Command that starts a headless host for workers (defaults to the
            interactive host's command; required when the interactive host is QGIS Desktop).
    """

    def __init__(
        self,
        host: RpcHost,
        *,
        workers: int = 0,
        job_wait: float = 45.0,
        job_timeout: float = 6 * 3600.0,
        worker_idle: float = 300.0,
        policy: Policy | None = None,
        worker_command: list[str] | None = None,
    ) -> None:
        self.host = host
        self.policy = policy or Policy()
        # The host enforces paths and protected layers: a headless host reads the policy from
        # its environment, QGIS Desktop receives it in the handshake.
        host_env = self.policy.host_env()
        worker_env = dict(host_env)
        if isinstance(host, HostClient):
            host.env.update(host_env)
            worker_env = host.env  # workers run like the interactive host
            worker_command = worker_command or host.command
        else:
            host.handshake_policy = json.loads(next(iter(host_env.values())))
        self.catalog = Catalog()
        self.catalog.add_local(SAFETY_TOOLSET)
        self.catalog.add_local(BATCH_TOOLSET)
        self.startup_error: str | None = None
        self.jobs: JobManager | None = None
        self._start_task: asyncio.Task[None] | None = None
        self._listeners: list[Callable[[], Awaitable[None]]] = []
        self._fingerprint = self.catalog.fingerprint()
        if workers > 0:
            if worker_command is None:
                raise ValueError("workers need a worker_command (the headless host command)")
            command = worker_command

            def make_worker() -> HostClient:
                assert self.jobs is not None
                return HostClient(
                    command,
                    env=worker_env,
                    start_timeout=host.start_timeout,
                    call_timeout=host.call_timeout,
                    temp_dir=str(self.jobs.root / "workers" / uuid.uuid4().hex[:8]),
                )

            pool = WorkerPool(make_worker, size=workers, idle_timeout=worker_idle)
            desktop = host.kind == "desktop"
            self.jobs = JobManager(
                self.call_host, pool, wait=job_wait, timeout=job_timeout, keep_outputs=desktop,
                output_base=(lambda: host.host_info.get("temp_folder")) if desktop else None,
            )  # fmt: skip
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
        confirm: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run a host tool by qualified name, turning host failures into error results."""
        try:
            return await self.host.call_tool(name, arguments, progress=progress, confirm=confirm)
        except HostError as exc:
            return error_result(
                "host_error",
                exc.message,
                self._recovery_hint(),
                stderr=exc.stderr[-2000:] if exc.stderr else None,
            )

    async def call(
        self,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        progress: ProgressCallback | None = None,
        check: CallCheck | None = None,
    ) -> dict[str, Any]:
        """Run a tool by any accepted name; always return a wire-form result.

        ``check`` (the permission gate) sees the resolved tool before it runs and may refuse.
        """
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
                    "Ask the user to open QGIS and start the MCP for QGIS server from the "
                    "MCP for QGIS panel; then call again."
                    if self.host.kind == "desktop"
                    else "Run `mcp-for-qgis doctor` in a terminal to diagnose the QGIS "
                    "installation.",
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
        confirm: dict[str, Any] | None = None
        if check is not None:
            refusal = await check(spec)
            if refusal is not None and "confirm" in refusal and "is_error" not in refusal:
                confirm = refusal["confirm"]  # the host asks the user (QGIS Desktop)
            elif refusal is not None:
                return refusal
        if qualified == "safety.status":
            return {"is_error": False, "data": self.policy.summary(), "warnings": []}
        if qualified in JOB_TOOLS and self.jobs is not None:
            return await run_job_tool(self.jobs, qualified, dict(arguments or {}), spec, progress)
        if qualified == BATCH_RUN:
            return self._mark_restart(
                await self._run_batch(dict(arguments or {}), spec, progress, confirm), restarted
            )
        if qualified == "processing.run" and self.jobs is not None:
            problems = _wait_problems(arguments or {})
            if problems:
                return error_result("invalid_arguments", problems)
            result = await self.jobs.run_processing(
                dict(arguments or {}), progress=progress, confirm=confirm
            )
            return self._mark_restart(result, restarted)
        try:
            result = await self.host.call_tool(
                qualified, arguments, progress=progress, confirm=confirm
            )
        except HostError as exc:
            if spec.read_only and not restarted and not self.host.alive:
                # The host died (often before it even read the call). A read-only call is safe
                # to repeat once on a fresh host; the restart warning tells the agent what it lost.
                return await self.call(name, arguments, progress=progress)
            return error_result(
                "host_error",
                exc.message,
                self._recovery_hint(),
                stderr=exc.stderr[-2000:] if exc.stderr else None,
            )
        return self._mark_restart(result, restarted)

    def _recovery_hint(self) -> str:
        if self.host.kind == "desktop":
            return ("If QGIS was closed or its MCP for QGIS server stopped, the next call "
                    "reconnects once it is running again.")  # fmt: skip
        return "If the host crashed, the next call restarts it with an empty project."

    async def _run_batch(
        self,
        arguments: dict[str, Any],
        spec: ToolSpec,
        progress: ProgressCallback | None,
        confirm: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """batch.run: each set goes the way a processing.run call does."""
        pattern = self.policy.blocked("processing.run")
        if pattern is not None:  # a batch is no way around a blocked processing_run
            return error_result(
                "tool_blocked",
                f"batch_run runs processing_run, which is blocked by the MCP for QGIS policy (rule "
                f"'{pattern}').",
                "Ask the user to change [tools] blocked in their policy file.",
                refused_by="policy",
            )

        async def run_one(call: dict[str, Any], first: bool, report: bool) -> dict[str, Any]:
            # the user's approval (asked in QGIS Desktop) covers the batch: sent with run 0
            asked = confirm if first else None
            own = progress if report else None  # runs side by side report as a batch instead
            if self.jobs is not None:
                wait = self.jobs.timeout or 86_400.0
                return await self.jobs.run_processing(
                    {**call, "wait": wait}, progress=own, confirm=asked
                )
            return await self.call_host("processing.run", call, progress=own, confirm=asked)

        workers = self.jobs.pool.size if self.jobs is not None else 1
        return await run_batch(arguments, spec, run_one, workers=workers, progress=progress)

    def _mark_restart(self, result: dict[str, Any], restarted: bool) -> dict[str, Any]:
        if restarted and self.host.restarts and self.host.kind == "desktop":
            new = bool(getattr(self.host, "new_session", False))
            result.setdefault("warnings", []).insert(0, {
                "code": "desktop_reconnected",
                "severity": "critical" if new else "info",
                "message": "Reconnected to a different QGIS session: the project, layers and "
                "changes log you knew are gone. Look at the workspace again before acting."
                if new else "The connection to QGIS was re-established (same QGIS session).",
            })  # fmt: skip
            return result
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
