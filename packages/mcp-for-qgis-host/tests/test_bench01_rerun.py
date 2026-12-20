# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Fixes from rerunning benchmark 01 (Mandakini catchment) through MCP for QGIS."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def test_search_tolerates_one_missing_word(registry: Any) -> None:
    found = ok(registry.call("processing.search", {"query": "merge raster virtual"}))["data"]
    assert "gdal:buildvirtualraster" in [a["id"] for a in found]
    assert ok(registry.call("processing.search", {"query": "zzqqxx nothing"}))["data"] == []


def test_describe_is_compact(registry: Any) -> None:
    data = ok(registry.call("processing.describe", {"algorithm": "native:slope"}))["data"]
    assert data["input_schema"] is None
    for param in data["parameters"]:
        assert {"name", "type", "description", "optional"} <= set(param)
        assert all(v not in (None, [], False, "") for k, v in param.items() if k != "optional")
    full = ok(registry.call("processing.describe", {"algorithm": "native:slope", "schema": True}))
    assert full["data"]["input_schema"]["required"] == ["INPUT"]
    assert len(json.dumps(data)) < len(json.dumps(full["data"]))


def test_clean_log_drops_progress_counters() -> None:
    from mcp_for_qgis_host.toolsets.processing import clean_log

    lines = ["GDAL command:", "0...10...20...30...100 - done.", "0.. 0.. 1.. 2..", "", "x" * 400]
    out = clean_log(lines)
    assert out[0] == "GDAL command:" and len(out) == 2 and out[1].endswith(" ...")


def test_rename_layer(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "other"}))
    res = ok(registry.call("layers.rename", {"layer": "dem", "name": "Elevation (m)"}))["data"]
    assert (res["old_name"], res["name"]) == ("dem", "Elevation (m)")
    assert ok(registry.call("layers.info", {"layer": "Elevation (m)"}))
    taken = registry.call("layers.rename", {"layer": "other", "name": "Elevation (m)"})
    assert taken["error"]["code"] == "already_exists"


def test_layout_framed_on_a_layer_is_padded(registry: Any, project: Any, data_dir: Path) -> None:
    """The outlet sat on the bottom edge of the map frame when extent named the catchment."""
    ok(registry.call("project.set_crs", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    data = ok(registry.call("layout.create_map", {"name": "L", "extent": "dem"}))["data"]
    ext = data["extent"]
    assert ext["xmin"] < 500000 and ext["ymax"] > 3400000  # the DEM's own edges are inside
