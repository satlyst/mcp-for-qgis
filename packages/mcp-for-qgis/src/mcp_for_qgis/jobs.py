# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The job engine: long Processing runs in separate, killable QGIS worker processes.

Why (ADR-0009, ADR-0012, stress benchmark L-03/L-41/L-45/L-52/L-57): a long run on the
interactive host blocks every other call, a hung GDAL call cannot be interrupted, and a
client timeout loses the result. Here:

1. The **interactive host** checks the call and makes a portable plan (``processing.plan``):
   layers become data sources, every output gets a staging path. Bad parameters fail at once
   and nothing starts.
2. A **worker host** (its own QGIS process) runs the plan and reports progress. Cancelling a
   job kills the worker, which always works, even inside a GDAL call.
3. On success the server moves staged files into place (outputs are atomic: a failed or
   cancelled run leaves nothing at the destination) and adds layers to the interactive
   project.

The caller waits up to a budget; if the run takes longer it gets a job handle and continues
with ``jobs.status`` / ``jobs.cancel``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_for_qgis.hosts import HostClient, HostError, ProgressCallback
from mcp_for_qgis.results import error_result
from mcp_for_qgis_protocol.errors import ErrorCode

log = logging.getLogger(__name__)

#: Finished jobs kept for ``jobs.status`` / ``jobs.list``.
KEEP_FINISHED = 200

#: Layer output kinds that are added to the interactive project.
LAYER_KINDS = ("vector", "raster", "mesh", "pointcloud", "vectortile")

HostCall = Callable[..., Any]


# ---------------------------------------------------------------------------------- workers


class WorkerPool:
    """At most ``size`` worker hosts, started on demand and stopped when idle.

    Args:
        factory: Creates a (not yet started) worker host client.
        size: Maximum number of workers running at once.
        idle_timeout: Seconds an idle worker is kept before it is stopped.
    """

    def __init__(
        self, factory: Callable[[], HostClient], size: int = 2, idle_timeout: float = 300.0
    ) -> None:
        self.factory = factory
        self.size = max(1, size)
        self.idle_timeout = idle_timeout
        self._idle: list[tuple[HostClient, float]] = []
        self._busy: set[HostClient] = set()
        self._cond = asyncio.Condition()
        self._reaper: asyncio.Task[None] | None = None

    @property
    def running(self) -> int:
        """Worker processes alive right now (idle or busy)."""
        return len(self._busy) + len(self._idle)

    async def acquire(self) -> HostClient:
        """A started worker, waiting for one to free up if all are busy.

        Raises:
            HostError: If a new worker cannot start.
        """
        self._ensure_reaper()
        async with self._cond:
            while True:
                while self._idle:
                    worker, _ = self._idle.pop()
                    if worker.alive:
                        self._busy.add(worker)
                        return worker
                    await worker.stop()
                if len(self._busy) < self.size:
                    worker = self.factory()
                    self._busy.add(worker)
                    break
                await self._cond.wait()
        try:
            await worker.start()
        except (HostError, asyncio.CancelledError):
            await worker.kill()
            async with self._cond:
                self._busy.discard(worker)
                self._cond.notify()
            raise
        return worker

    async def release(self, worker: HostClient) -> None:
        """Return a worker after a job. Dead workers are dropped."""
        async with self._cond:
            self._busy.discard(worker)
            if worker.alive:
                self._idle.append((worker, time.monotonic()))
            self._cond.notify()
        if not worker.alive:
            await worker.stop()

    async def discard(self, worker: HostClient) -> None:
        """Kill a worker (cancellation, timeout) and free its slot."""
        await worker.kill()
        async with self._cond:
            self._busy.discard(worker)
            self._cond.notify()

    async def close(self) -> None:
        """Stop every worker."""
        if self._reaper is not None:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper
            self._reaper = None
        workers = [w for w, _ in self._idle] + list(self._busy)
        self._idle.clear()
        self._busy.clear()
        await asyncio.gather(*(w.stop() for w in workers), return_exceptions=True)

    def _ensure_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap())

    async def _reap(self) -> None:
        interval = max(1.0, min(30.0, self.idle_timeout / 4))
        while True:
            await asyncio.sleep(interval)
            now = time.monotonic()
            async with self._cond:
                stale = [w for w, t in self._idle if now - t >= self.idle_timeout]
                self._idle = [(w, t) for w, t in self._idle if w not in stale]
            for worker in stale:
                log.info("stopping idle worker")
                await worker.stop()


