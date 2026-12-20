# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

try:
    import qgis.core  # noqa: F401

    HAVE_QGIS = True
except ImportError:  # CI's no-QGIS job: skip this package's tests without erroring
    HAVE_QGIS = False

collect_ignore_glob = [] if HAVE_QGIS else ["test_*.py"]


@pytest.fixture(scope="session")
def qgis_app() -> Iterator[Any]:
    from mcp_for_qgis_host import runtime

    app = runtime.start_qgis()
    yield app
    runtime.stop_qgis()


@pytest.fixture
def project(qgis_app: Any) -> Iterator[Any]:
    from qgis.core import QgsProject

    proj = QgsProject.instance()
    proj.clear()
    proj.setDirty(False)
    yield proj
    proj.clear()
    proj.setDirty(False)


@pytest.fixture
def registry(qgis_app: Any) -> Any:
    from mcp_for_qgis_host.headless import build_registry

    return build_registry()


@pytest.fixture(scope="session")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Small synthetic datasets: a UTM DEM, a scaled geographic raster, and points."""
    from osgeo import gdal, osr

    root = tmp_path_factory.mktemp("data")

    def write_raster(
        path: Path, epsg: int, origin: tuple[float, float], px: float, **band: Any
    ) -> None:
        ds = gdal.GetDriverByName("GTiff").Create(str(path), 10, 8, 1, band.get("dtype", 6))
        ds.SetGeoTransform([origin[0], px, 0, origin[1], 0, -px])
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        ds.SetProjection(srs.ExportToWkt())
        b = ds.GetRasterBand(1)
        b.Fill(band.get("fill", 100))
        if "nodata" in band:
            b.SetNoDataValue(band["nodata"])
        if "scale" in band:
            b.SetScale(band["scale"])
            b.SetOffset(band.get("offset", 0.0))
        ds.FlushCache()
        ds = None

    write_raster(root / "dem_utm.tif", 32644, (500000, 3400000), 30, nodata=-9999)
    write_raster(
        root / "reflectance_wgs84.tif",
        4326,
        (78.0, 30.5),
        0.0001,
        dtype=2,  # UInt16
        fill=1200,
        scale=0.0001,
        offset=-0.1,
    )
    points = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {"name": f"p{i}", "elev": 1000 + i},
                "geometry": {"type": "Point", "coordinates": [78.0 + i / 100, 30.5]},
            }
            for i in range(3)
        ],
    }
    (root / "points.geojson").write_text(json.dumps(points))
    (root / "notes.txt").write_text("not geodata")
    return root
