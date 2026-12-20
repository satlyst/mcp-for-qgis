# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Opening every common file type, exporting layers, web layers."""

# ruff: noqa: E501

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def codes(result: dict[str, Any]) -> dict[str, str]:
    return {w["code"]: w["severity"] for w in result["warnings"]}


@pytest.fixture
def files(tmp_path: Path) -> Path:
    from osgeo import gdal, ogr, osr

    (tmp_path / "gauges.csv").write_text(
        "name,lon,lat,elev_m\nKedarnath,79.0669,30.7352,3583\nGuptkashi,79.0750,30.5280,1319\nRudraprayag,78.98,30.284,895\n"
    )
    (tmp_path / "semi.csv").write_text(
        "station;Longitude;Latitude;rain\nA;79,10;30,50;12,5\nB;79,20;30,60;7,0\n"
    )
    (tmp_path / "wkt.csv").write_text('id,wkt\n1,"POINT (79.1 30.6)"\n')
    (tmp_path / "table.csv").write_text("code,value\na,1\nb,2\n")
    (tmp_path / "utm.csv").write_text("site,easting,northing\nA,315000,3401700\n")
    (tmp_path / "holes.csv").write_text("name,lon,lat\nok,79.1,30.6\nbad,,\n")
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(str(tmp_path / "two.gpkg"))
    for n in ("rivers", "towns"):
        lyr = ds.CreateLayer(n, srs, ogr.wkbPoint)
        f = ogr.Feature(lyr.GetLayerDefn())
        f.SetGeometry(ogr.CreateGeometryFromWkt("POINT (79 30.5)"))
        lyr.CreateFeature(f)
    ds = None
    one = gdal.GetDriverByName("MEM").Create("", 10, 10, 1, gdal.GDT_Float32)
    one.SetGeoTransform((79, 0.1, 0, 31, 0, -0.1))
    one.SetProjection(srs.ExportToWkt())
    one.GetRasterBand(1).Fill(30.0)
    gdal.Translate(str(tmp_path / "one.nc"), one, format="netCDF")
    md = gdal.GetDriverByName("netCDF").CreateMultiDimensional(str(tmp_path / "clim.nc"))
    root = md.GetRootGroup()
    dy, dx = root.CreateDimension("lat", None, None, 4), root.CreateDimension("lon", None, None, 4)
    for name in ("tmax", "rain"):
        root.CreateMDArray(name, [dy, dx], gdal.ExtendedDataType.Create(gdal.GDT_Float32))
    md = None
    return tmp_path


def test_csv_becomes_points(registry: Any, project: Any, files: Path) -> None:
    g = ok(registry.call("layers.add", {"source": str(files / "gauges.csv")}))
    assert g["data"]["geometry_type"] == "Point" and g["data"]["crs"]["authid"] == "EPSG:4326"
    assert g["data"]["feature_count"] == 3 and codes(g)["crs_assumed"] == "info"
    semi = ok(registry.call("layers.add", {"source": str(files / "semi.csv")}))
    from qgis.core import QgsProject

    geoms = [
        f.geometry().asWkt(2)
        for f in QgsProject.instance().mapLayersByName("semi")[0].getFeatures()
    ]
    assert geoms == ["Point (79.1 30.5)", "Point (79.2 30.6)"]  # decimal commas
    assert semi["data"]["fields"][3]["name"] == "rain"
    table = ok(registry.call("layers.add", {"source": str(files / "table.csv")}))
    assert table["data"]["kind"] == "table" and not table["warnings"]
    holes = ok(registry.call("layers.add", {"source": str(files / "holes.csv")}))
    assert codes(holes)["rows_without_geometry"] == "warning"