# ---------------------------------------------------------------------------------- jobs


@dataclass
class Job:
    """One background run."""

    id: str
    algorithm: str
    plan: dict[str, Any]
    plan_warnings: list[dict[str, Any]]
    add_to_project: bool
    overwrite: bool
    state: str = "queued"
    progress: float | None = None
    message: str | None = None
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    result: dict[str, Any] | None = None
    worker: HostClient | None = None
    task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)
    listeners: list[ProgressCallback] = field(default_factory=list)

    @property
    def finished_ok(self) -> bool:
        """True once the job has finished, whatever the outcome."""
        return self.done.is_set()

    def on_progress(self, progress: float, total: float | None, message: str | None) -> None:
        """Progress from the worker: keep it and pass it to whoever is waiting."""
        self.progress = round(100.0 * progress / total, 1) if total else round(progress, 1)
        if message:
            self.message = message
        for listener in list(self.listeners):
            with contextlib.suppress(Exception):
                listener(progress, total, message)

    def status(self) -> dict[str, Any]:
        """Plain status, safe to send to the agent."""
        end = self.finished or time.time()
        return {
            "job_id": self.id,
            "algorithm": self.algorithm,
            "state": self.state,
            "progress_percent": self.progress,
            "message": self.message,
            "elapsed_seconds": round(end - (self.started or self.created), 1),
            "queued_seconds": round((self.started or end) - self.created, 1),
        }


