# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""map.render: stateless rendering to an image, with blank and out-of-extent checks."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

PNG = b"\x89PNG\r\n\x1a\n"


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result["warnings"]}


def image_bytes(result: dict[str, Any]) -> bytes:
    return base64.b64decode(result["images"][0]["data"])


def test_render_visible_layers(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    res = ok(registry.call("map.render", {"width": 400}))
    assert image_bytes(res).startswith(PNG)
    assert res["images"][0]["mime_type"] == "image/png"
    data = res["data"]
    assert data["width"] == 400 and data["image_sent"][0] == 400
    assert data["layers"][0]["name"] == "dem" and data["layers"][0]["in_extent"]
    assert data["crs"]["authid"] == "EPSG:32644"
    assert data["scale"] > 0
    assert not codes(res)  # a real picture: no blank / outside warnings


def test_render_warns_about_blank_and_outside(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    far = ok(
        registry.call("map.render", {"extent": {"xmin": 0, "ymin": 0, "xmax": 1000, "ymax": 1000}})
    )
    assert {"layer_outside_extent", "blank_render"} <= codes(far)
    assert far["data"]["layers"][0]["in_extent"] is False


def test_render_saves_jpeg_and_downscales(
    registry: Any, project: Any, data_dir: Path, tmp_path: Path
) -> None:
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    out = tmp_path / "map.jpg"
    res = ok(
        registry.call(
            "map.render",
            {"layers": ["dem"], "width": 3000, "height": 1500, "image_format": "jpeg",
             "path": str(out)},
        )
    )  # fmt: skip
    assert out.exists() and out.read_bytes()[:2] == b"\xff\xd8"
    assert res["images"][0]["mime_type"] == "image/jpeg"
    assert res["data"]["image_sent"] == [1568, 784]  # what the model gets is bounded
    again = registry.call("map.render", {"path": str(out)})
    assert again["error"]["code"] == "already_exists"


def test_render_errors(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    empty = registry.call("map.render", {})
    assert empty["error"]["code"] == "invalid_arguments"
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    assert registry.call("map.render", {"width": 5})["error"]["code"] == "invalid_arguments"
    bad = registry.call("map.render", {"background": "not-a-colour"})
    assert bad["error"]["code"] == "invalid_arguments"
    missing = registry.call("map.render", {"layers": ["nope"]})
    assert missing["error"]["code"] == "not_found"


def test_opaque_fill_is_uniform_not_blank(
    registry: Any, project: Any, data_dir: Path, tmp_path: Path
) -> None:
    """Real-data test 04: a country polygon filling the view was called "blank"."""
    import json

    poly = tmp_path / "big.geojson"
    ring = [[400000, 3300000], [700000, 3300000], [700000, 3500000], [400000, 3500000],
            [400000, 3300000]]  # fmt: skip
    poly.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "crs": {"type": "name", "properties": {"name": "EPSG:32644"}},
                "features": [
                    {"type": "Feature", "properties": {},
                     "geometry": {"type": "Polygon", "coordinates": [ring]}}
                ],
            }
        )
    )  # fmt: skip
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(poly), "name": "big"}))
    res = ok(
        registry.call(
            "map.render",
            {"extent": {"xmin": 500000, "ymin": 3400000, "xmax": 501000, "ymax": 3401000}},
        )
    )
    assert "uniform_render" in codes(res) and "blank_render" not in codes(res)


def _memory(name: str, geometry: str, wkts: list[str], crs: str = "EPSG:32644") -> Any:
    from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer

    layer = QgsVectorLayer(f"{geometry}?crs={crs}", name, "memory")
    feats = []
    for wkt in wkts:
        feat = QgsFeature(layer.fields())
        feat.setGeometry(QgsGeometry.fromWkt(wkt))
        feats.append(feat)
    assert layer.dataProvider().addFeatures(feats)[0]
    layer.updateExtents()
    QgsProject.instance().addMapLayer(layer)
    return layer


def test_rule_filters_see_map_and_project_variables(registry: Any, project: Any) -> None:
    """Audit: without an expression context @map_scale is NULL, so the rule drew nothing."""
    from qgis.core import QgsRuleBasedRenderer, QgsSymbol

    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    layer = _memory("blocks", "Polygon", ["POLYGON((0 0, 1000 0, 1000 1000, 0 1000, 0 0))"])
    for rule_filter in ("@map_scale < 1000000000", "@project_crs = 'EPSG:32644'"):
        root = QgsRuleBasedRenderer.Rule(None)
        symbol = QgsSymbol.defaultSymbol(layer.geometryType())
        root.appendChild(QgsRuleBasedRenderer.Rule(symbol, 0, 0, rule_filter))
        layer.setRenderer(QgsRuleBasedRenderer(root))
        res = ok(registry.call("map.render", {"layers": ["blocks"], "width": 200}))
        assert "blank_render" not in codes(res), rule_filter


def test_a_straight_line_keeps_its_zoom(registry: Any, project: Any) -> None:
    """Audit: a 5 km east-west line was drawn in a 505 km wide view."""
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    _memory("road", "LineString", ["LINESTRING(500000 3400000, 505000 3400000)"])
    _memory("mast", "LineString", ["LINESTRING(500000 3400000, 500000 3405000)"])
    for name, across in (("road", "x"), ("mast", "y")):
        ext = ok(registry.call("map.render", {"layers": [name], "width": 400}))["data"]["extent"]
        length = ext[f"{across}max"] - ext[f"{across}min"]
        assert 5000 <= length <= 5500, (name, ext)
    # a single point still gets room around it
    _memory("well", "Point", ["POINT(500000 3400000)"])
    ext = ok(registry.call("map.render", {"layers": ["well"], "width": 400}))["data"]["extent"]
    assert 50 <= ext["xmax"] - ext["xmin"] <= 500


def test_explicit_extent_is_not_padded(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    asked = {"xmin": 500000, "ymin": 3399800, "xmax": 500300, "ymax": 3399950}
    res = ok(registry.call("map.render", {"extent": asked, "width": 400, "height": 200}))
    ext = res["data"]["extent"]
    assert {k: ext[k] for k in asked} == pytest.approx(asked)
    # one zero dimension: only that one gets room
    flat = ok(registry.call("map.render", {"extent": {**asked, "ymax": asked["ymin"]},
                                           "width": 400}))["data"]["extent"]  # fmt: skip
    assert (flat["xmin"], flat["xmax"]) == pytest.approx((asked["xmin"], asked["xmax"]))
    assert 0 < flat["ymax"] - flat["ymin"] < 300


def test_dpi_is_checked(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    for dpi in (0, -96, 100000):
        assert registry.call("map.render", {"dpi": dpi})["error"]["code"] == "invalid_arguments"
    assert ok(registry.call("map.render", {"dpi": 300, "width": 200}))["data"]["dpi"] == 300


def test_invalid_layer_is_called_invalid(registry: Any, project: Any, data_dir: Path) -> None:
    """Audit: a layer whose source is gone was reported as lying outside the extent."""
    from qgis.core import QgsProject, QgsVectorLayer

    ok(registry.call("project.new", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    broken = QgsVectorLayer("/nonexistent/gone.shp", "gone", "ogr")
    assert not broken.isValid()
    QgsProject.instance().addMapLayer(broken)
    res = ok(registry.call("map.render", {"layers": ["gone", "dem"], "width": 200}))
    assert "invalid_layer" in codes(res) and "layer_outside_extent" not in codes(res)
    gone = res["data"]["layers"][0]
    assert gone["name"] == "gone" and gone["in_extent"] is False
