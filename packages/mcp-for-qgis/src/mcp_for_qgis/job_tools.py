# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The ``jobs`` toolset, implemented by the server: status, list and cancel background runs."""

from __future__ import annotations

import dataclasses
from typing import Any

from mcp_for_qgis.catalog import ToolsetEntry
from mcp_for_qgis.hosts import ProgressCallback
from mcp_for_qgis.jobs import JobManager
from mcp_for_qgis.results import error_result
from mcp_for_qgis_protocol import ToolSpec
from mcp_for_qgis_protocol.validation import validate

#: Longest a single jobs.status call may wait, so clients never time out on it.
MAX_STATUS_WAIT = 300.0

_JOB_ID = {"type": "string", "description": "Job id returned by processing_run (e.g. j1a2b3c4d5e)."}

JOBS_TOOLSET = ToolsetEntry(
    name="jobs",
    version="1",
    description="Background Processing jobs: check progress, get results, cancel.",
    tools=(
        ToolSpec(
            toolset="jobs",
            name="status",
            description=(
                "Status of a background job, or its full result once finished.\n\n"
                "processing_run returns a job handle when an algorithm runs longer than its "
                "wait budget. Pass wait (seconds, at most 300) to block until the job finishes "
                "or the time is up; the result is then exactly what processing_run would have "
                "returned (outputs measured, warnings first)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "job_id": _JOB_ID,
                    "wait": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": MAX_STATUS_WAIT,
                        "default": 0,
                        "description": "Seconds to wait for the job to finish.",
                    },
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
            title="Job status",
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
        ToolSpec(
            toolset="jobs",
            name="list",
            description="List background jobs (newest first) with state and progress.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            title="List jobs",
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
        ToolSpec(
            toolset="jobs",
            name="cancel",
            description=(
                "Cancel a background job. A running job's worker process is killed, so this "
                "works even inside a long GDAL or GRASS call. Nothing is written to the output "
                "paths and nothing is added to the project."
            ),
            input_schema={
                "type": "object",
                "properties": {"job_id": _JOB_ID},
                "required": ["job_id"],
                "additionalProperties": False,
            },
            title="Cancel job",
            destructive=True,
            idempotent=True,
        ),
    ),
)

JOB_TOOLS = {spec.qualified_name for spec in JOBS_TOOLSET.tools}

_WAIT_ARGUMENT = {
    "type": ["number", "null"],
    "minimum": 0,
    "default": None,
    "description": (
        "Seconds to wait for the result before returning a job handle (default set by the "
        "server, about 45). 0 starts the run in the background and returns at once."
    ),
}


def with_wait_argument(spec: ToolSpec) -> ToolSpec:
    """processing.run as the agent sees it: runs in a worker, gains the ``wait`` argument."""
    schema = dict(spec.input_schema)
    schema["properties"] = {**schema.get("properties", {}), "wait": _WAIT_ARGUMENT}
    description = (
        spec.description.rstrip()
        + "\n\nRuns in a background QGIS worker. If it takes longer than ``wait`` seconds you "
        "get a job handle instead: continue with jobs_status (pass wait to block) or "
        "jobs_cancel. Outputs are written atomically and added to the project only on success."
    )
    # The result is the run's outputs plus job_id, or a job handle: not the host's schema.
    return dataclasses.replace(
        spec, input_schema=schema, description=description, output_schema=None
    )


async def run_job_tool(
    jobs: JobManager,
    name: str,
    arguments: dict[str, Any],
    spec: ToolSpec,
    progress: ProgressCallback | None,
) -> dict[str, Any]:
    """Dispatch jobs.status / jobs.list / jobs.cancel."""
    problems = validate(arguments, spec.input_schema)
    if problems:
        return error_result(
            "invalid_arguments",
            f"Invalid arguments for {name}: " + "; ".join(problems),
            "describe_tools shows the schema.",
            problems=problems,
        )
    if name == "jobs.list":
        rows = [job.status() for job in jobs.jobs()]
        return {
            "is_error": False,
            "data": {
                "jobs": rows,
                "workers_running": jobs.pool.running,
                "max_workers": jobs.pool.size,
            },
            "text": None,
            "warnings": [],
            "complete": True,
        }
    job = jobs.get(arguments["job_id"])
    if job is None:
        known = [j.id for j in jobs.jobs()[:20]]
        return error_result(
            "not_found",
            f"No job with id '{arguments['job_id']}'.",
            f"Known jobs: {', '.join(known)}" if known else "No jobs have been started.",
            jobs=known,
        )
    if name == "jobs.status":
        wait = min(float(arguments.get("wait") or 0), MAX_STATUS_WAIT)
        return await jobs.await_job(job, wait, progress=progress)
    # jobs.cancel
    was_done = job.done.is_set()
    await jobs.cancel(job.id)
    warnings = []
    if was_done:
        warnings.append(
            {
                "code": "already_finished",
                "severity": "info",
                "message": f"Job {job.id} had already finished ({job.state}); nothing to cancel.",
                "details": {},
            }
        )
    return {
        "is_error": False,
        "data": job.status(),
        "text": None,
        "warnings": warnings,
        "complete": True,
    }
