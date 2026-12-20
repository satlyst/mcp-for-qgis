# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Reading attributes, sampling rasters and working with CRSs."""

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
def pts(registry: Any, project: Any, data_dir: Path) -> Any:
    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson"), "name": "pts"}))
    return registry


def test_features_filter_order_and_pages(pts: Any) -> None:
    every = ok(pts.call("layers.features", {"layer": "pts"}))
    assert every["complete"] is True
    assert [f["attributes"]["name"] for f in every["data"]["features"]] == ["p0", "p1", "p2"]
    assert every["data"]["total"] == 3 and every["data"]["units"] == "degrees"

    page = ok(
        pts.call(
            "layers.features",
            {
                "layer": "pts",
                "order_by": "elev",
                "descending": True,
                "limit": 1,
                "offset": 1,
                "fields": ["elev"],
                "geometry": "centroid",
            },
        )
    )
    data = page["data"]
    assert data["features"][0]["attributes"] == {"elev": 1001}
    assert data["features"][0]["geometry"] == [78.01, 30.5]
    assert data["more"] is True and page["complete"] is False and data["total"] == 3

    hits = ok(pts.call("layers.features", {"layer": "pts", "filter": '"elev" > 1000'}))
    assert hits["data"]["total"] == 2
    none = ok(pts.call("layers.features", {"layer": "pts", "filter": '"elev" > 5000'}))
    assert none["data"]["features"] == [] and "no_match" in codes(none)
    wkt = ok(pts.call("layers.features", {"layer": "pts", "limit": 1, "geometry": "wkt"}))
    assert wkt["data"]["features"][0]["geometry"].startswith("Point")


def test_features_errors(pts: Any, data_dir: Path) -> None:
    bad = pts.call("layers.features", {"layer": "pts", "filter": '"elev" >>> 3'})
    assert bad["error"]["code"] == "invalid_arguments"
    typo = pts.call("layers.features", {"layer": "pts", "filter": '"elevation" > 3'})
    assert typo["error"]["code"] == "not_found" and "elev" in typo["error"]["hint"]
    field = pts.call("layers.features", {"layer": "pts", "fields": ["nam"]})
    assert "Did you mean name" in field["error"]["hint"]
    ok(pts.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    raster = pts.call("layers.features", {"layer": "dem"})
    assert (
        raster["error"]["code"] == "invalid_arguments"
        and "raster.sample" in raster["error"]["hint"]
    )
    assert pts.call("layers.features", {"layer": "pts", "limit": 0})["is_error"]


def test_field_names_match_ignoring_case(pts: Any) -> None:
    """Real-data test 05: an agent wrote name/pop_est for NAME/POP_EST and was refused."""
    res = ok(
        pts.call(
            "layers.features",
            {"layer": "pts", "fields": ["NAME"], "filter": '"ELEV" > 1000', "order_by": "ELEV"},
        )
    )
    assert [f["attributes"] for f in res["data"]["features"]] == [{"name": "p1"}, {"name": "p2"}]
    assert codes(res)["field_matched"] == "info"
    stats = ok(pts.call("layers.field_stats", {"layer": "pts", "field": "ELEV"}))
    assert stats["data"]["field"] == "elev" and stats["data"]["count"] == 3
    measured = ok(pts.call("layers.features", {"layer": "pts", "filter": "$area >= 0"}))
    assert "measure_units" in codes(measured)


def test_field_stats(pts: Any) -> None:
    num = ok(pts.call("layers.field_stats", {"layer": "pts", "field": "elev"}))["data"]
    assert (num["count"], num["min"], num["max"], num["sum"]) == (3, 1000, 1002, 3003)
    assert num["mean"] == pytest.approx(1001) and num["median"] == 1001
    assert num["stddev"] == pytest.approx(1.0)
    text = ok(pts.call("layers.field_stats", {"layer": "pts", "field": "name"}))["data"]
    assert text["distinct"] == 3 and text["min"] == "p0" and text["mean"] is None
    some = ok(
        pts.call(
            "layers.field_stats", {"layer": "pts", "field": "elev", "filter": "\"name\" <> 'p0'"}
        )
    )
    assert some["data"]["count"] == 2


def test_raster_sample(registry: Any, project: Any, data_dir: Path) -> None:
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"}))
    res = ok(
        registry.call(
            "raster.sample",
            {"layer": "dem", "points": [[500015, 3399985], [400000, 3000000]], "crs": "EPSG:32644"},
        )
    )
    first, far = res["data"]["samples"]
    assert first["values"] == [100.0] and first["pixel"] == [0, 0] and first["inside"]
    assert far["inside"] is False and far["values"] == [None]
    assert codes(res)["points_outside"] == "warning"

    ok(
        registry.call(
            "layers.add", {"source": str(data_dir / "reflectance_wgs84.tif"), "name": "refl"}
        )
    )
    scaled = ok(
        registry.call(
            "raster.sample", {"layer": "refl", "points": [[78.0002, 30.4998]], "crs": "EPSG:4326"}
        )
    )
    assert scaled["data"]["samples"][0]["values"][0] == pytest.approx(0.02)  # 1200*1e-4 - 0.1
    assert scaled["data"]["scale_applied"] == [1]

    swapped = registry.call(
        "raster.sample", {"layer": "refl", "points": [[30.5, 178.0]], "crs": "EPSG:4326"}
    )
    assert swapped["error"]["code"] == "invalid_arguments"
    lost = ok(
        registry.call(
            "raster.sample", {"layer": "refl", "points": [[10.0, 10.0]], "crs": "EPSG:4326"}
        )
    )
    assert codes(lost)["points_outside"] == "critical"


def test_crs_tools(registry: Any) -> None:
    info = ok(registry.call("crs.info", {"crs": "EPSG:32644"}))["data"]
    assert info["crs"]["units"] == "meters" and info["ellipsoid"] == "EPSG:7030"
    assert info["area_of_use"][0] == pytest.approx(78.0)

    moved = ok(
        registry.call(
            "crs.transform",
            {"points": [[81.0, 30.0]], "from_crs": "EPSG:4326", "to_crs": "EPSG:32644"},
        )
    )
    x, y = moved["data"]["points"][0]
    assert x == pytest.approx(500000.0, abs=0.01)  # 81°E is the zone's central meridian
    assert 3_300_000 < y < 3_350_000 and moved["data"]["to_units"] == "meters"
    far = ok(
        registry.call(
            "crs.transform",
            {"points": [[0.0, 30.0]], "from_crs": "EPSG:4326", "to_crs": "EPSG:32644"},
        )
    )
    assert "outside_area_of_use" in codes(far)

    here = ok(registry.call("crs.suggest_projected", {"point": [79.06, 30.73]}))["data"]
    assert here["crs"] == "EPSG:32644"
    south = ok(registry.call("crs.suggest_projected", {"point": [-47.9, -15.8]}))["data"]
    assert south["crs"] == "EPSG:32723"
    wide = ok(
        registry.call(
            "crs.suggest_projected", {"extent": {"xmin": 68, "ymin": 8, "xmax": 97, "ymax": 37}}
        )
    )
    assert "area_spans_utm_zones" in codes(wide)
    world = ok(
        registry.call(
            "crs.suggest_projected",
            {"extent": {"xmin": -180, "ymin": -90, "xmax": 180, "ymax": 84}},
        )
    )
    assert world["data"]["crs"] == "EPSG:6933"
    polar = ok(registry.call("crs.suggest_projected", {"point": [10.0, 88.0]}))["data"]
    assert polar["crs"] == "EPSG:5041"
    assert registry.call("crs.suggest_projected", {})["error"]["code"] == "invalid_arguments"