class JobManager:
    """Runs ``processing.run`` calls as background jobs on worker hosts.

    Args:
        host_call: ``async (tool, arguments, progress=None) -> wire result`` on the
            interactive host.
        pool: Worker hosts.
        wait: Default seconds a caller waits before getting a job handle.
        timeout: Seconds a job may run before it is killed.
        root: Folder for outputs given no path (deleted when the server stops, like QGIS
            temporary outputs).
    """

    def __init__(
        self,
        host_call: HostCall,
        pool: WorkerPool,
        *,
        wait: float = 45.0,
        timeout: float = 6 * 3600.0,
        root: Path | None = None,
        keep_outputs: bool = False,
        output_base: Callable[[], str | None] | None = None,
    ) -> None:
        self.host_call = host_call
        #: Keep job outputs when closing: QGIS Desktop's project still uses them (ADR-0027).
        self.keep_outputs = keep_outputs
        self.pool = pool
        self.wait = wait
        self.timeout = timeout
        # "processing_" in the name lets project.save recognise these as temporary outputs.
        self.root = (
            root or Path(tempfile.gettempdir()) / f"processing_mcp_for_qgis_{uuid.uuid4().hex}"
        )
        #: Where job outputs go instead of ``root``, asked per job: QGIS Desktop's own
        #: Processing temp folder, which QGIS deletes when it exits (ADR-0027).
        self.output_base = output_base
        self._jobs: dict[str, Job] = {}
        self._background: set[asyncio.Future[Any]] = set()

    # -------------------------------------------------------------- public API

    async def run_processing(
        self,
        arguments: dict[str, Any],
        *,
        progress: ProgressCallback | None = None,
        confirm: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Plan on the interactive host, run on a worker, wait up to the budget.

        ``confirm`` (ask mode, QGIS Desktop) goes with the plan: the host asks the user there,
        before anything runs, and also applies its own blocked tools to the run.
        """
        args = dict(arguments)
        wait = args.pop("wait", None)
        wait = self.wait if wait is None else max(0.0, float(wait))
        job_id = "j" + uuid.uuid4().hex[:10]
        plan_args = {
            "algorithm": args.get("algorithm"),
            "parameters": args.get("parameters", {}),
            "output_dir": str(self._output_dir(job_id)),
            "output_names": args.get("output_names") or {},
            "overwrite": bool(args.get("overwrite", False)),
        }
        extra = {"confirm": confirm} if confirm is not None else {}
        planned = await self.host_call("processing.plan", plan_args, **extra)
        if planned.get("is_error"):
            return dict(planned)
        plan = planned["data"]
        if not plan.get("portable", True):
            # An input exists only in the interactive QGIS (a memory layer): run it there.
            result = dict(await self.host_call("processing.run", args, progress=progress))
            if not result.get("is_error"):
                result.setdefault("warnings", []).append(
                    _warning(
                        "ran_in_foreground",
                        f"Ran in the interactive QGIS, not as a background job: {plan['reason']}. "
                        "Background runs (with cancellation) need inputs that are complete on "
                        "disk: export the layer to a file, or save its edits.",
                        "info",
                    )
                )
            return result
        job = Job(
            id=job_id,
            algorithm=str(plan.get("algorithm")),
            plan=plan,
            plan_warnings=list(planned.get("warnings", [])),
            add_to_project=bool(args.get("add_to_project", True)),
            overwrite=bool(args.get("overwrite", False)),
        )
        self._remember(job)
        job.task = asyncio.create_task(self._execute(job))
        return await self.await_job(job, wait, progress=progress, cancel_on_abort=True)

    async def await_job(
        self,
        job: Job,
        wait: float,
        *,
        progress: ProgressCallback | None = None,
        cancel_on_abort: bool = False,
    ) -> dict[str, Any]:
        """The job's result if it finishes within ``wait`` seconds, else a job handle."""
        if progress is not None:
            job.listeners.append(progress)
        try:
            if wait > 0 and not job.done.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(job.done.wait()), timeout=wait)
        except asyncio.CancelledError:
            if cancel_on_abort and not job.done.is_set():
                # The client gave up on this request: do not leave the work running unseen.
                task = asyncio.ensure_future(self.cancel(job.id))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
            raise
        finally:
            if progress is not None and progress in job.listeners:
                job.listeners.remove(progress)
        return self.view(job)

    def get(self, job_id: str) -> Job | None:
        """A job by id."""
        return self._jobs.get(job_id)

    def jobs(self) -> list[Job]:
        """Every known job, newest first."""
        return sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)

    def view(self, job: Job) -> dict[str, Any]:
        """Wire result for a job: its final result once done, else a handle."""
        if job.done.is_set() and job.result is not None:
            return job.result
        note = (
            "waiting for a free worker"
            if job.state == "queued"
            else f"running ({job.progress or 0:.0f}%)"
        )
        handle = _warning(
            "job_running",
            f"Job {job.id} is still {note}; it continues in a background QGIS worker. "
            f"Call jobs_status(job_id='{job.id}', wait=60) for the result, or jobs_cancel to "
            "stop it. Outputs appear only when it succeeds.",
            "info",
        )
        return {
            "is_error": False,
            "data": job.status(),
            "text": None,
            "warnings": [*job.plan_warnings, handle],
            "complete": False,
        }

    async def cancel(self, job_id: str) -> Job | None:
        """Stop a job. Queued jobs never start; running ones have their worker killed."""
        job = self._jobs.get(job_id)
        if job is None or job.done.is_set():
            return job
        if job.state == "finishing":  # outputs are being moved into place: let it complete
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(job.done.wait()), timeout=60)
            return job
        job.cancel_requested = True
        if job.worker is not None:
            await self.pool.discard(job.worker)
        elif job.task is not None:
            job.task.cancel()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(job.done.wait()), timeout=15)
        return job

    async def close(self) -> None:
        """Cancel unfinished jobs, stop workers and delete temporary outputs.

        With ``keep_outputs`` (QGIS Desktop) the outputs stay: layers in the user's project
        read them. With ``output_base`` they are in QGIS's Processing temp folder, which QGIS
        deletes when it exits, as it does its own temporary outputs.
        """
        for job in self.jobs():
            if not job.done.is_set():
                await self.cancel(job.id)
        await self.pool.close()
        if self.keep_outputs:
            shutil.rmtree(self.root / "workers", ignore_errors=True)
            with contextlib.suppress(OSError):
                self.root.rmdir()  # only if no job wrote anything
        else:
            shutil.rmtree(self.root, ignore_errors=True)

    def _output_dir(self, job_id: str) -> Path:
        base = self.output_base() if self.output_base else None
        return Path(base) / f"mcp_for_qgis_{job_id}" if base else self.root / job_id

    # -------------------------------------------------------------- execution

    async def _execute(self, job: Job) -> None:
        plan = job.plan
        worker: HostClient | None = None
        try:
            for folder in plan.get("staging_dirs", []):
                Path(folder).mkdir(parents=True, exist_ok=True)
            worker = await self.pool.acquire()
            job.worker = worker
            job.state, job.started = "running", time.time()
            if plan.get("project_crs"):
                await worker.call_tool(
                    "project.set_crs",
                    {"crs": plan["project_crs"], "ellipsoid": plan.get("ellipsoid") or "NONE"},
                )
            result = await worker.call_tool(
                "processing.run",
                {
                    "algorithm": plan["algorithm"],
                    "parameters": plan["parameters"],
                    "add_to_project": False,
                },
                progress=job.on_progress,
                timeout=self.timeout,
            )
            job.worker = None
            if not result.get("is_error"):
                job.state = "finishing"
            await self.pool.release(worker)
            worker = None
            if result.get("is_error"):
                self._finish(job, "failed", self._with_plan_warnings(job, dict(result)))
                return
            await self._finish_success(job, dict(result))
        except asyncio.CancelledError:
            if job.state == "finishing":
                raise
            self._finish(job, "cancelled", _cancelled(job))
        except HostError as exc:
            if worker is not None:
                await self.pool.discard(worker)
            if job.cancel_requested:
                self._finish(job, "cancelled", _cancelled(job))
            else:
                timed_out = exc.code == ErrorCode.TIMEOUT
                self._finish(
                    job,
                    "failed",
                    self._with_plan_warnings(
                        job,
                        error_result(
                            "job_timeout" if timed_out else "job_failed",
                            f"Job {job.id} ({job.algorithm}) "
                            + (
                                f"ran longer than {self.timeout:.0f} s and was stopped."
                                if timed_out
                                else f"failed: {exc.message}"
                            ),
                            "Nothing was written to the output paths.",
                            stderr=exc.stderr[-2000:] if exc.stderr else None,
                        ),
                    ),
                )
        except Exception as exc:
            log.exception("job %s crashed", job.id)
            if worker is not None:
                await self.pool.discard(worker)
            self._finish(
                job, "failed", error_result("internal_error", f"Job {job.id} failed: {exc}")
            )
        finally:
            job.worker = None
            if job.state != "succeeded":
                _remove_staging(plan)
            job.done.set()

    async def _finish_success(self, job: Job, result: dict[str, Any]) -> None:
        plan = job.plan
        try:
            moved, replaced = _commit(plan, overwrite=job.overwrite)
        except FileExistsError as exc:
            self._finish(
                job,
                "failed",
                self._with_plan_warnings(
                    job,
                    error_result(
                        "already_exists",
                        f"Job {job.id} finished, but '{exc}' appeared while it ran, so the "
                        "outputs were not moved into place.",
                        "Run again with a new path or overwrite=true.",
                    ),
                ),
            )
            return
        result = _replace_paths(result, moved)
        # The worker's own changes log means nothing in the interactive QGIS (its ids would
        # name other changes there); the layers added below are recorded there instead.
        result.pop("change", None)
        data = result.get("data") or {}
        data["job_id"] = job.id
        warnings = list(result.get("warnings", []))
        if replaced:
            warnings.append(
                _warning(
                    "replaced_sidecars",
                    "Replaced stale companion files left from an earlier output: "
                    + ", ".join(replaced[:10]),
                    "info",
                )
            )
        if job.add_to_project:
            added, change = await self._add_layers(job, data)
            warnings += added
            if change is not None:
                result["change"] = change
        # after the layers: a file added as a layer is logged with that layer
        logged = await self._log_files(job, warnings)
        if logged is not None:
            result["change"] = _merge_changes(result.get("change"), logged)
        result["data"] = data
        result["warnings"] = _dedupe([*job.plan_warnings, *warnings])
        self._finish(job, "succeeded", result)

    async def _log_files(self, job: Job, warnings: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Put the files the worker wrote into the interactive host's changes log.

        The worker's own log is not the user's. Without this a run to an explicit path left
        no trace there, and nothing to revert (audit 2026-12-12).
        """
        token = job.plan.get("token")
        if not token:
            return None
        noted = await self.host_call("processing.finish", {"token": token, "job_id": job.id})
        if noted.get("is_error"):
            message = (noted.get("error") or {}).get("message", "unknown error")
            warnings.append(
                _warning(
                    "outputs_not_logged",
                    f"The output files were written but could not be added to the changes "
                    f"log: {message}",
                    "warning",
                )
            )
            return None
        change = noted.get("change")
        return change if isinstance(change, dict) else None

    async def _add_layers(
        self, job: Job, data: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Add the outputs to the interactive project; returns warnings and the change made.

        With several outputs the change names the first entry and lists them all.
        """
        names = {o["name"]: o.get("layer_name") for o in job.plan.get("outputs", [])}
        warnings: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []
        for out in data.get("outputs", []):
            if out.get("kind") not in LAYER_KINDS or not isinstance(out.get("value"), str):
                continue
            args: dict[str, Any] = {"source": out["value"]}
            if names.get(out["name"]):
                args["name"] = names[out["name"]]
            added = await self.host_call("layers.add", args)
            if added.get("is_error"):
                err = added.get("error", {})
                warnings.append(
                    _warning(
                        "output_not_added",
                        f"Output {out['name']} was written to '{out['value']}' but could not "
                        f"be added to the project: {err.get('message', 'unknown error')}",
                        "warning",
                    )
                )
                continue
            layer = added.get("data") or {}
            out["layer_id"] = layer.get("id")
            out["layer_name"] = layer.get("name")
            warnings += [w for w in added.get("warnings", []) if w.get("code") == "renamed"]
            if isinstance(added.get("change"), dict):
                out["change_id"] = added["change"].get("id")
                changes.append(added["change"])
        if not changes:
            return warnings, None
        lines = [f"{c['id']}: {line}" for c in changes for line in c.get("changes") or []]
        change = {"id": str(changes[0]["id"]), "changes": lines if len(changes) > 1
                  else list(changes[0].get("changes") or []),
                  "revertable": all(bool(c.get("revertable")) for c in changes)}  # fmt: skip
        return warnings, change

    def _finish(self, job: Job, state: str, result: dict[str, Any]) -> None:
        if job.done.is_set():
            return
        job.state, job.result, job.finished = state, result, time.time()
        if state == "succeeded":
            job.progress = 100.0

    @staticmethod
    def _with_plan_warnings(job: Job, result: dict[str, Any]) -> dict[str, Any]:
        result["warnings"] = _dedupe([*job.plan_warnings, *result.get("warnings", [])])
        return result

    def _remember(self, job: Job) -> None:
        self._jobs[job.id] = job
        finished = [j for j in self.jobs() if j.done.is_set()]
        for old in finished[KEEP_FINISHED:]:
            self._jobs.pop(old.id, None)


# ---------------------------------------------------------------------------------- helpers


def _warning(code: str, message: str, severity: str) -> dict[str, Any]:
    return {"code": code, "severity": severity, "message": message, "details": {}}


def _dedupe(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    out = []
    for w in warnings:
        key = (str(w.get("code")), str(w.get("message")))
        if key not in seen:
            seen.add(key)
            out.append(w)
    return out


def _cancelled(job: Job) -> dict[str, Any]:
    return error_result(
        "cancelled",
        f"Job {job.id} ({job.algorithm}) was cancelled.",
        "Nothing was written to the output paths and nothing was added to the project.",
    )


def _merge_changes(first: dict[str, Any] | None, second: dict[str, Any]) -> dict[str, Any]:
    """One change summary for two log entries: the first one's id, every line of both."""
    if first is None:
        return second
    lines = [str(line) for line in first.get("changes") or []]
    if not any(_ENTRY_LINE.match(line) for line in lines):  # one entry: say which
        lines = [f"{first['id']}: {line}" for line in lines]
    lines += [f"{second['id']}: {line}" for line in second.get("changes") or []]
    return {
        "id": str(first["id"]),
        "changes": lines,
        "revertable": bool(first.get("revertable")) and bool(second.get("revertable")),
    }


#: A line of a summary that already covers several log entries ("c12: ...").
_ENTRY_LINE = re.compile(r"^c\d+: ")


def _commit(plan: dict[str, Any], *, overwrite: bool) -> tuple[dict[str, str], list[str]]:
    """Move staged files into place.

    Returns ``({staging folder: destination folder}, [replaced sidecar files])``. Only a
    planned output file counts as a conflict; stale sidecars of the same name (``.tfw``,
    ``.aux.xml``, ``.dbf``...) describe the file being replaced, so they are replaced too.

    Raises:
        FileExistsError: If a planned output file appeared and ``overwrite`` is false. Nothing
            is moved in that case.
    """
    folders: dict[str, str] = {}
    primary: set[Path] = set()
    for out in plan.get("outputs", []):
        final, staged = out.get("final"), out.get("staged")
        if final and staged and final != staged:
            folders[str(Path(staged).parent)] = str(Path(final).parent)
            primary.add(Path(final))
    moves: list[tuple[Path, Path]] = []
    replaced: list[str] = []
    for staging, dest in folders.items():
        src_dir = Path(staging)
        if not src_dir.is_dir():
            continue
        for item in src_dir.iterdir():
            target = Path(dest) / item.name
            if target.exists():
                if target in primary and not overwrite:
                    raise FileExistsError(str(target))
                if target not in primary:
                    replaced.append(str(target))
            moves.append((item, target))
    for item, target in moves:
        if target.is_dir() and not item.is_dir():
            raise FileExistsError(str(target))
        os.replace(item, target)
    for staging in folders:
        with contextlib.suppress(OSError):
            Path(staging).rmdir()
    return folders, replaced


def _remove_staging(plan: dict[str, Any]) -> None:
    for folder in plan.get("staging_dirs", []):
        if Path(folder).name.startswith(".mcp-for-qgis-"):
            shutil.rmtree(folder, ignore_errors=True)


def _replace_paths(result: dict[str, Any], moved: dict[str, str]) -> dict[str, Any]:
    """Point every staged path in a result at its final location."""
    if not moved:
        return result
    text = json.dumps(result)
    for staging, dest in moved.items():
        for sep in ("/", "\\"):
            old = json.dumps(staging + sep)[1:-1]
            new = json.dumps(dest + sep)[1:-1]
            text = text.replace(old, new)
    replaced: dict[str, Any] = json.loads(text)
    return replaced
