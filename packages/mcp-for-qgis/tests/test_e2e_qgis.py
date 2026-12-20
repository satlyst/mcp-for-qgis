# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""End to end: an MCP client launches ``mcp-for-qgis serve`` over stdio, which runs real QGIS."""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters

from mcp_for_qgis.discovery import probe

pytestmark = [pytest.mark.anyio, pytest.mark.qgis]


@pytest.fixture(scope="module")
def qgis_python() -> str:
    result = probe(sys.executable)
    if not result.ok:
        pytest.skip(
            "no PyQGIS + mcp-for-qgis-host in this interpreter: " + "; ".join(result.problems)
        )
    return sys.executable


def text_of(result: Any) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


async def test_stdio_session_with_real_qgis(qgis_python: str, tmp_path: Path) -> None:
    points = tmp_path / "wells.geojson"
    points.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": 1},
                        "geometry": {"type": "Point", "coordinates": [79.5, 30.7]},
                    }
                ],
            }
        )
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "mcp_for_qgis",
            "serve",
            "--qgis-python",
            qgis_python,
            "--log-level",
            "WARNING",
        ],
        env={**os.environ, "PYTHONNOUSERSITE": "1"},
    )
    async with Client(params) as client:
        names = [t.name for t in (await client.list_tools()).tools]
        assert "search_tools" in names and "layers_add" in names

        found = await client.call_tool("search_tools", {"query": "load vector file"})
        assert found.structured_content["data"]["tools"][0]["name"] == "layers.add"

        added = await client.call_tool("layers_add", {"source": str(points)})
        assert added.is_error is False, text_of(added)
        data = added.structured_content["data"]
        assert data["kind"] == "vector" and data["feature_count"] == 1
        assert data["crs"]["units"] == "degrees"
        assert "geographic_crs" in text_of(added)

        info = await client.call_tool("call_tool", {"name": "project.info"})
        assert info.structured_content["data"]["layer_count"] == 1

        saved = await client.call_tool(
            "call_tool",
            {"name": "project.save", "arguments": {"path": str(tmp_path / "nope" / "p.qgz")}},
        )
        assert saved.is_error and "does not exist" in text_of(saved)

        hits = await client.call_tool("processing_search", {"query": "buffer"})
        assert hits.structured_content["data"][0]["id"] == "native:buffer"

        found = await client.call_tool("search_tools", {"query": "how to reproject a layer"})
        algorithms = [a["id"] for a in found.structured_content["data"]["algorithms"]]
        assert algorithms[0] == "native:reprojectlayer"

        buffered = await client.call_tool(
            "processing_run",
            {"algorithm": "native:buffer", "parameters": {"INPUT": "wells", "DISTANCE": 500}},
        )
        assert buffered.is_error is False, text_of(buffered)
        text = text_of(buffered)
        assert text.startswith("WARNINGS")  # the agent sees the unit problem first
        assert "distance_in_degrees" in text
        assert buffered.structured_content["data"]["outputs"][0]["feature_count"] == 1
        # The run happened in a worker; its temporary output is now a project layer.
        assert buffered.structured_content["data"]["outputs"][0]["layer_name"] == "Buffer"
        assert buffered.structured_content["data"]["job_id"].startswith("j")

        # A background job: handle first, result later, output written atomically.
        out = tmp_path / "reprojected.gpkg"
        handle = await client.call_tool(
            "processing_run",
            {
                "algorithm": "native:reprojectlayer",
                "parameters": {"INPUT": "wells", "TARGET_CRS": "EPSG:32644", "OUTPUT": str(out)},
                "wait": 0,
            },
        )
        assert handle.is_error is False, text_of(handle)
        job_id = handle.structured_content["data"]["job_id"]
        done = await client.call_tool("jobs_status", {"job_id": job_id, "wait": 120})
        assert done.is_error is False, text_of(done)
        assert done.structured_content["data"]["outputs"][0]["value"] == str(out)
        assert out.exists() and not list(tmp_path.glob(".mcp-for-qgis-*"))
        layers = await client.call_tool("layers_list", {})
        assert "reprojected" in [x["name"] for x in layers.structured_content["data"]]

        # audit 2026-12-12: files a job wrote to a path given by the caller were not in the
        # changes log. Added as a layer: one entry holds the layer and its file.
        change = done.structured_content["change"]
        assert change["changes"] == ["reprojected: layer added", f"created {out}"]
        # Not added: the file is logged on its own, and delete_files removes it.
        alone = tmp_path / "alone.gpkg"
        quiet = await client.call_tool(
            "processing_run",
            {
                "algorithm": "native:reprojectlayer",
                "parameters": {"INPUT": "wells", "TARGET_CRS": "EPSG:32644",
                               "OUTPUT": str(alone)},
                "add_to_project": False,
                "wait": 120,
            },
        )  # fmt: skip
        assert quiet.is_error is False, text_of(quiet)
        assert quiet.structured_content["change"]["changes"] == [f"created {alone}"]
        log = await client.call_tool("changes_list", {"limit": 1})
        entry = log.structured_content["data"]["changes"][0]
        assert entry["id"] == quiet.structured_content["change"]["id"]
        assert entry["files"] == [{"path": str(alone), "created": True}]
        undone = await client.call_tool(
            "call_tool",
            {"name": "changes.revert", "arguments": {"change_id": entry["id"],
                                                     "delete_files": True}},
        )  # fmt: skip
        assert undone.is_error is False, text_of(undone)
        assert not alone.exists() and out.exists()


