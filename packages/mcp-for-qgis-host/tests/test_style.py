# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Styling vector and raster layers."""

from __future__ import annotations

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
def layers(registry: Any, project: Any, data_dir: Path) -> Any:
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson"), "name": "pts"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    return registry


def test_single_categorized_graduated(layers: Any) -> None:
    single = ok(layers.call("style.vector", {"layer": "pts", "color": "#ff0000", "size": 3}))[
        "data"
    ]
    assert single["renderer"] == "singleSymbol" and single["classes"][0]["color"] == "#ff0000"

    cat = ok(
        layers.call(
            "style.vector",
            {"layer": "pts", "mode": "categorized", "field": "NAME", "ramp": "viridis"},
        )
    )
    data = cat["data"]
    assert data["field"] == "name" and [c["value"] for c in data["classes"]] == ["p0", "p1", "p2"]
    assert len({c["color"] for c in data["classes"]}) == 3 and "field_matched" in codes(cat)

    grad = ok(
        layers.call(
            "style.vector",
            {"layer": "pts", "mode": "graduated", "field": "elev", "classes": 2, "method": "equal"},
        )
    )["data"]
    assert grad["renderer"] == "graduatedSymbol" and len(grad["classes"]) == 2
    assert grad["min"] == pytest.approx(1000) and grad["max"] == pytest.approx(1002)

    from qgis.core import QgsProject

    assert (
        type(QgsProject.instance().mapLayersByName("pts")[0].renderer()).__name__
        == "QgsGraduatedSymbolRenderer"
    )
    assert QgsProject.instance().isDirty()


def test_vector_errors(layers: Any) -> None:
    text = layers.call("style.vector", {"layer": "pts", "mode": "graduated", "field": "name"})
    assert text["error"]["code"] == "invalid_arguments" and "categorized" in text["error"]["hint"]
    ramp = layers.call(
        "style.vector", {"layer": "pts", "mode": "categorized", "field": "name", "ramp": "Viridiss"}
    )
    assert ramp["error"]["code"] == "not_found" and "Viridis" in ramp["error"]["hint"]
    colour = layers.call("style.vector", {"layer": "pts", "color": "notacolour"})
    assert colour["error"]["code"] == "invalid_arguments"
    assert layers.call("style.vector", {"layer": "dem"})["error"]["code"] == "invalid_arguments"
    assert layers.call("style.vector", {"layer": "pts", "mode": "categorized"})["is_error"]


def test_too_many_categories(registry: Any, project: Any, tmp_path: Path) -> None:
    import json

    feats = [
        {
            "type": "Feature",
            "properties": {"id": i},
            "geometry": {"type": "Point", "coordinates": [i * 0.01, 0]},
        }
        for i in range(80)
    ]
    path = tmp_path / "many.geojson"
    path.write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    ok(registry.call("layers.add", {"source": str(path), "name": "many"}))
    res = registry.call("style.vector", {"layer": "many", "mode": "categorized", "field": "id"})
    assert res["error"]["code"] == "invalid_arguments" and "graduated" in res["error"]["hint"]


def test_raster_styles(layers: Any, data_dir: Path) -> None:
    flat = ok(layers.call("style.raster", {"layer": "dem", "mode": "pseudocolor"}))
    assert "flat_band" in codes(flat)  # the test DEM is all 100
    given = ok(
        layers.call(
            "style.raster",
            {
                "layer": "dem",
                "min": 0,
                "max": 3000,
                "classes": 4,
                "ramp": "Spectral",
                "invert": True,
            },
        )
    )["data"]
    assert [c["value"] for c in given["classes"]] == [0, 1000, 2000, 3000]
    assert given["renderer"] == "singlebandpseudocolor"
    gray = ok(layers.call("style.raster", {"layer": "dem", "mode": "gray", "min": 0, "max": 10}))[
        "data"
    ]
    assert gray["min"] == 0 and gray["max"] == 10
    hs = ok(layers.call("style.raster", {"layer": "dem", "mode": "hillshade"}))
    assert hs["data"]["renderer"] == "hillshade" and "geographic_dem" not in codes(hs)

    ok(
        layers.call(
            "layers.add", {"source": str(data_dir / "reflectance_wgs84.tif"), "name": "geo"}
        )
    )
    geo = ok(layers.call("style.raster", {"layer": "geo", "mode": "hillshade"}))
    assert codes(geo)["geographic_dem"] == "info"
    raw = ok(layers.call("style.raster", {"layer": "geo", "mode": "hillshade", "z_factor": 1}))
    assert codes(raw)["z_factor_in_degrees"] == "warning"  # real-data test 07: black hillshade
    bad = layers.call("style.raster", {"layer": "geo", "mode": "rgb"})
    assert bad["error"]["code"] == "invalid_arguments"  # one band only


def test_labels_and_qml(layers: Any, tmp_path: Path) -> None:
    lab = ok(layers.call("style.labels", {"layer": "pts", "field": "Name", "size": 10}))
    assert lab["data"]["field"] == "name"
    expr = ok(
        layers.call(
            "style.labels", {"layer": "pts", "expression": "\"name\" || ' (' || \"elev\" || ' m)'"}
        )
    )
    assert expr["data"]["field"].startswith('"name"')
    assert layers.call("style.labels", {"layer": "pts"})["is_error"]
    assert (
        ok(layers.call("style.labels", {"layer": "pts", "enabled": False}))["data"]["renderer"]
        == "labels off"
    )

    ok(layers.call("style.vector", {"layer": "pts", "color": "#00ff00"}))
    qml = str(tmp_path / "pts.qml")
    ok(layers.call("style.save_qml", {"layer": "pts", "path": qml}))
    assert (
        layers.call("style.save_qml", {"layer": "pts", "path": qml})["error"]["code"]
        == "already_exists"
    )
    ok(layers.call("style.vector", {"layer": "pts", "color": "#0000ff"}))
    ok(layers.call("style.load_qml", {"layer": "pts", "path": qml}))
    from qgis.core import QgsProject

    sym = QgsProject.instance().mapLayersByName("pts")[0].renderer().symbol()
    assert sym.color().name() == "#00ff00"
    assert (
        layers.call("style.load_qml", {"layer": "pts", "path": str(tmp_path / "x.qml")})["error"][
            "code"
        ]
        == "not_found"
    )