def test_csv_crs_rules(registry: Any, project: Any, files: Path) -> None:
    wkt = registry.call("layers.add", {"source": str(files / "wkt.csv")})
    assert wkt["error"]["code"] == "invalid_arguments" and "crs" in wkt["error"]["hint"]
    ok(registry.call("layers.add", {"source": str(files / "wkt.csv"), "crs": "EPSG:4326"}))
    utm = registry.call("layers.add", {"source": str(files / "utm.csv")})
    assert utm["error"]["code"] == "invalid_arguments" and "EPSG:32644" in utm["error"]["hint"]
    placed = ok(
        registry.call("layers.add", {"source": str(files / "utm.csv"), "crs": "EPSG:32644"})
    )
    assert placed["data"]["crs"]["authid"] == "EPSG:32644"
    typo = registry.call("layers.add", {"source": str(files / "gauges.csv"), "x_field": "longitud"})
    assert typo["error"]["code"] == "not_found" and "lon" in typo["error"]["hint"]


def test_sublayers(registry: Any, project: Any, files: Path) -> None:
    many = registry.call("layers.add", {"source": str(files / "two.gpkg")})
    assert (
        many["error"]["code"] == "multiple_layers" and "sublayer='rivers'" in many["error"]["hint"]
    )
    towns = ok(
        registry.call("layers.add", {"source": str(files / "two.gpkg"), "sublayer": "TOWNS"})
    )
    assert towns["data"]["name"] == "towns"
    missing = registry.call("layers.add", {"source": str(files / "two.gpkg"), "sublayer": "roads"})
    assert missing["error"]["code"] == "not_found" and "rivers, towns" in missing["error"]["hint"]
    # a one-variable NetCDF is also listed as an MDAL mesh: that is not a second layer
    one = ok(registry.call("layers.add", {"source": str(files / "one.nc")}))
    assert one["data"]["kind"] == "raster"
    clim = registry.call("layers.add", {"source": str(files / "clim.nc")})
    assert clim["error"]["code"] == "multiple_layers" and "tmax" in clim["error"]["message"]
    rain = ok(
        registry.call(
            "layers.add", {"source": str(files / "clim.nc"), "sublayer": "rain", "crs": "EPSG:4326"}
        )
    )
    assert rain["data"]["name"] == "rain" and rain["data"]["crs"]["authid"] == "EPSG:4326"


def test_export_vector_formats(registry: Any, project: Any, files: Path) -> None:
    ok(registry.call("layers.add", {"source": str(files / "gauges.csv")}))
    out = files / "out"
    out.mkdir()
    gpkg = ok(
        registry.call(
            "layers.export", {"layer": "gauges", "path": str(out / "g.gpkg"), "crs": "EPSG:32644"}
        )
    )["data"]
    assert (gpkg["features"], gpkg["crs"], gpkg["layer_name"]) == (3, "EPSG:32644", "g")
    high = ok(
        registry.call(
            "layers.export",
            {
                "layer": "gauges",
                "path": str(out / "g.gpkg"),
                "layer_name": "high",
                "filter": '"elev_m" > 1000',
            },
        )
    )
    assert high["data"]["features"] == 2 and "export_incomplete" not in codes(high)
    again = registry.call(
        "layers.export", {"layer": "gauges", "path": str(out / "g.gpkg"), "layer_name": "high"}
    )
    assert again["error"]["code"] == "already_exists"
    from osgeo import ogr

    ds = ogr.Open(str(out / "g.gpkg"))
    assert sorted(ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())) == ["g", "high"]
    ds = None
    gj = ok(
        registry.call(
            "layers.export",
            {"layer": "gauges", "path": str(out / "g.geojson"), "crs": "EPSG:32644"},
        )
    )
    assert gj["data"]["crs"] == "EPSG:4326" and codes(gj)["crs_forced"] == "warning"
    (files / "long.csv").write_text("station_name,elevation_metres,lon,lat\nA,100,79.1,30.6\n")
    ok(registry.call("layers.add", {"source": str(files / "long.csv")}))
    shp = ok(registry.call("layers.export", {"layer": "long", "path": str(out / "g.shp")}))
    assert shp["data"]["features"] == 1 and codes(shp)["field_names_truncated"] == "warning"
    csv = ok(registry.call("layers.export", {"layer": "gauges", "path": str(out / "g.csv")}))
    assert csv["data"]["features"] == 3 and (out / "g.csvt").exists()
    bad = registry.call("layers.export", {"layer": "gauges", "path": str(out / "g.xyz")})
    assert bad["error"]["code"] == "invalid_arguments"


