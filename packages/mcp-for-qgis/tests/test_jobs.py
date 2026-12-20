# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The job engine against fake hosts: inline results, handles, cancel, queueing, atomic outputs."""

from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.mcp_server import build_server
from mcp_for_qgis_protocol import discovery

from .conftest import fake_host

pytestmark = pytest.mark.anyio


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result.get("warnings", [])]


@pytest.fixture
async def jobs_app(tmp_path: Path) -> AsyncIterator[McpForQgisApp]:
    application = McpForQgisApp(
        fake_host(FAKE_HOST_LOG=str(tmp_path / "host.log")),
        workers=1,
        job_wait=5,
        worker_idle=60,
    )
    await application.start()
    yield application
    await application.close()


def run_args(tmp_path: Path, **params: Any) -> dict[str, Any]:
    return {
        "algorithm": "fake:alg",
        "parameters": {"OUTPUT": str(tmp_path / "out.txt"), **params},
        "output_names": {"OUTPUT": "catchment"},
    }


async def test_short_run_returns_its_result_inline(jobs_app: McpForQgisApp, tmp_path: Path) -> None:
    seen: list[tuple[float, float | None, str | None]] = []
    res = await jobs_app.call(
        "processing.run",
        run_args(tmp_path, SECONDS=0.3),
        progress=lambda p, t, m: seen.append((p, t, m)),
    )
    assert res["is_error"] is False, res
    out = res["data"]["outputs"][0]
    # Moved out of the staging folder, sidecars included; nothing staged is left behind.
    assert out["value"] == str(tmp_path / "out.txt")
    assert (tmp_path / "out.txt").read_text() == "data"
    assert (tmp_path / "out.txt.aux.xml").exists()
    assert not list(tmp_path.glob(".mcp-for-qgis-*"))
    # Added to the interactive project under the requested name.
    assert out["layer_id"] == "catchment_id"
    assert "layers.add catchment" in (tmp_path / "host.log").read_text()
    # Pre-run warnings from the plan come first, then the run's own.
    assert codes(res)[:2] == ["distance_in_degrees", "empty_output"]
    assert res["data"]["job_id"].startswith("j")
    assert seen and seen[-1][2] == "working"


async def test_long_run_returns_a_handle_then_the_result(
    jobs_app: McpForQgisApp, tmp_path: Path
) -> None:
    handle = await jobs_app.call("processing.run", {**run_args(tmp_path, SECONDS=1.0), "wait": 0})
    assert handle["is_error"] is False
    assert handle["complete"] is False
    assert codes(handle) == ["distance_in_degrees", "job_running"]
    job_id = handle["data"]["job_id"]
    assert not (tmp_path / "out.txt").exists()  # nothing appears before success

    early = await jobs_app.call("jobs.status", {"job_id": job_id})
    assert early["data"]["state"] in ("queued", "running")
    done = await jobs_app.call("jobs.status", {"job_id": job_id, "wait": 20})
    assert done["complete"] is True
    assert done["data"]["outputs"][0]["value"] == str(tmp_path / "out.txt")

    listed = await jobs_app.call("jobs.list", {})
    assert listed["data"]["jobs"][0] == {**listed["data"]["jobs"][0], "state": "succeeded"}


async def test_cancel_kills_the_worker_and_leaves_nothing(
    jobs_app: McpForQgisApp, tmp_path: Path
) -> None:
    handle = await jobs_app.call("processing.run", {**run_args(tmp_path, SECONDS=30), "wait": 2})
    job_id = handle["data"]["job_id"]
    assert handle["data"]["state"] == "running"
    assert list(tmp_path.glob(".mcp-for-qgis-*"))  # staging exists while running

    cancelled = await jobs_app.call("jobs.cancel", {"job_id": job_id})
    assert cancelled["data"]["state"] == "cancelled"
    assert cancelled["data"]["elapsed_seconds"] < 10
    assert not (tmp_path / "out.txt").exists()
    assert not list(tmp_path.glob(".mcp-for-qgis-*"))
    status = await jobs_app.call("jobs.status", {"job_id": job_id})
    assert status["is_error"] and status["error"]["code"] == "cancelled"
    assert jobs_app.jobs is not None and jobs_app.jobs.pool.running == 0

    # The pool recovers: the next job gets a fresh worker.
    again = await jobs_app.call("processing.run", run_args(tmp_path, SECONDS=0.1))
    assert again["is_error"] is False, again