def _table(name: str, values: list[Any], kind: str = "integer") -> Any:
    """A point layer with one field ``v`` holding ``values`` (None = NULL)."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer

    layer = QgsVectorLayer(f"Point?crs=EPSG:4326&field=v:{kind}", name, "memory")
    feats = []
    for i, value in enumerate(values):
        feat = QgsFeature(layer.fields())
        feat.setAttributes([value])
        feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(i * 0.01, 0)))
        feats.append(feat)
    assert layer.dataProvider().addFeatures(feats)[0]
    layer.updateExtents()
    QgsProject.instance().addMapLayer(layer)
    return layer


def test_categories_count_sort_and_null(registry: Any, project: Any) -> None:
    """Audit: NULL took a slot of the 60-class cap, numbers sorted as text, NULLs went unsaid."""
    args = {"mode": "categorized", "field": "v"}
    _table("over", [None, None, *range(61)])  # 61 values: one more than a style may have
    over = registry.call("style.vector", {"layer": "over", **args})
    assert over["error"]["code"] == "invalid_arguments"  # not 60 classes with one dropped
    _table("full", [None, *range(60)])  # exactly 60 values and a NULL: all 60 get a class
    full = ok(registry.call("style.vector", {"layer": "full", **args}))
    assert [c["value"] for c in full["data"]["classes"]] == list(range(60))
    _table("few", [10, 2, None, 1, 11, 0, None])
    few = ok(registry.call("style.vector", {"layer": "few", **args}))
    assert [c["value"] for c in few["data"]["classes"]] == [0, 1, 2, 10, 11]  # not 0,1,10,11,2
    warning = next(w for w in few["warnings"] if w["code"] == "null_values")
    assert warning["details"]["features"] == 2 and "2 feature" in warning["message"]
    _table("clean", [3, 1, 2])
    assert "null_values" not in codes(ok(registry.call("style.vector", {"layer": "clean", **args})))
    _table("words", ["b", "a", None], kind="string")
    words = ok(registry.call("style.vector", {"layer": "words", **args}))
    assert [c["value"] for c in words["data"]["classes"]] == ["a", "b"]


def test_log_classes_need_positive_values(registry: Any, project: Any) -> None:
    """Audit: method="log" on a field with 0 or a negative value was an internal error."""
    args = {"mode": "graduated", "field": "v", "method": "log", "classes": 3}
    for name, values in (("zero", [0, 1, 10, 100, 1000]), ("minus", [-5, 1, 10, 100, 1000])):
        _table(name, values, kind="double")
        res = registry.call("style.vector", {"layer": name, **args})
        assert res["error"]["code"] == "invalid_arguments", res
        assert "above 0" in res["error"]["message"]
    _table("plus", [1, 10, 100, 1000, 10000], kind="double")
    good = ok(registry.call("style.vector", {"layer": "plus", **args}))
    assert good["data"]["min"] == pytest.approx(1) and good["data"]["max"] == pytest.approx(10000)


def test_label_expression_fields_are_checked(layers: Any) -> None:
    """Audit: an expression naming a field the layer lacks labelled nothing, silently."""
    bad = layers.call("style.labels", {"layer": "pts", "expression": "\"nam\" || ' m'"})
    assert bad["error"]["code"] == "not_found" and "name" in bad["error"]["hint"]
    broken = layers.call("style.labels", {"layer": "pts", "expression": '"name" ||'})
    assert broken["error"]["code"] == "invalid_arguments"
    ok(layers.call("style.labels", {"layer": "pts", "expression": 'upper("name")'}))


def test_raster_range_is_exact_or_says_it_is_not(
    registry: Any, project: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit: min/max came from a 250,000-pixel sample, so a peak could be missed, unsaid."""
    import numpy as np
    from osgeo import gdal, osr

    from mcp_for_qgis_host.toolsets import style

    path = tmp_path / "peak.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(path), 1200, 1000, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((500000, 10, 0, 3400000, 0, -10))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    ds.SetProjection(srs.ExportToWkt())
    z = np.full((1000, 1200), 100.0, dtype="float32")
    z[501, 400] = 9000.0  # one peak and one pit among 1.2 million pixels
    z[752, 1001] = -40.0
    ds.GetRasterBand(1).WriteArray(z)
    ds = None
    ok(registry.call("layers.add", {"source": str(path), "name": "peak"}))
    args = {"layer": "peak", "mode": "gray", "stretch": "minmax"}
    exact = ok(registry.call("style.raster", args))
    assert (exact["data"]["min"], exact["data"]["max"]) == (-40.0, 9000.0)
    assert "approximate_range" not in codes(exact)
    monkeypatch.setattr(style, "EXACT_PIXELS", 1_000_000)  # now this raster counts as large
    rough = ok(registry.call("style.raster", args))
    warning = next(w for w in rough["warnings"] if w["code"] == "approximate_range")
    assert "sample" in warning["message"] and "approximate" in warning["message"]
    given = ok(registry.call("style.raster", {**args, "min": 0, "max": 200}))
    assert "approximate_range" not in codes(given)  # nothing was estimated
