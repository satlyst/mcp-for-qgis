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