async def test_jobs_queue_for_a_free_worker(jobs_app: McpForQgisApp, tmp_path: Path) -> None:
    first = await jobs_app.call(
        "processing.run",
        # long enough for the worker process to start (slow on Windows: about a second)
        {**run_args(tmp_path, SECONDS=4), "wait": 2},
    )
    second = await jobs_app.call(
        "processing.run",
        {
            "algorithm": "fake:alg",
            "parameters": {"OUTPUT": str(tmp_path / "two.txt"), "SECONDS": 0.1},
            "wait": 0.2,
        },
    )
    assert first["data"]["state"] == "running"
    assert second["data"]["state"] == "queued"
    assert "waiting for a free worker" in second["warnings"][-1]["message"]
    cancelled = await jobs_app.call("jobs.cancel", {"job_id": second["data"]["job_id"]})
    assert cancelled["data"]["state"] == "cancelled"
    assert not list(tmp_path.glob(".mcp-for-qgis-*two*"))
    done = await jobs_app.call("jobs.status", {"job_id": first["data"]["job_id"], "wait": 20})
    assert done["is_error"] is False
    assert not (tmp_path / "two.txt").exists()


async def test_failures_and_bad_parameters(jobs_app: McpForQgisApp, tmp_path: Path) -> None:
    bad = await jobs_app.call("processing.run", run_args(tmp_path, BAD=1))
    assert bad["error"]["code"] == "invalid_arguments"
    assert jobs_app.jobs is not None and jobs_app.jobs.jobs() == []  # nothing started

    failed = await jobs_app.call("processing.run", run_args(tmp_path, FAIL=True))
    assert failed["error"]["code"] == "algorithm_failed"
    assert codes(failed) == ["distance_in_degrees"]  # plan warnings still shown
    assert not (tmp_path / "out.txt").exists()
    assert not list(tmp_path.glob(".mcp-for-qgis-*"))

    wrong_wait = await jobs_app.call("processing.run", {**run_args(tmp_path), "wait": -1})
    assert wrong_wait["error"]["code"] == "invalid_arguments"
    missing = await jobs_app.call("jobs.status", {"job_id": "nope"})
    assert missing["error"]["code"] == "not_found"
    invalid = await jobs_app.call("jobs.status", {"job_id": "x", "wait": 9999})
    assert invalid["error"]["code"] == "invalid_arguments"


async def test_in_memory_inputs_run_in_the_foreground(
    jobs_app: McpForQgisApp, tmp_path: Path
) -> None:
    res = await jobs_app.call("processing.run", run_args(tmp_path, MEMORY=True))
    assert res["is_error"] is False
    assert res["data"]["foreground"] is True
    assert "ran_in_foreground" in codes(res)


async def test_output_that_appears_during_the_run_is_not_clobbered(
    jobs_app: McpForQgisApp, tmp_path: Path
) -> None:
    handle = await jobs_app.call("processing.run", {**run_args(tmp_path, SECONDS=0.8), "wait": 0})
    (tmp_path / "out.txt").write_text("someone else's file")
    done = await jobs_app.call("jobs.status", {"job_id": handle["data"]["job_id"], "wait": 20})
    assert done["error"]["code"] == "already_exists"
    assert (tmp_path / "out.txt").read_text() == "someone else's file"
    assert not list(tmp_path.glob(".mcp-for-qgis-*"))


async def test_job_timeout_kills_the_worker(tmp_path: Path) -> None:
    application = McpForQgisApp(fake_host(), workers=1, job_wait=10, job_timeout=0.5)
    await application.start()
    try:
        res = await application.call("processing.run", run_args(tmp_path, SECONDS=30))
        assert res["error"]["code"] == "job_timeout"
        assert application.jobs is not None and application.jobs.pool.running == 0
        assert not list(tmp_path.glob(".mcp-for-qgis-*"))
    finally:
        await application.close()


async def test_temporary_outputs_are_removed_when_the_server_stops(tmp_path: Path) -> None:
    application = McpForQgisApp(fake_host(), workers=1)
    await application.start()
    res = await application.call(
        "processing.run", {"algorithm": "fake:alg", "parameters": {"SECONDS": 0}}
    )
    temp = Path(res["data"]["outputs"][0]["value"])
    assert temp.exists() and "processing_mcp_for_qgis_" in str(temp)
    await application.close()
    assert not temp.exists()