async def test_batch_results_do_not_depend_on_how_many_run_at_once(
    qgis_python: str, tmp_path: Path
) -> None:
    """Real QGIS: buffers run side by side measure exactly as those run one by one."""
    points = tmp_path / "sites.geojson"
    features = [
        {"type": "Feature", "properties": {"id": i},
         "geometry": {"type": "Point", "coordinates": [500000 + 1000 * i, 3400000]}}
        for i in range(5)
    ]  # fmt: skip
    points.write_text(json.dumps({
        "type": "FeatureCollection", "features": features,
        "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::32644"}},
    }))  # fmt: skip
    distances = [50, 100, 150, 200, 250, 300]
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_for_qgis", "serve", "--qgis-python", qgis_python, "--workers", "3",
              "--log-level", "WARNING"],
        env={**os.environ, "PYTHONNOUSERSITE": "1"},
    )  # fmt: skip
    async with Client(params) as client:
        added = await client.call_tool("layers_add", {"source": str(points), "name": "sites"})
        assert added.is_error is False, text_of(added)

        async def batch(tag: str, parallel: int | None) -> list[dict[str, Any]]:
            runs = [{"parameters": {"DISTANCE": d, "OUTPUT": str(tmp_path / f"{tag}{d}.gpkg")},
                     "output_names": {"OUTPUT": f"{tag}{d}"}}
                    for d in distances]  # fmt: skip
            arguments = {
                "algorithm": "native:buffer",
                "runs": runs,
                "common": {"INPUT": "sites", "DISSOLVE": True},
                "parallel": parallel,
            }
            call = {"name": "batch.run", "arguments": arguments}
            res = await client.call_tool("call_tool", call)
            assert res.is_error is False, text_of(res)
            data = res.structured_content["data"]
            assert data["failed"] == 0 and data["parallel"] == (parallel or 3)
            return [r["result"]["outputs"][0] for r in data["runs"]]

        together = await batch("p", None)
        alone = await batch("s", 1)
        for d, a, b in zip(distances, together, alone, strict=True):
            assert a["value"] == str(tmp_path / f"p{d}.gpkg")
            assert a["feature_count"] == b["feature_count"] == 1
            assert a["extent"] == b["extent"], d
            # five points 1 km apart, buffered by d: the extent says which run this is
            assert a["extent"]["xmin"] == pytest.approx(500000 - d, abs=1e-6)
            assert a["extent"]["ymax"] == pytest.approx(3400000 + d, abs=1e-6)
        areas = {}
        for tag in "ps":
            for d in distances:
                agg = await client.call_tool("call_tool", {
                    "name": "expressions.aggregate",
                    "arguments": {"layer": f"{tag}{d}", "expression": "$area",
                                  "aggregates": ["sum"]},
                })  # fmt: skip
                assert agg.is_error is False, text_of(agg)
                areas[tag, d] = agg.structured_content["data"]
        for d in distances:
            assert areas["p", d]["total"] == areas["s", d]["total"], d
        # five 20-sided buffers of 50 m, on the ellipsoid at the UTM central meridian
        planar = 5 * 10 * 50**2 * math.sin(math.radians(18))
        assert areas["p", 50]["total"]["sum"] == pytest.approx(planar / 0.9996**2, rel=1e-5)