def test_export_never_overwrites_a_layer_source(registry: Any, project: Any, files: Path) -> None:
    """Real-data test 08: a CSV layer's file:// source slipped past the guard and was overwritten."""
    ok(registry.call("layers.add", {"source": str(files / "gauges.csv")}))
    before = (files / "gauges.csv").read_text()
    res = registry.call(
        "layers.export", {"layer": "gauges", "path": str(files / "gauges.csv"), "overwrite": True}
    )
    assert res["error"]["code"] == "output_in_use"
    assert (files / "gauges.csv").read_text() == before


def test_export_raster(registry: Any, project: Any, data_dir: Path, tmp_path: Path) -> None:
    from osgeo import gdal

    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    tif = ok(registry.call("layers.export", {"layer": "dem", "path": str(tmp_path / "d.tif")}))[
        "data"
    ]
    assert (tif["width"], tif["height"], tif["format"]) == (10, 8, "GTiff")
    cog = ok(
        registry.call(
            "layers.export",
            {"layer": "dem", "path": str(tmp_path / "d_cog.tif"), "cog": True, "crs": "EPSG:4326"},
        )
    )
    assert (
        cog["data"]["format"] == "COG"
        and cog["data"]["crs"] == "EPSG:4326"
        and "resampled" in codes(cog)
    )
    assert "LAYOUT=COG" in gdal.Info(str(tmp_path / "d_cog.tif"))
    assert registry.call("layers.export", {"layer": "dem", "path": str(tmp_path / "d.png")})[
        "is_error"
    ]


def test_web_layer_uris_offline(registry: Any, project: Any) -> None:
    from mcp_for_qgis_host.web import plan_web_layer

    osm = plan_web_layer(
        "xyz", None, layer="osm", crs=None, image_format=None, page_size=None, max_features=None
    )
    from qgis.core import QgsDataSourceUri

    decoded = QgsDataSourceUri()
    decoded.setEncodedUri(osm.uri)  # the encoding differs between QGIS 3 and 4: compare decoded
    assert decoded.param("url") == "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    assert osm.attribution and "OpenStreetMap" in osm.attribution
    res = ok(registry.call("layers.add_web", {"service": "xyz", "layer": "osm"}))
    assert res["data"]["provider"] == "wms" and codes(res)["attribution_required"] == "info"
    assert (
        registry.call("layers.add_web", {"service": "xyz", "layer": "gmaps"})["error"]["code"]
        == "not_found"
    )
    assert registry.call("layers.add_web", {"service": "xyz", "url": "https://x/tiles.png"})[
        "is_error"
    ]
    assert (
        registry.call("layers.add_web", {"service": "wfs"})["error"]["code"] == "invalid_arguments"
    )
    arc = registry.call(
        "layers.add_web",
        {"service": "arcgis_feature", "url": "https://h/arcgis/rest/services/X/FeatureServer"},
    )
    assert arc["error"]["code"] == "invalid_arguments"


@pytest.mark.network
@pytest.mark.skipif(
    not os.environ.get("MCP_FOR_QGIS_NETWORK_TESTS"), reason="needs MCP_FOR_QGIS_NETWORK_TESTS=1"
)
def test_wfs_completeness_live(registry: Any, project: Any) -> None:
    url = "https://geoserver.mundialis.de/geoserver/wfs"
    name = "meike_reimann:Ortsteile_Bonn"
    full = ok(
        registry.call(
            "layers.add_web", {"service": "wfs", "url": url, "layer": name, "page_size": 10}
        )
    )
    assert codes(full)["wfs_complete"] == "info"
    capped = ok(
        registry.call(
            "layers.add_web", {"service": "wfs", "url": url, "layer": name, "max_features": 20}
        )
    )
    assert codes(capped)["wfs_incomplete"] == "critical" and capped["complete"] is False


