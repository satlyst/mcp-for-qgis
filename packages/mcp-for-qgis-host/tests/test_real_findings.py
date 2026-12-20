# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Regression tests for problems found driving MCP for QGIS on real data (Mandakini, 2026-12-10)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from mcp_for_qgis_protocol import discovery

pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def severities(result: dict[str, Any]) -> dict[str, str]:
    return {w["code"]: w["severity"] for w in result["warnings"]}


@pytest.fixture(scope="module")
def valley(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A V-shaped valley draining south through the centre column (30 m UTM cells)."""
    import numpy as np
    from osgeo import gdal, osr

    rows, cols = 60, 41
    r, c = np.mgrid[0:rows, 0:cols]
    z = 500 + 3.0 * np.abs(c - cols // 2) + 2.0 * (rows - r)  # lowest at the south-centre
    path = tmp_path_factory.mktemp("valley") / "valley.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(path), cols, rows, 1, gdal.GDT_Float32)
    ds.SetGeoTransform([500000, 30, 0, 3400000, 0, -30])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).SetNoDataValue(-9999)
    ds.GetRasterBand(1).WriteArray(z.astype("float32"))
    ds = None
    return path


def test_remote_inputs_are_not_checked_on_disk(qgis_app: Any) -> None:
    from mcp_for_qgis_host.processing_params import resolve_layer_value

    url = "/vsicurl/https://example.com/data/dem.tif"
    assert resolve_layer_value("INPUT", url) == url
    assert resolve_layer_value("INPUT", "https://example.com/x.tif") == "https://example.com/x.tif"


def test_risky_default_is_flagged(registry: Any, project: Any, data_dir: Path) -> None:
    desc = ok(
        registry.call(
            "processing.describe", {"algorithm": "gdal:buildvirtualraster", "schema": True}
        )
    )
    sep = next(p for p in desc["data"]["parameters"] if p["name"] == "SEPARATE")
    assert "band stack" in sep["caution"]
    assert "CAUTION" in desc["data"]["input_schema"]["properties"]["SEPARATE"]["description"]
    dem = str(data_dir / "dem_utm.tif")
    res = ok(
        registry.call(
            "processing.run",
            {"algorithm": "gdal:buildvirtualraster", "parameters": {"INPUT": [dem, dem]}},
        )
    )
    assert severities(res)["risky_default"] == "critical"
    explicit = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "gdal:buildvirtualraster",
                "parameters": {"INPUT": [dem, dem], "SEPARATE": False},
            },
        )
    )
    assert "risky_default" not in severities(explicit)


def test_gdal_algorithms_have_help(registry: Any) -> None:
    data = ok(registry.call("processing.describe", {"algorithm": "gdal:buildvirtualraster"}))[
        "data"
    ]
    assert "gdalbuildvrt" in data["description"]
    assert data["help_url"] == "https://gdal.org/en/stable/programs/gdalbuildvrt.html"
    hits = ok(registry.call("processing.search", {"query": "merge", "provider": "gdal"}))["data"]
    assert all(h["summary"] for h in hits)


def test_search_finds_tools_by_their_outputs(registry: Any) -> None:
    hits = ok(registry.call("processing.search", {"query": "flow accumulation", "limit": 30}))
    assert "grass:r.watershed" in [h["id"] for h in hits["data"]]


def _drainage(registry: Any, valley: Path, tmp_path: Path) -> str:
    out = str(tmp_path / "dir.tif")
    ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "grass:r.watershed",
                "parameters": {"elevation": str(valley), "threshold": 20, "drainage": out},
                "add_to_project": False,
            },
        )
    )
    return out


def test_truncated_catchment_is_critical(
    registry: Any, project: Any, valley: Path, tmp_path: Path
) -> None:
    drainage = _drainage(registry, valley, tmp_path)
    outlet = "500615,3398215 [EPSG:32644]"  # bottom-centre cell: the whole valley drains here
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "grass:r.water.outlet",
                "parameters": {
                    "input": drainage,
                    "coordinates": outlet,
                    "output": "TEMPORARY_OUTPUT",
                },
            },
        )
    )
    assert severities(res)["catchment_truncated"] == "critical"
    edges = next(w for w in res["warnings"] if w["code"] == "catchment_truncated")["details"]
    assert "north" in edges["edges"]


def test_outlet_off_the_stream_is_critical(
    registry: Any, project: Any, valley: Path, tmp_path: Path
) -> None:
    drainage = _drainage(registry, valley, tmp_path)
    ridge = "500015,3399985 [EPSG:32644]"  # top-left corner: nothing drains into it
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "grass:r.water.outlet",
                "parameters": {
                    "input": drainage,
                    "coordinates": ridge,
                    "output": "TEMPORARY_OUTPUT",
                },
            },
        )
    )
    assert severities(res)["tiny_catchment"] == "critical"


def test_save_warns_about_temporary_layers(
    registry: Any, project: Any, data_dir: Path, tmp_path: Path
) -> None:
    ok(
        registry.call(
            "processing.run",
            {"algorithm": "native:slope", "parameters": {"INPUT": str(data_dir / "dem_utm.tif")}},
        )
    )
    res = ok(registry.call("project.save", {"path": str(tmp_path / "p.qgz")}))
    assert severities(res)["temporary_layers"] == "warning"
    assert res["complete"] is False


def test_output_layer_names_stay_unique(registry: Any, project: Any, data_dir: Path) -> None:
    args = {
        "algorithm": "native:slope",
        "parameters": {"INPUT": str(data_dir / "dem_utm.tif")},
        "output_names": {"OUTPUT": "slope"},
    }
    first = ok(registry.call("processing.run", args))["data"]["outputs"][0]["layer_name"]
    second = ok(registry.call("processing.run", args))["data"]["outputs"][0]["layer_name"]
    assert (first, second) == ("slope", "slope_2")


def test_unreadable_file_after_processing_init(registry: Any, project: Any, data_dir: Path) -> None:
    """Processing switches GDAL to exceptions; opening junk must still be a clean error."""
    from mcp_for_qgis_host.runtime import ensure_processing

    ensure_processing()
    res = registry.call("layers.add", {"source": str(data_dir / "notes.txt"), "kind": "raster"})
    assert res["error"]["code"] == "open_failed"


def test_multilayer_file_must_name_its_layer(
    registry: Any, project: Any, tmp_path: Path, data_dir: Path
) -> None:
    """An OSM/GeoPackage file with several layers lists them instead of guessing one."""
    from osgeo import ogr

    gpkg = tmp_path / "two.gpkg"
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(str(gpkg))
    for name, geom in (("wells", ogr.wkbPoint), ("roads", ogr.wkbLineString)):
        ds.CreateLayer(name, geom_type=geom)
    ds = None
    res = registry.call("layers.add", {"source": str(gpkg)})
    assert res["error"]["code"] == "multiple_layers"
    names = {layer["name"] for layer in res["error"]["details"]["layers"]}
    assert names == {"wells", "roads"}
    assert len(project.mapLayers()) == 0
    pick = next(x["source"] for x in res["error"]["details"]["layers"] if x["name"] == "roads")
    assert (
        ok(registry.call("layers.add", {"source": pick}))["data"]["geometry_type"] == "LineString"
    )


def test_planar_area_on_geographic_layer_is_critical(
    registry: Any, project: Any, data_dir: Path
) -> None:
    """area($geometry) on a lat/lon layer is square degrees; $area is fine with an ellipsoid."""
    ok(registry.call("project.new", {"crs": "EPSG:4326"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson"), "name": "pts"}))
    base = {"INPUT": "pts", "FIELD_NAME": "a", "FIELD_TYPE": "Decimal (double)"}
    planar = ok(
        registry.call(
            "processing.run",
            {"algorithm": "native:fieldcalculator",
             "parameters": {**base, "FORMULA": "area(buffer($geometry, 0.01))"}},
        )
    )  # fmt: skip
    assert "planar_measure_in_degrees" not in severities(planar)  # buffer(...) is not $geometry
    planar = ok(
        registry.call(
            "processing.run",
            {"algorithm": "native:fieldcalculator",
             "parameters": {**base, "FORMULA": "length($geometry) / 1000"}},
        )
    )  # fmt: skip
    assert "planar_measure_in_degrees" in severities(planar)
    ellipsoidal = ok(
        registry.call(
            "processing.run",
            {"algorithm": "native:fieldcalculator",
             "parameters": {**base, "FORMULA": "$length / 1000"}},
        )
    )  # fmt: skip
    assert not {"planar_measure_in_degrees", "no_ellipsoid"} & set(severities(ellipsoidal))


def test_clip_beyond_the_data_is_flagged(registry: Any, project: Any, data_dir: Path) -> None:
    """Real-data test 04: a clip window past the tile edge padded the DEM with 0 m terrain."""
    from qgis.core import QgsRasterLayer

    dem = str(data_dir / "dem_utm.tif")
    layer = QgsRasterLayer(dem, "d")
    e = layer.extent()
    wide = {"xmin": e.xMinimum() - e.width(), "xmax": e.xMaximum(),
            "ymin": e.yMinimum(), "ymax": e.yMaximum(), "crs": "EPSG:32644"}  # fmt: skip
    inside = {"xmin": e.xMinimum(), "xmax": e.center().x(),
              "ymin": e.yMinimum(), "ymax": e.yMaximum(), "crs": "EPSG:32644"}  # fmt: skip
    beyond = ok(
        registry.call(
            "processing.run",
            {"algorithm": "gdal:cliprasterbyextent",
             "parameters": {"INPUT": dem, "PROJWIN": wide}, "add_to_project": False},
        )
    )  # fmt: skip
    assert "output_beyond_input" in severities(beyond)
    fine = ok(
        registry.call(
            "processing.run",
            {"algorithm": "gdal:cliprasterbyextent",
             "parameters": {"INPUT": dem, "PROJWIN": inside}, "add_to_project": False},
        )
    )  # fmt: skip
    assert "output_beyond_input" not in severities(fine)


def test_watershed_basins_do_not_claim_truncation(tmp_path: Path) -> None:
    """Audit 2026-12-12: r.watershed basins tile the raster, so the edge test always fired."""
    import numpy as np
    from osgeo import gdal

    from mcp_for_qgis_host import outputs
    from mcp_for_qgis_protocol import ToolResult

    path = str(tmp_path / "basins.tif")
    ds = gdal.GetDriverByName("GTiff").Create(path, 20, 20, 1, gdal.GDT_Int32)
    ds.GetRasterBand(1).WriteArray(np.repeat(np.arange(1, 5), 100).reshape(20, 20))
    ds = None
    for algorithm, name, expected in (("grass:r.watershed", "basin", False),
                                      ("grass:r.water.outlet", "output", True)):  # fmt: skip
        result: ToolResult[Any] = ToolResult()
        summary = outputs.OutputSummary(name=name, type="outputRaster", value=path)
        outputs.check_hydrology(algorithm, {name: summary}, result)
        assert ("catchment_truncated" in {w.code for w in result.warnings}) is expected


def test_host_exits_when_its_server_is_gone(tmp_path: Path) -> None:
    """Audit 2026-12-12: a host in a long call outlived a killed server."""
    import subprocess
    import sys
    import time

    ready = tmp_path / "ready"
    child = ("from mcp_for_qgis_host.headless import watch_parent; import time; "
             f"watch_parent(0.1); open({str(ready)!r}, 'w').close(); time.sleep(120)")  # fmt: skip
    parent = ("import subprocess, sys, time; "
              f"p = subprocess.Popen([sys.executable, '-c', {child!r}]); "
              "print(p.pid, flush=True); time.sleep(120)")  # fmt: skip
    server = subprocess.Popen([sys.executable, "-c", parent], stdout=subprocess.PIPE, text=True)
    assert server.stdout is not None
    host = int(server.stdout.readline())

    def gone() -> bool:
        if os.name == "nt":  # os.kill(pid, 0) would terminate it there
            return not discovery.pid_alive(host)
        try:
            os.kill(host, 0)
        except ProcessLookupError:
            return True
        try:  # exited but not yet reaped (containers often have no reaper)
            state = Path(f"/proc/{host}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            return True
        return state == "Z"

    for _ in range(300):  # importing QGIS can take a while
        if ready.exists():
            break
        time.sleep(0.1)
    assert ready.exists() and not gone()
    server.kill()
    server.wait()
    for _ in range(100):
        if gone():
            return
        time.sleep(0.1)
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(host)], capture_output=True, check=False
        )
    else:
        import signal

        os.kill(host, signal.SIGKILL)
    pytest.fail("the host kept running after its server was killed")