async def test_model_runs_on_a_background_worker(qgis_python: str, tmp_path: Path) -> None:
    """A model made from a spec runs as a job; a worker never uses a stale model."""
    points = tmp_path / "wells.geojson"
    features = [
        {
            "type": "Feature",
            "properties": {"id": i},
            "geometry": {"type": "Point", "coordinates": [500000 + 1000 * i, 3400000]},
        }
        for i in range(4)
    ]
    crs = {"type": "name", "properties": {"name": "EPSG:32644"}}
    points.write_text(json.dumps({"type": "FeatureCollection", "crs": crs, "features": features}))
    profile = tmp_path / "profile"  # the toolbox models folder lives here, not in the user's
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "mcp_for_qgis",
            "serve",
            "--qgis-python",
            qgis_python,
            "--log-level",
            "WARNING",
        ],
        env={**os.environ, "PYTHONNOUSERSITE": "1", "MCP_FOR_QGIS_QGIS_PROFILE": str(profile)},
    )

    def spec(reach: int) -> dict[str, Any]:
        return {
            "name": "Well zones",
            "path": str(tmp_path / f"zones_{reach}.model3"),
            "register": True,
            "overwrite": True,
            "inputs": [
                {"name": "wells", "type": "source"},
                {"name": "reach", "type": "distance", "parent": "wells", "default": reach},
            ],
            "steps": [
                {
                    "id": "buffer",
                    "algorithm": "native:buffer",
                    "parameters": {"INPUT": {"input": "wells"}, "DISTANCE": {"input": "reach"}},
                },
                {
                    "id": "merge",
                    "algorithm": "native:dissolve",
                    "parameters": {"INPUT": {"step": "buffer", "output": "OUTPUT"}},
                    "outputs": {"OUTPUT": "Zones"},
                },
                {
                    "id": "count",
                    "algorithm": "qgis:basicstatisticsforfields",
                    "parameters": {
                        "INPUT_LAYER": {"step": "buffer", "output": "OUTPUT"},
                        "FIELD_NAME": {"value": "id"},
                    },
                },
            ],
        }

    async with Client(params) as client:
        found = await client.call_tool("search_tools", {"query": "save workflow as a model"})
        assert "models.create" in [t["name"] for t in found.structured_content["data"]["tools"]]

        async def call(name: str, arguments: dict[str, Any]) -> Any:
            result = await client.call_tool("call_tool", {"name": name, "arguments": arguments})
            assert result.is_error is False, text_of(result)
            return result.structured_content["data"]

        made = await call("models.create", spec(100))
        registered = Path(made["path"])
        assert made["id"] == "model:Well zones" and profile in registered.parents
        out_name = made["outputs"][0]["name"]

        async def run(algorithm: str, parameters: dict[str, Any]) -> Any:
            return await call("processing.run", {"algorithm": algorithm, "parameters": parameters})

        # By file, on a worker: measured output and the step's numbers come back.
        out = tmp_path / "zones.gpkg"
        first = await run(
            str(tmp_path / "zones_100.model3"), {"wells": str(points), out_name: str(out)}
        )
        assert first["job_id"].startswith("j") and out.exists()
        zones = first["outputs"][0]
        assert zones["value"] == str(out) and zones["feature_count"] == 1
        assert zones["layer_name"] == "Zones" and zones["crs"]["units"] == "meters"
        assert zones["extent"]["xmin"] == 499900 and zones["extent"]["xmax"] == 503100
        assert first["steps"]["count"]["COUNT"] == 4 and first["steps"]["count"]["SUM"] == 6

        # By toolbox id, default reach; then the model changes while the worker stays alive.
        by_id = await run("model:Well zones", {"wells": str(points)})
        assert by_id["job_id"].startswith("j") and by_id["algorithm"] == "model:Well zones"
        assert by_id["outputs"][0]["extent"]["xmin"] == 499900
        assert by_id["outputs"][0]["layer_name"] == "Zones_2"  # "Zones" is the first run
        await call("models.create", spec(300))
        changed = await run("model:Well zones", {"wells": str(points)})
        assert changed["job_id"].startswith("j")
        assert changed["outputs"][0]["extent"]["xmin"] == 499700  # the new default, not 100

        listed = await call("models.list", {})
        assert [m["id"] for m in listed] == ["model:Well zones"]


