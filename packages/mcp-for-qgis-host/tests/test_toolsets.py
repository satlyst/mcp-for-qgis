# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mcp_for_qgis_protocol import ToolError

pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result["warnings"]}


def test_every_tool_has_schema_and_docs(registry: Any) -> None:
    names = {s.qualified_name for s in registry.specs()}
    assert {"project.info", "project.new", "layers.add", "layers.info", "layers.list"} <= names
    for spec in registry.specs():
        assert spec.description
        assert spec.input_schema["type"] == "object"


def test_project_info_empty(registry: Any, project: Any) -> None:
    data = ok(registry.call("project.info"))["data"]
    assert data["layer_count"] == 0
    assert data["file"] is None
    assert data["crs"]["valid"] in (True, False)


def test_add_utm_raster_reports_units(registry: Any, project: Any, data_dir: Path) -> None:
    res = ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif")}))
    data = res["data"]
    assert data["kind"] == "raster"
    assert data["name"] == "dem_utm"
    assert data["crs"]["authid"] == "EPSG:32644"
    assert data["crs"]["units"] == "meters"
    assert data["crs"]["is_geographic"] is False
    assert data["width"] == 10 and data["height"] == 8
    assert data["pixel_size_x"] == pytest.approx(30)
    assert data["bands"][0]["nodata"] == -9999
    assert data["bands"][0]["data_type"] == "Float32"
    assert codes(res) == set()  # nothing to warn about


def test_scaled_geographic_raster_warns(registry: Any, project: Any, data_dir: Path) -> None:
    res = ok(registry.call("layers.add", {"source": str(data_dir / "reflectance_wgs84.tif")}))
    band = res["data"]["bands"][0]
    assert band["scale"] == pytest.approx(0.0001)
    assert band["offset"] == pytest.approx(-0.1)
    assert {"geographic_crs", "scaled_raster", "no_nodata"} <= codes(res)


def test_vector_points(registry: Any, project: Any, data_dir: Path) -> None:
    res = ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson"), "name": "P"}))
    data = res["data"]
    assert data["kind"] == "vector"
    assert data["feature_count"] == 3
    assert data["geometry_type"] == "Point"
    assert [f["name"] for f in data["fields"]] == ["name", "elev"]
    assert data["extent"]["xmin"] == pytest.approx(78.0)
    assert "geographic_crs" in codes(res)


def test_list_info_remove_and_resolution(registry: Any, project: Any, data_dir: Path) -> None:
    from qgis.core import QgsRasterLayer

    ok(registry.call("layers.add", {"source": str(data_dir / "points.geojson"), "name": "pts"}))
    second = ok(
        registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "pts"})
    )
    assert second["data"]["name"] == "pts_2"  # names stay unique
    assert "renamed" in codes(second)
    # Projects made elsewhere can still contain duplicate names: those are ambiguous.
    project.addMapLayer(QgsRasterLayer(str(data_dir / "dem_utm.tif"), "pts"))
    listed = ok(registry.call("layers.list"))["data"]
    assert sorted(x["name"] for x in listed) == ["pts", "pts", "pts_2"]
    amb = registry.call("layers.info", {"layer": "pts"})
    assert amb["error"]["code"] == "ambiguous_layer"
    layer_id = next(x["id"] for x in listed if x["name"] == "pts")
    assert ok(registry.call("layers.info", {"layer": layer_id}))["data"]["id"] == layer_id
    missing = registry.call("layers.info", {"layer": "nope"})
    assert missing["error"]["code"] == "not_found"
    assert "pts" in missing["error"]["hint"]
    removed = ok(registry.call("layers.remove", {"layer": layer_id}))["data"]
    assert removed["removed_id"] == layer_id
    assert ok(registry.call("layers.info", {"layer": "PTS"}))["data"]["name"] == "pts"