async def test_mcp_surface_lists_jobs_and_the_wait_argument(jobs_app: McpForQgisApp) -> None:
    async with Client(build_server(jobs_app)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert "jobs_status" in tools
        assert "wait" in tools["processing_run"].input_schema["properties"]
        described = await client.call_tool(
            "describe_tools", {"names": ["jobs.cancel", "jobs.list"]}
        )
        assert described.is_error is False
        found = await client.call_tool("search_tools", {"query": "cancel job"})
        names = [t["name"] for t in found.structured_content["data"]["tools"]]
        assert names[0] == "jobs.cancel"


async def test_progress_reaches_the_mcp_client(jobs_app: McpForQgisApp, tmp_path: Path) -> None:
    updates: list[tuple[float, float | None, str | None]] = []

    async def on_progress(p: float, total: float | None, message: str | None) -> None:
        updates.append((p, total, message))

    async with Client(build_server(jobs_app)) as client:
        res = await client.call_tool(
            "processing_run", run_args(tmp_path, SECONDS=0.5), progress_callback=on_progress
        )
        assert res.is_error is False
        await asyncio.sleep(0.1)
    assert len(updates) >= 3
    assert updates[-1][2] == "working"


async def test_cancel_kills_child_processes_and_scratch_files(
    jobs_app: McpForQgisApp, tmp_path: Path
) -> None:
    """Real-data test 03: r.watershed kept running after its worker was killed."""
    info = tmp_path / "child.txt"
    handle = await jobs_app.call(
        "processing.run", {**run_args(tmp_path, SECONDS=30, CHILD=str(info)), "wait": 2}
    )
    pid_text, marker = info.read_text().split()
    pid = int(pid_text)
    assert Path(marker).exists()  # scratch file in the worker's private temp folder
    await jobs_app.call("jobs.cancel", {"job_id": handle["data"]["job_id"]})
    for _ in range(50):  # the kill is asynchronous, more so on Windows
        if not discovery.pid_alive(pid):
            break
        await asyncio.sleep(0.1)
    assert not discovery.pid_alive(pid)
    assert not Path(marker).exists()


async def test_stale_sidecar_does_not_block_the_output(
    jobs_app: McpForQgisApp, tmp_path: Path
) -> None:
    """Real-data test 03: an old acc.tfw blocked a new acc.tif."""
    (tmp_path / "out.txt.aux.xml").write_text("stale")
    res = await jobs_app.call("processing.run", run_args(tmp_path))
    assert res["is_error"] is False, res
    assert (tmp_path / "out.txt.aux.xml").read_text() == "<aux/>"
    assert "replaced_sidecars" in codes(res)


async def test_job_reports_the_interactive_hosts_change_not_the_workers(tmp_path: Path) -> None:
    """Real desktop run: a job result carried the worker's change id, which names another
    change in the interactive QGIS, so changes_revert would undo the wrong thing."""
    application = McpForQgisApp(fake_host(FAKE_HOST_JOURNAL="1"), workers=1, job_wait=5)
    await application.start()
    try:
        res = await application.call("processing.run", run_args(tmp_path, SECONDS=0))
        assert res["is_error"] is False, res
        # recorded where the layer is; the files not added as layers are logged after it
        assert res["change"]["changes"] == ["c1: host: layers.add", "c2: host: processing.finish"]
        assert res["change"]["id"] == "c1" == res["data"]["outputs"][0]["change_id"]
        no_add = await application.call(
            "processing.run", {**run_args(tmp_path, SECONDS=0), "add_to_project": False,
                               "overwrite": True}
        )  # fmt: skip
        # audit 2026-12-12: a run that only wrote files left no trace in the user's log
        assert no_add["is_error"] is False
        assert no_add["change"] == {"id": "c3", "revertable": True,
                                    "changes": ["host: processing.finish"]}  # fmt: skip
    finally:
        await application.close()


async def test_desktop_keeps_job_outputs_after_the_server_stops(tmp_path: Path) -> None:
    """QGIS Desktop's project still shows the layers after the AI client disconnects."""
    host = fake_host()
    host.kind = "desktop"  # what DesktopHostClient reports
    application = McpForQgisApp(host, workers=1)
    await application.start()
    qgis_temp = tmp_path / "processing_qgis"  # QGIS deletes this folder when it exits
    host.host_info["temp_folder"] = str(qgis_temp)
    res = await application.call(
        "processing.run", {"algorithm": "fake:alg", "parameters": {"SECONDS": 0}}
    )
    temp = Path(res["data"]["outputs"][0]["value"])
    assert temp.parent.parent == qgis_temp and temp.parent.name.startswith("mcp_for_qgis_j")
    root = application.jobs.root if application.jobs else None
    await application.close()
    try:
        assert temp.exists() and root is not None and not (root / "workers").exists()
    finally:
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)