async def test_http_session_with_real_qgis(qgis_python: str, tmp_path: Path) -> None:
    """`mcp-for-qgis serve --transport http`: token, real tools with output schemas, resources."""
    import signal
    import subprocess

    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    token = "e2e-" + "x" * 40
    env = {
        **os.environ,
        "PYTHONNOUSERSITE": "1",
        "MCP_FOR_QGIS_HTTP_BEARER": token,
        "XDG_RUNTIME_DIR": str(tmp_path),
    }
    command = [sys.executable, "-m", "mcp_for_qgis", "serve", "--transport", "http", "--port", "0",
               "--qgis-python", qgis_python, "--log-level", "WARNING"]  # fmt: skip
    # Windows has no SIGTERM: its polite stop is Ctrl+Break, sent to a process group.
    group = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    proc = subprocess.Popen(
        command, env=env, stderr=subprocess.PIPE, text=True, creationflags=group
    )
    try:
        assert proc.stderr is not None
        url = ""
        for line in proc.stderr:
            if " at http" in line:
                url = line.split(" at ", 1)[1].strip()
            if "connection file" in line:
                break
        assert url.startswith("http://127.0.0.1:"), "server did not report its URL"
        info_files = list((tmp_path / "mcp-for-qgis").glob("http-*.json"))
        assert len(info_files) == 1 and json.loads(info_files[0].read_text())["token"] == token

        http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
        async with Client(streamable_http_client(url, http_client=http)) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert tools["project_info"].output_schema is not None
            info = await client.call_tool("project_info", {})  # validated against the schema
            assert info.is_error is False and info.structured_content["data"]["layer_count"] == 0
            algorithm = await client.read_resource("mcp-for-qgis://algorithms/native:buffer")
            assert '"DISTANCE"' in algorithm.contents[0].text
            prompt = await client.get_prompt("watershed-delineation", {"task": "test"})
            assert "No layers are loaded." in prompt.messages[0].content.text
    finally:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
    assert proc.returncode == 0  # SIGTERM (Ctrl+Break) shuts down cleanly ...
    assert not list((tmp_path / "mcp-for-qgis").glob("http-*.json"))  # ... and removes the file


async def test_safety_end_to_end(qgis_python: str, tmp_path: Path) -> None:
    """Ask mode with approvals, a project policy, the changes log and python over real QGIS."""
    import mcp_types as types

    out = tmp_path / "out"
    out.mkdir()
    policy = tmp_path / "mcp-for-qgis.toml"
    policy.write_text(f'[permissions]\nmode = "ask"\n[paths]\nallowed = ["{out.as_posix()}"]\n'
                      '[layers]\nprotected = ["keep"]\n')  # fmt: skip
    asked: list[str] = []

    async def approve(_context: Any, params: Any) -> types.ElicitResult:
        asked.append(params.message)
        return types.ElicitResult(action="accept", content={"approve": True})

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "mcp_for_qgis",
            "serve",
            "--qgis-python",
            qgis_python,
            "--log-level",
            "WARNING",
            "--policy",
            str(policy),
            "--allow-python",
            "--workers",
            "0",
        ],
        # tmp_path is inside the system temp folder, which is always writable: give the host
        # its own temp folder so the allowed-paths rule can be seen refusing.
        env={
            **os.environ,
            "PYTHONNOUSERSITE": "1",
            "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
            "TMPDIR": str(tmp_path / "tmp"),
        },
    )
    (tmp_path / "tmp").mkdir()
    async with Client(params, elicitation_callback=approve) as client:
        status = await client.call_tool("call_tool", {"name": "safety_status", "arguments": {}})
        data = status.structured_content["data"]
        assert data["mode"] == "ask" and data["python"] and data["policy_files"] == [str(policy)]

        async def run(tool: str, **arguments: Any) -> Any:
            return await client.call_tool("call_tool", {"name": tool, "arguments": arguments})

        created = await run("layers_create", name="pts", geometry="point", crs="EPSG:4326",
                            path=str(out / "pts.gpkg"))  # fmt: skip
        assert not created.is_error, text_of(created)  # not destructive: no approval asked
        assert asked == []
        added = await run("features_add", layer="pts", features=[{"geometry": "POINT (1 2)"}])
        assert not added.is_error, text_of(added)
        assert len(asked) == 1 and "features_add" in asked[0]
        change = added.structured_content["change"]
        assert change["revertable"] and "CHANGE " in text_of(added)
        outside = await run("layers_export", layer="pts", path=str(tmp_path / "x.gpkg"))
        assert "path_not_allowed" in text_of(outside)
        reverted = await run("changes_revert", change_id=change["id"])
        assert not reverted.is_error, text_of(reverted)
        listed = await run("features_delete", layer="pts", filter="TRUE", dry_run=True)
        assert "no_match" in text_of(listed)  # the revert removed the feature
        py = await run("python_execute", code="len(project.mapLayers())")
        assert py.structured_content["data"]["result_json"] == 1
