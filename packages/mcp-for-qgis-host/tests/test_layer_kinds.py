# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Mesh, point cloud and virtual layers.

Fixtures are written here (a LAS 1.2 file with known classes and heights, a 2DM mesh with
DAT results that have a dry face), so every number is known exactly. Each test reproduces a
failure measured on QGIS 3.44 (docs/research/layer-kinds-research.md): point clouds valid but
unindexed in read-only folders, mesh values NaN until the triangular mesh exists, mesh maps
showing bed elevation, and virtual-layer joins across CRSs returning no rows.
"""

from __future__ import annotations

import os
import stat
import struct
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

CLASSES = {1: 100, 2: 600, 6: 300}  # code -> point count
Z_MIN, Z_MAX = 100.25, 199.75


def ok(result: dict[str, Any]) -> Any:
    assert result["is_error"] is False, result
    return result["data"]


def codes(result: dict[str, Any]) -> dict[str, str]:
    return {w["code"]: w["severity"] for w in result["warnings"]}


# ----------------------------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------------------------


def write_las(path: Path) -> None:
    """A LAS 1.2 file, point format 0, no CRS: 1,000 points with CLASSES and Z_MIN..Z_MAX."""
    pts = []
    i = 0
    for code, n in CLASSES.items():
        for _ in range(n):
            x, y = 500000 + (i % 40) * 2.0, 4000000 + (i // 40) * 2.0
            z = Z_MIN + (Z_MAX - Z_MIN) * (i % 100) / 99
            pts.append((x, y, z, code))
            i += 1
    scale, off = 0.01, (500000.0, 4000000.0, 0.0)
    xs, ys, zs = [p[0] for p in pts], [p[1] for p in pts], [p[2] for p in pts]
    header = struct.pack(
        "<4sHH16sBB32s32sHHHIIBHI5I3d3d6d",
        b"LASF",
        0,
        0,
        b"\0" * 16,
        1,
        2,
        b"mcp-for-qgis".ljust(32, b"\0"),
        b"test".ljust(32, b"\0"),
        1,
        2026,
        227,
        227,
        0,
        0,
        20,
        len(pts),
        len(pts),
        0,
        0,
        0,
        0,
        scale,
        scale,
        scale,
        *off,
        max(xs),
        min(xs),
        max(ys),
        min(ys),
        max(zs),
        min(zs),
    )
    assert len(header) == 227
    body = b"".join(
        struct.pack(
            "<iiiHBBbBH",
            round((x - off[0]) / scale),
            round((y - off[1]) / scale),
            round((z - off[2]) / scale),
            100,
            0b00001001,
            c,
            0,
            0,
            1,
        )
        for x, y, z, c in pts
    )
    path.write_bytes(header + body)


MESH_2DM = """MESH2D
ND 1 1000.0 2000.0 10.0
ND 2 1100.0 2000.0 11.0
ND 3 1200.0 2000.0 12.0
ND 4 1000.0 2100.0 13.0
ND 5 1100.0 2100.0 14.0
ND 6 1200.0 2100.0 15.0
E4Q 1 1 2 5 4 1
E3T 2 2 3 6 1
E3T 3 2 6 5 1
"""
# Depth at t = 0 h (third face dry/inactive) and t = 1.5 h (all wet), values per vertex.
DEPTH_DAT = """DATASET
OBJTYPE "mesh2d"
BEGSCL
ND 6
NC 3
NAME "Depth"
TS 1 0.0
1
1
0
0.0
0.0
0.0
0.0
0.0
0.0
TS 1 1.5
1
1
1
1.0
2.0
3.0
4.0
5.0
6.0
ENDDS
"""
DRY_FACE_CENTROID = [1133.3333, 2066.6667]  # face (2, 6, 5)


@pytest.fixture
def mesh_files(tmp_path: Path) -> tuple[str, str]:
    (tmp_path / "m.2dm").write_text(MESH_2DM)
    (tmp_path / "depth.dat").write_text(DEPTH_DAT)
    return str(tmp_path / "m.2dm"), str(tmp_path / "depth.dat")


def _needs_pdal() -> None:
    from qgis.core import QgsProviderRegistry

    if "pdal" not in QgsProviderRegistry.instance().providerList():
        pytest.skip("QGIS built without the PDAL provider")


# ----------------------------------------------------------------------------------------
# Point clouds
# ----------------------------------------------------------------------------------------


def test_point_cloud_index_statistics_and_crs(registry: Any, project: Any, tmp_path: Path) -> None:
    _needs_pdal()
    las = tmp_path / "pts.las"
    write_las(las)
    res = registry.call("layers.add", {"source": str(las)})
    data = ok(res)
    pc = data["point_cloud"]
    assert data["kind"] == "point_cloud" and pc["point_count"] == 1000
    assert pc["index"] == "indexed" and pc["index_file"] == str(tmp_path / "pts.copc.laz")
    assert Path(pc["index_file"]).exists() and codes(res)["index_written"] == "info"
    assert pc["statistics"] == "calculated" and pc["statistics_points"] == 1000
    assert pc["z_min"] == pytest.approx(Z_MIN) and pc["z_max"] == pytest.approx(Z_MAX)
    assert {c["code"]: c["count"] for c in pc["classes"]} == CLASSES
    assert {c["code"]: c["name"] for c in pc["classes"]}[6] == "building"
    assert codes(res)["missing_crs"] == "critical"  # LAS 1.2 without GeoKeys

    again = registry.call("layers.add", {"source": str(las), "crs": "EPSG:32644", "name": "b"})
    data = ok(again)
    assert data["crs"]["authid"] == "EPSG:32644" and "index_written" not in codes(again)
    assert codes(again)["z_units_assumed"] == "info" and data["point_cloud"]["z_units"] == "meters"


def test_point_cloud_read_only_folder(registry: Any, project: Any, tmp_path: Path) -> None:
    _needs_pdal()
    ro = tmp_path / "ro"
    ro.mkdir()
    write_las(ro / "pts.las")
    ro.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        if os.access(ro, os.W_OK):
            pytest.skip("running as root: folders are always writable")
        idx = tmp_path / "idx"
        res = registry.call("layers.add", {"source": str(ro / "pts.las"), "index_dir": str(idx)})
        pc = ok(res)["point_cloud"]
        assert pc["index"] == "indexed" and pc["index_file"].startswith(str(idx))
        assert codes(res)["index_elsewhere"] == "info"
        assert sorted(p.name for p in ro.iterdir()) == ["pts.las"]  # nothing written there
    finally:
        ro.chmod(stat.S_IRWXU)


# ----------------------------------------------------------------------------------------
# Meshes
# ----------------------------------------------------------------------------------------


def test_mesh_add_datasets_and_info(
    registry: Any, project: Any, mesh_files: tuple[str, str], tmp_path: Path
) -> None:
    mesh, dat = mesh_files
    res = registry.call("layers.add", {"source": mesh, "datasets": [dat], "crs": "EPSG:32644"})
    data = ok(res)
    m = data["mesh"]
    assert data["kind"] == "mesh" and data["crs"]["authid"] == "EPSG:32644"
    assert (m["vertex_count"], m["face_count"]) == (6, 3)
    depth = m["datasets"][1]
    assert (depth["name"], depth["location"], depth["steps"]) == ("Depth", "vertices", 2)
    assert (depth["first_time_h"], depth["last_time_h"], depth["maximum"]) == (0.0, 1.5, 6.0)
    assert m["shown_scalar"] == "Bed Elevation"
    c = codes(res)
    assert c["mesh_shows_first_group"] == "info" and c["relative_times"] == "info"

    bad = registry.call("layers.add", {"source": mesh, "datasets": [mesh], "name": "x"})
    assert bad["error"]["code"] == "dataset_failed"
    missing = registry.call("layers.add", {"source": mesh, "datasets": [str(tmp_path / "no.dat")]})
    assert missing["is_error"]
    wrong = registry.call("layers.add", {"source": mesh, "kind": "raster", "datasets": [dat]})
    assert wrong["error"]["code"] == "invalid_arguments"


def test_mesh_sample(registry: Any, project: Any, mesh_files: tuple[str, str]) -> None:
    mesh, dat = mesh_files
    ok(registry.call("layers.add", {"source": mesh, "datasets": [dat], "crs": "EPSG:32644"}))
    res = registry.call(
        "mesh.sample",
        {
            "layer": "m",
            "dataset": "depth",
            "all_times": True,
            "points": [DRY_FACE_CENTROID, [1050, 2050], [9000, 9000]],
        },
    )
    dry, quad, out = ok(res)["points"]
    assert dry["values"][0]["value"] is None and "inactive" in dry["values"][0]["reason"]
    assert dry["values"][1]["value"] == pytest.approx((2 + 6 + 5) / 3, abs=1e-3)
    assert quad["values"][1]["value"] == pytest.approx(3.0)  # centre of the quad 1, 2, 5, 4
    assert all(v["reason"] == "outside the mesh" for v in out["values"])
    c = codes(res)
    assert c["outside_mesh"] == "warning" and c["inactive_faces"] == "info"

    between = registry.call(
        "mesh.sample", {"layer": "m", "dataset": "Depth", "time": 1.2, "points": [[1050, 2050]]}
    )
    assert ok(between)["points"][0]["values"][0]["time_h"] == 0.0
    assert codes(between)["time_step_used"] == "warning"

    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsPointXY,
        QgsProject,
    )

    lonlat = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:32644"),
        QgsCoordinateReferenceSystem("EPSG:4326"),
        QgsProject.instance(),
    ).transform(QgsPointXY(1050, 2050))
    geo = registry.call(
        "mesh.sample",
        {
            "layer": "m",
            "dataset": "Bed Elevation",
            "points": [[lonlat.x(), lonlat.y()]],
            "crs": "EPSG:4326",
        },
    )
    assert ok(geo)["points"][0]["values"][0]["value"] == pytest.approx(12.0, abs=1e-3)
    unknown = registry.call(
        "mesh.sample", {"layer": "m", "dataset": "Velocity", "points": [[0, 0]]}
    )
    assert unknown["error"]["code"] == "not_found" and "Depth" in unknown["error"]["hint"]


def test_mesh_show_changes_what_renders(
    registry: Any, project: Any, mesh_files: tuple[str, str], tmp_path: Path
) -> None:
    from qgis.PyQt.QtGui import QImage

    mesh, dat = mesh_files
    ok(registry.call("layers.add", {"source": mesh, "datasets": [dat], "crs": "EPSG:32644"}))

    def colours(step: float) -> list[str]:
        shown = ok(
            registry.call(
                "mesh.show",
                {"layer": "m", "dataset": "Depth", "time": step, "minimum": 0, "maximum": 6},
            )
        )
        assert shown["scalar"] == "Depth" and shown["time_h"] == step
        out = tmp_path / f"r{step}.png"
        ok(
            registry.call(
                "map.render",
                {"layers": ["m"], "width": 120, "height": 60, "path": str(out), "overwrite": True},
            )
        )
        img = QImage(str(out))
        return [img.pixelColor(img.width() * k // 8, img.height() // 2).name() for k in (1, 7)]

    dry, wet = colours(0.0), colours(1.5)
    assert dry[0] == dry[1]  # depth 0 everywhere at t = 0
    assert wet[0] != wet[1] and wet != dry  # 1-6 m gradient at t = 1.5
    assert colours(0.0) == dry  # third reload: QGIS 3.40 attached result files twice
    info = ok(registry.call("layers.info", {"layer": "m"}))
    assert info["mesh"]["shown_scalar"] == "Depth"
    assert [g["name"] for g in info["mesh"]["datasets"]] == ["Bed Elevation", "Depth"]

    from qgis.core import QgsProject

    proj = QgsProject.instance()
    assert proj.write(str(tmp_path / "p.qgz"))
    proj.clear()
    assert proj.read(str(tmp_path / "p.qgz"))
    info = ok(registry.call("layers.info", {"layer": "m"}))
    assert [g["name"] for g in info["mesh"]["datasets"]] == ["Bed Elevation", "Depth"]
    assert info["mesh"]["shown_scalar"] == "Depth"  # saved with the project


# ----------------------------------------------------------------------------------------
# Virtual layers
# ----------------------------------------------------------------------------------------


@pytest.fixture
def towns_zones(project: Any) -> Any:
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

    pts = QgsVectorLayer(
        "Point?crs=EPSG:4326&field=id:integer&field=name:string", "towns 4326", "memory"
    )
    feats = []
    for i, (lon, lat) in enumerate([(79.0, 30.5), (79.05, 30.52), (80.5, 31.0)]):
        f = QgsFeature(pts.fields())
        f.setAttributes([i + 10, f"t{i}"])
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(lon, lat)))
        feats.append(f)
    pts.dataProvider().addFeatures(feats)
    zones = QgsVectorLayer("Polygon?crs=EPSG:32644&field=zid:integer", "zones utm", "memory")
    z = QgsFeature(zones.fields())
    z.setAttributes([1])
    z.setGeometry(
        QgsGeometry.fromWkt(
            "POLYGON((290000 3370000,310000 3370000,310000 3390000,290000 3390000,290000 3370000))"
        )
    )
    zones.dataProvider().addFeatures([z])
    project.addMapLayers([pts, zones])
    return pts


def test_virtual_mixed_crs_and_units(registry: Any, towns_zones: Any) -> None:
    join = 'SELECT t.name, z.zid FROM "towns 4326" t JOIN "zones utm" z ON ST_Intersects({}, z.geometry)'  # noqa: E501
    bad = registry.call("layers.add_virtual", {"sql": join.format("t.geometry")})
    assert ok(bad)["feature_count"] == 0 and bad["complete"] is False
    assert codes(bad)["mixed_crs"] == "critical" and codes(bad)["empty_result"] == "warning"
    good = registry.call(
        "layers.add_virtual", {"sql": join.format("ST_Transform(t.geometry, 32644)"), "name": "ok"}
    )
    assert ok(good)["feature_count"] == 1 and codes(good)["mixed_crs"] == "warning"

    deg = registry.call(
        "layers.add_virtual",
        {"sql": 'SELECT id, ST_Area(ST_Buffer(geometry, 0.01)) AS a FROM "towns 4326"'},
    )
    assert codes(deg)["degrees_in_sql"] == "critical" and deg["complete"] is False
    null = registry.call(
        "layers.add_virtual",
        {"sql": 'SELECT id, ST_Area(ST_Buffer(geometry, 0.01), 1) AS a FROM "towns 4326"'},
    )
    assert codes(null)["null_column"] == "warning"
    metric = registry.call(
        "layers.add_virtual",
        {
            "sql": "SELECT id, ST_Area(ST_Buffer(ST_Transform(geometry, 32644), 100)) AS m2, "
            "geometry "
            'FROM "towns 4326"',
            "uid": "id",
            "name": "buffers",
        },
    )
    data = ok(metric)
    assert "degrees_in_sql" not in codes(metric) and data["geometry_type"] == "Point"

    from qgis.core import QgsProject

    layer = QgsProject.instance().mapLayersByName("buffers")[0]
    rows = {f.id(): f["m2"] for f in layer.getFeatures()}
    assert sorted(rows) == [10, 11, 12]  # uid keeps the source ids
    assert all(v == pytest.approx(31393, rel=0.01) for v in rows.values())  # pi r^2, 64 segs


def test_virtual_errors_and_sources(registry: Any, towns_zones: Any) -> None:
    syntax = registry.call("layers.add_virtual", {"sql": 'SELECT id FROM "towns 4326" WHERE'})
    assert syntax["error"]["code"] == "sql_error" and "incomplete" in syntax["error"]["message"]
    missing = registry.call("layers.add_virtual", {"sql": 'SELECT * FROM "rivers"'})
    assert missing["error"]["code"] == "not_found" and "towns 4326" in missing["error"]["hint"]
    write = registry.call("layers.add_virtual", {"sql": 'DELETE FROM "towns 4326"'})
    assert write["error"]["code"] == "invalid_arguments"
    cte = registry.call(
        "layers.add_virtual",
        {
            "sql": 'WITH far AS (SELECT * FROM "towns 4326" WHERE id > 10) '
            "SELECT id, geometry FROM far",
            "uid": "id",
            "name": "far",
        },
    )
    assert ok(cte)["feature_count"] == 2 and "no_uid" not in codes(cte)
    towns_zones.setName("renamed towns")
    info = ok(registry.call("layers.info", {"layer": "far"}))
    assert info["feature_count"] == 2 and info["virtual"]["sources"] == {
        "towns 4326": "renamed towns"
    }


# ----------------------------------------------------------------------------------------
# Live
# ----------------------------------------------------------------------------------------

LIVE = pytest.mark.skipif(
    not os.environ.get("MCP_FOR_QGIS_NETWORK_TESTS"), reason="needs MCP_FOR_QGIS_NETWORK_TESTS=1"
)


@pytest.mark.network
@LIVE
def test_remote_copc_statistics_are_sampled_live(registry: Any, project: Any) -> None:
    res = registry.call(
        "layers.add",
        {"source": "https://s3.amazonaws.com/hobu-lidar/autzen-classified.copc.laz", "wait_s": 90},
    )
    pc = ok(res)["point_cloud"]
    assert pc["point_count"] == 10653336 and pc["index_file"] is None
    assert (
        pc["statistics_points"] < pc["point_count"]
        and codes(res)["statistics_sampled"] == "warning"
    )


def test_mesh_iso_times_are_utc() -> None:
    """Audit 2026-12-12: "…Z" was parsed as local time, so IST picked a step 5.5 h early."""
    from mcp_for_qgis_host.layerkinds import parse_time

    noon = 1577880000000  # 2020-01-01T12:00:00Z in milliseconds
    for text in (
        "2020-01-01T12:00:00Z",
        "2020-01-01T12:00:00",
        "2020-01-01 12:00:00",
        "2020-01-01T12:00:00+00:00",
        "2020-01-01T17:30:00+05:30",
    ):
        assert parse_time(text).toMSecsSinceEpoch() == noon, text
    assert parse_time("2020-01-01").toMSecsSinceEpoch() == noon - 12 * 3_600_000
    assert not parse_time("yesterday").isValid()