# ---------------------------------------------------------------- audit 2026-12-12


def _raster_without_crs(path: Path, size: int = 10) -> None:
    import numpy as np
    from osgeo import gdal

    ds = gdal.GetDriverByName("GTiff").Create(str(path), size, size, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((500000.0, 30.0, 0.0, 3400000.0, 0.0, -30.0))
    ds.GetRasterBand(1).WriteArray(np.arange(size * size, dtype="float32").reshape(size, size))
    ds = None


def test_raster_export_uses_the_layers_crs(registry: Any, project: Any, tmp_path: Path) -> None:
    """A CRS set on a file without one was dropped, or UTM metres were relabelled as degrees."""
    from osgeo import gdal, osr

    src = tmp_path / "nocrs.tif"
    _raster_without_crs(src)
    ok(registry.call("layers.add", {"source": str(src), "name": "dem", "crs": "EPSG:32644"}))
    plain = ok(registry.call("layers.export", {"layer": "dem", "path": str(tmp_path / "a.tif")}))
    assert plain["data"]["crs"] == "EPSG:32644"
    geo = ok(registry.call("layers.export", {
        "layer": "dem", "path": str(tmp_path / "b.tif"), "crs": "EPSG:4326",
    }))  # fmt: skip
    assert geo["data"]["crs"] == "EPSG:4326"
    ds = gdal.Open(str(tmp_path / "b.tif"))
    x, _dx, _, y, _, _dy = ds.GetGeoTransform()
    assert 80.9 < x < 81.1 and 30.6 < y < 30.8, (x, y)  # 500000 E, 3400000 N in zone 44N
    assert osr.SpatialReference(ds.GetProjection()).IsGeographic()


def test_create_never_replaces_a_file_a_layer_reads(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    path = str(tmp_path / "sites.gpkg")
    spec = {"name": "sites", "geometry": "point", "path": path,
            "fields": [{"name": "k", "type": "integer"}]}  # fmt: skip
    ok(registry.call("layers.create", spec))
    again = registry.call("layers.create", {**spec, "name": "other", "overwrite": True})
    assert again["is_error"] and again["error"]["code"] == "output_in_use", again
    assert project.mapLayersByName("sites")[0].fields().names() == ["fid", "k"]


def test_csv_codes_keep_their_leading_zeros(registry: Any, project: Any, tmp_path: Path) -> None:
    """Type detection read "01234" as 1234, which breaks joins on codes."""
    path = tmp_path / "codes.csv"
    path.write_text("lon,lat,code,count\n78.1,30.2,01234,007\n78.2,30.3,56789,12\n")
    res = registry.call("layers.add", {"source": str(path)})
    assert not res["is_error"] and "kept_as_text" in {w["code"] for w in res["warnings"]}
    rows = ok(registry.call("layers.features", {"layer": "codes"}))["data"]["features"]
    assert [r["attributes"]["code"] for r in rows] == ["01234", "56789"]
    assert [r["attributes"]["count"] for r in rows] == ["007", "12"]


def test_suggest_projected_refuses_a_box_that_is_not_lon_lat(registry: Any, project: Any) -> None:
    def suggest(**args: Any) -> dict[str, Any]:
        result: dict[str, Any] = registry.call("crs.suggest_projected", args)
        return result

    metres = suggest(extent={"xmin": 500000, "ymin": 3400000, "xmax": 510000, "ymax": 3410000})
    assert metres["is_error"] and metres["error"]["code"] == "invalid_arguments"
    assert "crs" in metres["error"]["hint"]
    ok(suggest(extent={"xmin": 500000, "ymin": 3400000, "xmax": 510000, "ymax": 3410000,
                       "crs": "EPSG:32644"}))  # fmt: skip
    ok(registry.call("layers.create", {"name": "empty", "geometry": "point"}))
    empty = suggest(layer="empty")
    assert empty["is_error"] and empty["error"]["code"] == "invalid_arguments", empty
