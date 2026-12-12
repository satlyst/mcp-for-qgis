# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""``batch.run``: one Processing algorithm over many parameter sets, implemented by the server.

Each set runs exactly as a ``processing.run`` call would (same checks, same measured outputs,
a background worker when jobs are on), one after the other. A failed set does not stop the
rest unless asked, and every set's warnings come back at the top of the result, so a batch
cannot hide a wrong answer in its middle.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from orogen.catalog import ToolsetEntry
from orogen.results import error_result
from orogen_protocol import ToolSpec
from orogen_protocol.validation import validate

MAX_RUNS = 100
BATCH_RUN = "batch.run"

_RUN = {
    "type": "object",
    "properties": {
        "parameters": {
            "type": "object",
            "description": "This run's parameter values; they replace those in common.",
        },
        "output_names": {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": "Layer names for this run's outputs, keyed by output name.",
        },
    },
    "required": ["parameters"],
    "additionalProperties": False,
}

BATCH_TOOLSET = ToolsetEntry(
    name="batch",
    version="1",
    description="Run one Processing algorithm over many inputs or parameter sets.",
    tools=(
        ToolSpec(
            toolset="batch",
            name="run",
            description=(
                "Run one Processing algorithm several times: once per entry of runs, each "
                "with the common parameters plus its own.\n\n"
                "Use it for the same step over many layers, tiles, dates or distances "
                "instead of repeating processing_run. Every run is checked and measured "
                "exactly like processing_run; the result lists each run's outputs or its "
                "error, and all warnings come first, marked with the run they belong to. "
                "Runs happen one after the other. A failed run does not stop the others "
                "unless stop_on_error is true; complete is false if any run failed. Give "
                "each run its own output paths or names: outputs left out are temporary."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "algorithm": {
                        "type": "string",
                        "description": "Algorithm id such as native:buffer.",
                    },
                    "runs": {
                        "type": "array",
                        "items": _RUN,
                        "minItems": 1,
                        "maxItems": MAX_RUNS,
                        "description": "One entry per run.",
                    },
                    "common": {
                        "type": "object",
                        "default": {},
                        "description": "Parameter values shared by every run.",
                    },
                    "add_to_project": {
                        "type": "boolean",
                        "default": True,
                        "description": "Add layer outputs to the project.",
                    },
                    "overwrite": {
                        "type": "boolean",
                        "default": False,
                        "description": "Allow replacing existing output files.",
                    },
                    "stop_on_error": {
                        "type": "boolean",
                        "default": False,
                        "description": "Stop at the first run that fails.",
                    },
                },
                "required": ["algorithm", "runs"],
                "additionalProperties": False,
            },
            title="Run a Processing batch",
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    ),
)

#: Runs one set: ``async (processing.run arguments, first) -> wire result``.
RunOne = Callable[[dict[str, Any], bool], Awaitable[dict[str, Any]]]


async def run_batch(arguments: dict[str, Any], spec: ToolSpec, run_one: RunOne) -> dict[str, Any]:
    """Run every set and gather the results (see the module docstring)."""
    problems = validate(arguments, spec.input_schema)
    if problems:
        return error_result(
            "invalid_arguments",
            "Invalid arguments for batch.run: " + "; ".join(problems),
            "describe_tools shows the schema.",
            problems=problems,
        )
    common = arguments.get("common") or {}
    runs = arguments["runs"]
    rows: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    changes: list[str] = []
    failed = skipped = 0
    for index, run in enumerate(runs):
        if failed and arguments.get("stop_on_error"):
            skipped += 1
            rows.append({"run": index, "state": "skipped"})
            continue
        call = {
            "algorithm": arguments["algorithm"],
            "parameters": {**common, **run["parameters"]},
            "add_to_project": arguments.get("add_to_project", True),
            "output_names": run.get("output_names") or {},
            "overwrite": bool(arguments.get("overwrite", False)),
        }
        result = await run_one(call, index == 0)
        for w in result.get("warnings") or []:
            warnings.append({**w, "message": f"run {index}: {w.get('message')}", "run": index})
        if result.get("is_error"):
            failed += 1
            rows.append({"run": index, "state": "failed", "error": result.get("error")})
            continue
        change = result.get("change")
        if isinstance(change, dict) and change.get("id"):
            changes.append(str(change["id"]))
        data = result.get("data")
        running = isinstance(data, dict) and data.get("state") in ("queued", "running")
        rows.append({"run": index, "state": "running" if running else "done", "result": data})
    if failed:
        warnings.insert(0, {
            "code": "runs_failed",
            "severity": "critical",
            "message": f"{failed} of {len(runs)} run(s) failed"
            + (f" and {skipped} were skipped" if skipped else "")
            + ": the batch is incomplete. Each failed run's error is in its row.",
        })  # fmt: skip
    return {
        "is_error": False,
        "data": {
            "algorithm": arguments["algorithm"],
            "runs": rows,
            "done": sum(r["state"] == "done" for r in rows),
            "failed": failed,
            "skipped": skipped,
            "changes": changes,
        },
        "warnings": warnings,
        "complete": not failed and not skipped,
    }


__all__ = ["BATCH_RUN", "BATCH_TOOLSET", "MAX_RUNS", "run_batch"]
