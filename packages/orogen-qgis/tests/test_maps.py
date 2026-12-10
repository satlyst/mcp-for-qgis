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