async def test_batch_runs_each_set_and_hides_nothing(
    jobs_app: McpForQgisApp, tmp_path: Path
) -> None:
    def run(name: str, **params: Any) -> dict[str, Any]:
        return {"parameters": {"OUTPUT": str(tmp_path / name), **params},
                "output_names": {"OUTPUT": name}}  # fmt: skip

    batch = await jobs_app.call("batch.run", {
        "algorithm": "fake:alg",
        "common": {"SECONDS": 0.1},
        "runs": [run("a.txt"), run("b.txt", FAIL=True), run("c.txt")],
    })  # fmt: skip
    assert not batch["is_error"] and batch["complete"] is False
    data = batch["data"]
    assert [r["state"] for r in data["runs"]] == ["done", "failed", "done"]
    assert (data["done"], data["failed"], data["skipped"]) == (2, 1, 0)
    assert data["runs"][1]["error"]["code"] == "algorithm_failed"
    assert (tmp_path / "a.txt").exists() and (tmp_path / "c.txt").exists()
    assert not (tmp_path / "b.txt").exists()
    assert batch["warnings"][0]["code"] == "runs_failed"
    planned = [w for w in batch["warnings"] if w["code"] == "distance_in_degrees"]
    assert [w["run"] for w in planned] == [0, 1, 2]  # every run's warnings, marked
    assert planned[0]["message"].startswith("run 0: ")

    stop = await jobs_app.call("batch.run", {
        "algorithm": "fake:alg", "stop_on_error": True,
        "runs": [run("d.txt", FAIL=True), run("e.txt")],
    })  # fmt: skip
    assert [r["state"] for r in stop["data"]["runs"]] == ["failed", "skipped"]
    assert not (tmp_path / "e.txt").exists()

    empty = await jobs_app.call("batch.run", {"algorithm": "fake:alg", "runs": []})
    assert empty["error"]["code"] == "invalid_arguments"


async def test_batch_runs_side_by_side_on_the_workers(tmp_path: Path) -> None:
    def run(name: str, **params: Any) -> dict[str, Any]:
        return {"parameters": {"OUTPUT": str(tmp_path / name), **params},
                "output_names": {"OUTPUT": name}}  # fmt: skip

    application = McpForQgisApp(fake_host(), workers=3, job_wait=5, worker_idle=60)
    await application.start()
    try:
        seen: list[tuple[float, float | None, str | None]] = []
        names = [f"p{i}.txt" for i in range(7)]
        started = time.monotonic()
        batch = await application.call(
            "batch.run",
            {"algorithm": "fake:alg", "common": {"SECONDS": 1.0},
             "runs": [run(n, FAIL=(n == "p4.txt")) for n in names]},
            progress=lambda done, total, message: seen.append((done, total, message)),
        )  # fmt: skip
        elapsed = time.monotonic() - started
        data = batch["data"]
        assert data["parallel"] == 3
        # one run alone, then six on three workers: about 3 s where one by one takes 7 s
        assert elapsed < 5.5, elapsed
        states = [r["state"] for r in data["runs"]]
        assert states == ["done"] * 4 + ["failed"] + ["done"] * 2  # in the order given
        assert [r["run"] for r in data["runs"]] == list(range(7))
        outputs = [r["result"]["outputs"][0]["value"] for r in data["runs"] if "result" in r]
        assert outputs == [str(tmp_path / n) for n in names if n != "p4.txt"]
        assert [w["run"] for w in batch["warnings"] if w["code"] == "distance_in_degrees"] == \
            list(range(7))  # fmt: skip
        assert [done for done, _total, _message in seen] == [float(i) for i in range(1, 8)]
        assert {total for _done, total, _message in seen} == {7.0}

        # the first run goes alone: if it fails and stop_on_error is set, nothing else starts
        stop = await application.call("batch.run", {
            "algorithm": "fake:alg", "stop_on_error": True,
            "runs": [run("s0.txt", FAIL=True), run("s1.txt"), run("s2.txt")],
        })  # fmt: skip
        assert [r["state"] for r in stop["data"]["runs"]] == ["failed", "skipped", "skipped"]
        assert not (tmp_path / "s1.txt").exists() and not (tmp_path / "s2.txt").exists()

        started = time.monotonic()
        single = await application.call("batch.run", {
            "algorithm": "fake:alg", "parallel": 1, "common": {"SECONDS": 0.5},
            "runs": [run(f"q{i}.txt") for i in range(4)],
        })  # fmt: skip
        assert single["data"]["parallel"] == 1 and time.monotonic() - started >= 2.0
        more = await application.call("batch.run", {
            "algorithm": "fake:alg", "parallel": 9, "runs": [run("r0.txt"), run("r1.txt")],
        })  # fmt: skip
        assert more["data"]["parallel"] == 3
        assert "parallel_limited" in codes(more)
    finally:
        await application.close()


async def test_batch_is_no_way_around_a_blocked_run(tmp_path: Path) -> None:
    from mcp_for_qgis.policy import Policy

    application = McpForQgisApp(fake_host(), policy=Policy(blocked_tools=("processing.run",)))
    await application.start()
    try:
        refused = await application.call("batch.run", {
            "algorithm": "fake:alg", "runs": [{"parameters": {"OUTPUT": str(tmp_path / "x")}}],
        })  # fmt: skip
        assert refused["error"]["code"] == "tool_blocked"
        assert not (tmp_path / "x").exists()
    finally:
        await application.close()
