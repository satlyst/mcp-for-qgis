# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""End to end: an MCP client launches ``orogen serve`` over stdio, which runs real QGIS."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters

from orogen.discovery import probe

pytestmark = [pytest.mark.anyio, pytest.mark.qgis]


@pytest.fixture(scope="module")
def qgis_python() -> str:
    result = probe(sys.executable)
    if not result.ok:
        pytest.skip("no PyQGIS + orogen-qgis in this interpreter: " + "; ".join(result.problems))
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
        args=["-m", "orogen", "serve", "--qgis-python", qgis_python, "--log-level", "WARNING"],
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
        assert out.exists() and not list(tmp_path.glob(".orogen-*"))
        layers = await client.call_tool("layers_list", {})
        assert "reprojected" in [x["name"] for x in layers.structured_content["data"]]