def test_add_errors_are_atomic(registry: Any, project: Any, data_dir: Path) -> None:
    missing = registry.call("layers.add", {"source": str(data_dir / "nope" / "x.tif")})
    assert missing["error"]["code"] == "not_found"
    assert str(data_dir) in missing["error"]["hint"]
    rel = registry.call("layers.add", {"source": "relative.tif"})
    assert rel["error"]["code"] == "invalid_arguments"
    junk = registry.call("layers.add", {"source": str(data_dir / "notes.txt"), "kind": "raster"})
    assert junk["error"]["code"] == "open_failed"
    assert ok(registry.call("project.info"))["data"]["layer_count"] == 0


def test_project_save_new_open_cycle(
    registry: Any, project: Any, data_dir: Path, tmp_path: Path
) -> None:
    ok(registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif")}))
    assert ok(registry.call("project.info"))["data"]["unsaved_changes"] is True
    # refusing to drop unsaved work
    refused = registry.call("project.new", {})
    assert refused["error"]["code"] == "unsaved_changes"
    # saving into a missing folder fails before touching the project (benchmark L-01)
    bad = registry.call("project.save", {"path": str(tmp_path / "missing" / "p.qgz")})
    assert bad["error"]["code"] == "not_found"
    assert registry.call("project.save", {})["error"]["code"] == "no_file"
    wrong_ext = registry.call("project.save", {"path": str(tmp_path / "p.txt")})
    assert wrong_ext["error"]["code"] == "invalid_arguments"
    target = tmp_path / "p.qgz"
    saved = ok(registry.call("project.save", {"path": str(target)}))["data"]
    assert saved["file"] == str(target) and saved["unsaved_changes"] is False
    assert registry.call("project.save", {"path": str(target)})["is_error"] is False  # same file
    other = tmp_path / "q.qgz"
    other.write_bytes(b"")
    clobber = registry.call("project.save", {"path": str(other)})
    assert clobber["error"]["code"] == "already_exists"
    ok(registry.call("project.save", {}))
    fresh = ok(registry.call("project.new", {"crs": "EPSG:32644", "title": "T"}))["data"]
    assert fresh["layer_count"] == 0 and fresh["crs"]["authid"] == "EPSG:32644"
    assert fresh["title"] == "T"
    opened = ok(registry.call("project.open", {"path": str(target)}))
    assert opened["data"]["layer_count"] == 1
    assert registry.call("project.open", {"path": str(data_dir / "notes.txt")})["is_error"]


def test_crs_tools(registry: Any, project: Any) -> None:
    bad = registry.call("project.new", {"crs": "EPSG:999999"})
    assert bad["error"]["code"] == "invalid_crs"
    res = ok(registry.call("project.set_crs", {"crs": "EPSG:4326"}))
    assert res["data"]["crs"]["is_geographic"] is True
    assert "geographic_crs" in codes(res)
    feet = ok(registry.call("project.set_crs", {"crs": "EPSG:2263"}))  # NY State Plane, US feet
    assert "non_metric_units" in codes(feet)
    proj = ok(registry.call("project.set_crs", {"crs": "+proj=utm +zone=44 +datum=WGS84"}))
    assert proj["data"]["crs"]["units"] == "meters"


def test_redact() -> None:
    from mcp_for_qgis_host.describe import redact

    uri = "/vsicurl/https://x.blob/a.tif?st=1&sig=abc%2F123&se=2&api_key=K"
    assert redact(uri) == "/vsicurl/https://x.blob/a.tif?st=1&sig=REDACTED&se=2&api_key=REDACTED"
    assert redact("dbname='x' password=hunter2 host=h") == "dbname='x' password=REDACTED host=h"


# ---------------------------------------------------------------- audit 2026-12-12


def test_unknown_ellipsoid_is_refused(registry: Any, project: Any) -> None:
    """QGIS stores an unknown ellipsoid name and then measures on the plane."""
    bad = registry.call("project.set_crs", {"crs": "EPSG:4326", "ellipsoid": "garbage"})
    assert bad["is_error"] and bad["error"]["code"] == "invalid_arguments"
    good = registry.call("project.set_crs", {"crs": "EPSG:4326", "ellipsoid": "epsg:7030"})
    assert not good["is_error"] and project.ellipsoid() == "EPSG:7030"
    assert not registry.call("project.set_crs", {"crs": "EPSG:4326", "ellipsoid": "NONE"})[
        "is_error"
    ]


def test_unsaved_layer_edits_are_not_dropped_silently(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    """Edits in an edit session do not make the project dirty; closing or removing lost them."""
    made = registry.call("layers.create", {
        "name": "sites", "geometry": "point", "path": str(tmp_path / "sites.gpkg"),
        "fields": [{"name": "k", "type": "integer"}],
    })  # fmt: skip
    assert not made["is_error"], made
    assert not registry.call("project.save", {"path": str(tmp_path / "p.qgz")})["is_error"]
    assert not registry.call("edits.start", {"layer": "sites"})["is_error"]
    added = registry.call("features.add", {
        "layer": "sites", "features": [{"geometry": "POINT (1 1)", "attributes": {"k": 1}}],
    })  # fmt: skip
    assert not added["is_error"], added
    project.setDirty(False)
    for tool, args in (
        ("project.new", {}),
        ("project.open", {"path": str(tmp_path / "p.qgz")}),
        ("layers.remove", {"layer": "sites"}),
    ):
        refused = registry.call(tool, args)
        assert refused["is_error"] and refused["error"]["code"] == "unsaved_changes", refused
    assert project.mapLayersByName("sites")[0].isModified()
    assert not registry.call("layers.remove", {"layer": "sites", "discard_edits": True})["is_error"]


def test_tools_do_not_end_the_users_edit_session_on_a_protected_layer(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    """QGIS Desktop does not lock protected layers: the user may be editing one."""
    from mcp_for_qgis_host import policy

    made = registry.call("layers.create", {
        "name": "parcels", "geometry": "point", "path": str(tmp_path / "parcels.gpkg"),
    })  # fmt: skip
    assert not made["is_error"], made
    layer = project.mapLayersByName("parcels")[0]
    before = policy.current()
    policy.set_current(policy.HostPolicy(protected_layers=("parcels",)))
    try:
        assert layer.startEditing()  # the user, in the QGIS window
        from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(1, 1)))
        assert layer.addFeature(feature)
        for tool in ("edits.commit", "edits.rollback"):
            refused = registry.call(tool, {"layer": "parcels"})
            assert refused["is_error"] and refused["error"]["code"] == "protected_layer", refused
            assert layer.isEditable() and layer.isModified() and layer.featureCount() == 1
    finally:
        layer.rollBack()
        policy.set_current(before)


def test_every_tool_reads_an_extent_the_same_way(registry: Any, project: Any) -> None:
    """Audit 2026-12-12: five readers, five sets of checks (NaN, swapped corners, KeyError)."""
    from mcp_for_qgis_host.processing_params import extent_value
    from mcp_for_qgis_host.refs import read_box

    good = {"xmin": 78, "ymin": 30, "xmax": 79, "ymax": 31, "crs": "EPSG:4326"}
    assert read_box(good) == (78.0, 30.0, 79.0, 31.0, "EPSG:4326")
    assert extent_value(good) == "78.0,79.0,30.0,31.0 [EPSG:4326]"  # QGIS order
    bad = [
        {**good, "xmin": 80},  # minimum above maximum
        {k: v for k, v in good.items() if k != "ymax"},
        {**good, "xmax": float("nan")},
        {**good, "xmax": "east"},
        {**good, "west": 1},
        [78, 30, 79, 31],
    ]
    ok(registry.call("project.set_crs", {"crs": "EPSG:4326"}))
    for extent in bad:
        with pytest.raises(ToolError) as caught:
            extent_value(extent) if isinstance(extent, dict) else read_box(extent)
        assert caught.value.code == "invalid_arguments"
        if not isinstance(extent, dict):
            continue
        for tool, args in (
            ("map.render", {"extent": extent}),
            ("bookmarks.add", {"name": "b", "extent": extent}),
            ("crs.suggest_projected", {"extent": extent}),
        ):
            res = registry.call(tool, args)
            assert res["is_error"] and res["error"]["code"] == "invalid_arguments", (tool, res)
