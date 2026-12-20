# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Layout polish (fitted frame, scale bar off the data, raster legend), atlas, bookmarks,
map themes and 3D views. Checked against independent numbers: the extent's shape, the
outlet's page position, the renderer's stretch, each feature's box, pixel colours.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

#: A tall basin in UTM 44N: 1.8 km wide, 3.6 km high.
X0, Y0, PX, COLS, ROWS = 300_000.0, 3_400_000.0, 30.0, 60, 120


def ok(result: dict[str, Any]) -> dict[str, Any]:
    if result["is_error"]:  # shown in full by pytest (the assertion message is cut)
        print(result["error"].get("message"))
        for key, value in (result["error"].get("details") or {}).items():
            print(f"--- {key}:\n{value}")
    assert result["is_error"] is False, result
    return result


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result["warnings"]}


def err(result: dict[str, Any]) -> str:
    assert result["is_error"] is True, result
    return str(result["error"]["code"])


def memory(
    name: str,
    geometry: str,
    features: list[tuple[str | None, dict[str, Any]]],
    *,
    crs: str = "EPSG:32644",
    fields: tuple[str, ...] = (),
) -> Any:
    """A memory layer in the project: features are (WKT or None, attributes)."""
    from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer

    uri = f"{geometry}?crs={crs}" + "".join(f"&field={f}:string" for f in fields)
    layer = QgsVectorLayer(uri, name, "memory")
    feats = []
    for wkt, attrs in features:
        feat = QgsFeature(layer.fields())
        feat.setAttributes([attrs.get(f) for f in fields])
        if wkt:
            feat.setGeometry(QgsGeometry.fromWkt(wkt))
        feats.append(feat)
    assert layer.dataProvider().addFeatures(feats)[0]
    layer.updateExtents()
    QgsProject.instance().addMapLayer(layer)
    return layer


def layout_item(layout: str, item: str) -> Any:
    from qgis.core import QgsProject

    return QgsProject.instance().layoutManager().layoutByName(layout).itemById(item)


@pytest.fixture
def basin(registry: Any, project: Any, tmp_path: Path) -> Any:
    """A DEM masked to an elliptic basin (nodata outside, unit "m") and its outlet point."""
    import numpy as np
    from osgeo import gdal, osr

    yy, xx = np.mgrid[0:ROWS, 0:COLS]
    inside = ((xx - COLS / 2) / (COLS / 2)) ** 2 + ((yy - ROWS / 2) / (ROWS / 2)) ** 2 <= 1
    z = 900.0 + 6.0 * (ROWS - yy) + 0.5 * xx  # rises to the north
    z[~inside] = -9999
    path = tmp_path / "dem.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(path), COLS, ROWS, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((X0, PX, 0, Y0, 0, -PX))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(-9999)
    band.SetUnitType("m")
    band.WriteArray(z.astype("float32"))
    ds = None
    ok(registry.call("project.set_crs", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(path), "name": "dem"}))
    # the outlet at the basin's south-west rim, where benchmark 01's scale bar sat
    memory("outlet", "Point", [(f"POINT({X0 + 330} {Y0 - ROWS * PX + 420})", {})])
    return registry


def frame_mm(layout: str) -> tuple[float, float, float, float]:
    item = layout_item(layout, "map")
    pos, size = item.positionWithUnits(), item.sizeWithUnits()
    return pos.x(), pos.y(), size.width(), size.height()


def page_xy(layout: str, x: float, y: float) -> tuple[float, float]:
    """Page position (mm) of a map coordinate."""
    fx, fy, fw, fh = frame_mm(layout)
    ext = layout_item(layout, "map").extent()
    return (
        fx + (x - ext.xMinimum()) / ext.width() * fw,
        fy + (ext.yMaximum() - y) / ext.height() * fh,
    )


def box_of(layout: str, item_id: str) -> tuple[float, float, float, float]:
    item = layout_item(layout, item_id)
    pos, size = item.positionWithUnits(), item.sizeWithUnits()
    return pos.x(), pos.y(), size.width(), size.height()


def overlaps(a: tuple[float, ...], b: tuple[float, ...]) -> bool:
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


# ------------------------------------------------------------------------- layout polish


def test_frame_takes_the_extent_shape(basin: Any) -> None:
    """M1: a tall basin on a landscape page shows no blank strips of unrequested area."""
    ok(
        basin.call(
            "layout.create_map",
            {"name": "fit", "layers": ["outlet", "dem"], "extent": "dem", "title": "Basin"},
        )
    )
    fx, _, fw, fh = frame_mm("fit")
    pad = max(COLS, ROWS) * PX * 0.05  # FRAME_PAD around the layer
    want_w, want_h = COLS * PX + 2 * pad, ROWS * PX + 2 * pad
    assert fw / fh == pytest.approx(want_w / want_h, rel=1e-3)
    ext = layout_item("fit", "map").extent()
    assert ext.width() == pytest.approx(want_w, rel=1e-3)  # exactly the asked extent
    assert ext.height() == pytest.approx(want_h, rel=1e-3)
    legend = box_of("fit", "legend")
    assert 0 < legend[0] - (fx + fw) <= 5  # the legend sits next to the narrow map
    # the old behaviour, on request: the frame fills the space and shows extra area
    ok(
        basin.call(
            "layout.create_map",
            {"name": "fill", "layers": ["outlet", "dem"], "extent": "dem", "fit_frame": False},
        )
    )
    assert layout_item("fill", "map").extent().width() > 1.5 * want_w


def test_scalebar_and_arrow_avoid_the_data(basin: Any) -> None:
    """M4: the scale bar never sits on the data when the page has room for it elsewhere."""
    ok(
        basin.call(
            "layout.create_map",
            {"name": "m4", "layers": ["outlet", "dem"], "extent": "dem", "legend": False},
        )
    )
    fx, fy, fw, fh = frame_mm("m4")
    frame = (fx, fy, fw, fh)
    bar, arrow = box_of("m4", "scalebar"), box_of("m4", "north_arrow")
    assert not overlaps(bar, frame) and not overlaps(arrow, frame)  # beside the narrow map
    assert bar[1] + bar[3] == pytest.approx(fy + fh, abs=0.5)  # level with the map's foot
    assert not overlaps(bar, arrow)
    # wide extent on a portrait page: room under the map
    ok(
        basin.call(
            "layout.create_map",
            {
                "name": "under",
                "layers": ["dem"],
                "legend": False,
                "orientation": "portrait",
                "extent": {"xmin": X0, "ymin": Y0 - 1200, "xmax": X0 + 1800, "ymax": Y0},
            },
        )
    )
    fx, fy, fw, fh = frame_mm("under")
    assert box_of("under", "scalebar")[1] >= fy + fh
    # no room outside (the frame fills the page) and data over the whole left half: the bar
    # takes the empty bottom-right corner, the arrow the empty top-right one
    memory(
        "landuse",
        "Polygon",
        [
            (
                f"POLYGON(({X0 - 5000} {Y0 - 9000},{X0 + 900} {Y0 - 9000},"
                f"{X0 + 900} {Y0 + 5000},{X0 - 5000} {Y0 + 5000},"
                f"{X0 - 5000} {Y0 - 9000}))",
                {},
            )
        ],
    )
    res = ok(
        basin.call(
            "layout.create_map",
            {
                "name": "full",
                "fit_frame": False,
                "legend": False,
                "extent": "dem",
                "layers": ["outlet", "dem", "landuse"],
            },
        )
    )
    assert not codes(res) & {"scalebar_over_data", "north_arrow_over_data"}
    fx, fy, fw, fh = frame_mm("full")
    bar, arrow = box_of("full", "scalebar"), box_of("full", "north_arrow")
    assert bar[0] > fx + fw / 2 and bar[1] > fy + fh / 2  # bottom-right
    assert arrow[0] > fx + fw / 2 and arrow[1] < fy + fh / 2  # top-right
    ox, oy = page_xy("full", X0 + 330, Y0 - ROWS * PX + 420)
    assert not overlaps(bar, (ox - 1.5, oy - 1.5, 3.0, 3.0))


def test_raster_legend_reads_like_a_map_legend(basin: Any) -> None:
    """M3: no "Band 1 (Gray)"; rounded ends with units, clipped ends marked."""
    from qgis.core import QgsColorRampLegendNode, QgsMapLayerLegendUtils, QgsProject

    dem = QgsProject.instance().mapLayersByName("dem")[0]
    ce = dem.renderer().contrastEnhancement()
    ce.setMinimumValue(1000.4)  # a stretch inside the data range (918 to 1625 m)
    ce.setMaximumValue(1499.6)
    ok(basin.call("layout.create_map", {"name": "leg", "layers": ["outlet", "dem"]}))
    legend = layout_item("leg", "legend")
    node = next(n for n in legend.model().rootGroup().findLayers() if n.name() == "dem")
    nodes = legend.model().layerLegendNodes(node)
    assert len(nodes) == 1 and isinstance(nodes[0], QgsColorRampLegendNode)
    order = QgsMapLayerLegendUtils.legendNodeOrder(node)
    settings = QgsMapLayerLegendUtils.legendNodeColorRampSettings(node, order[0])
    # the data runs past both ends of the cut, so both ends are marked
    assert settings.minimumLabel() == "≤ 1,000 m"
    assert settings.maximumLabel() == "≥ 1,500 m"
    assert node.customProperty("legend/title-label") == "dem (m)"  # unit from the file
    # the layer itself is untouched: same name, no labels written into its style
    assert dem.name() == "dem" and dem.renderer().legendSettings().minimumLabel() == ""
    # a full min-max stretch has nothing clipped; legend_units overrides the file's unit
    ce.setMinimumValue(dem.dataProvider().bandStatistics(1).minimumValue)
    ce.setMaximumValue(dem.dataProvider().bandStatistics(1).maximumValue)
    res = ok(
        basin.call(
            "layout.create_map",
            {"name": "leg2", "layers": ["dem"], "legend_units": {"dem": "m a.s.l.", "nope": "x"}},
        )
    )
    assert "legend_units_unused" in codes(res)
    legend = layout_item("leg2", "legend")
    node = legend.model().rootGroup().findLayers()[0]
    order = QgsMapLayerLegendUtils.legendNodeOrder(node)
    settings = QgsMapLayerLegendUtils.legendNodeColorRampSettings(node, order[0])
    assert settings.minimumLabel() == f"{ce.minimumValue():,.0f} m a.s.l."
    assert settings.maximumLabel() == f"{ce.maximumValue():,.0f} m a.s.l."


# ------------------------------------------------------------------------------- atlas


@pytest.fixture
def districts(registry: Any, project: Any) -> Any:
    ok(registry.call("project.set_crs", {"crs": "EPSG:32644"}))
    sq = "POLYGON(({0} {1},{2} {1},{2} {3},{0} {3},{0} {1}))".format
    memory(
        "districts",
        "Polygon",
        [
            (sq(300000, 3400000, 310000, 3410000), {"name": "Alpha", "grp": "A"}),
            (sq(320000, 3400000, 322000, 3404000), {"name": "Beta", "grp": "A"}),
            (sq(305000, 3420000, 315000, 3425000), {"name": "Gamma/Delta", "grp": "B"}),
            (None, {"name": "Nowhere", "grp": "B"}),
        ],
        fields=("name", "grp"),
    )
    return registry


def test_atlas_pages_follow_their_features(districts: Any, tmp_path: Path) -> None:
    from qgis.core import QgsProject, QgsRectangle

    res = ok(
        districts.call(
            "layout.create_atlas",
            {"name": "atlas", "coverage": "districts", "sort_by": '"name"', "credits": "Test"},
        )
    )
    data = res["data"]
    assert data["pages"] == 3 and data["skipped_no_geometry"] == 1
    assert data["page_names"] == ["Alpha", "Beta", "Gamma/Delta"]
    assert "atlas_features_skipped" in codes(res)
    boxes = {
        "Alpha": QgsRectangle(300000, 3400000, 310000, 3410000),
        "Beta": QgsRectangle(320000, 3400000, 322000, 3404000),
        "Gamma/Delta": QgsRectangle(305000, 3420000, 315000, 3425000),
    }
    lay = QgsProject.instance().layoutManager().layoutByName("atlas")
    atlas, map_item = lay.atlas(), lay.itemById("map")
    title = lay.itemById("title")
    atlas.beginRender()
    try:
        for i in range(atlas.count()):
            atlas.seekTo(i)
            name = atlas.nameForPage(i)
            ext, feature = map_item.extent(), boxes[name]
            assert ext.contains(feature)  # the whole feature, plus the 10 % margin
            assert (
                ext.width() >= feature.width() * 1.2 - 1
                or ext.height() >= feature.height() * 1.2 - 1
            )
            assert ext.width() < feature.width() * 3 + 2 * feature.height() * 3  # zoomed in
            assert title.currentText() == name
    finally:
        atlas.endRender()

    out = tmp_path / "pages"
    exp = ok(
        districts.call("layout.export_atlas", {"layout": "atlas", "path": str(out), "dpi": 72})
    )
    files = sorted(p.name for p in out.iterdir())
    assert files == ["001_Alpha.png", "002_Beta.png", "003_Gamma_Delta.png"]  # no path split
    assert exp["data"]["files"] == 3 and exp["images"]
    scales = [p["scale"] for p in exp["data"]["page_list"]]
    assert scales[1] < scales[0]  # Beta is smaller, so drawn at a larger scale
    again = districts.call("layout.export_atlas", {"layout": "atlas", "path": str(out)})
    assert err(again) == "already_exists"

    pdf = tmp_path / "atlas.pdf"
    ok(
        districts.call(
            "layout.export_atlas",
            {"layout": "atlas", "path": str(pdf), "dpi": 72, "preview": False},
        )
    )
    assert len(re.findall(rb"/Type\s*/Page[^s]", pdf.read_bytes())) == 3
    single = ok(
        districts.call(
            "layout.export",
            {"layout": "atlas", "path": str(tmp_path / "one.png"), "dpi": 72, "preview": False},
        )
    )
    assert "atlas_layout" in codes(single)


def test_atlas_refuses_what_would_go_wrong(districts: Any, tmp_path: Path) -> None:
    call = districts.call
    assert (
        err(
            call(
                "layout.create_atlas",
                {"name": "x", "coverage": "districts", "filter": '"nope" = 1'},
            )
        )
        == "invalid_expression"
    )
    assert (
        err(
            call(
                "layout.create_atlas",
                {"name": "x", "coverage": "districts", "filter": "\"grp\" = 'Z'"},
            )
        )
        == "invalid_arguments"
    )
    memory("sites", "Point", [("POINT(301000 3401000)", {}), ("POINT(321000 3402000)", {})])
    assert err(call("layout.create_atlas", {"name": "x", "coverage": "sites"})) == (
        "invalid_arguments"
    )
    res = ok(call("layout.create_atlas", {"name": "pts", "coverage": "sites", "scale": 25000}))
    assert res["data"]["scaling"] == "fixed" and res["data"]["pages"] == 2
    from qgis.core import QgsPointXY, QgsProject

    lay = QgsProject.instance().layoutManager().layoutByName("pts")
    atlas, map_item = lay.atlas(), lay.itemById("map")
    atlas.beginRender()
    try:
        for i, (x, y) in enumerate(((301000, 3401000), (321000, 3402000))):
            atlas.seekTo(i)
            assert map_item.scale() == pytest.approx(25000, rel=1e-6)
            centre = map_item.extent().center()
            assert centre.distance(QgsPointXY(x, y)) < 1  # centred on its point
    finally:
        atlas.endRender()
    assert err(
        call("layout.export_atlas", {"layout": "nope", "path": str(tmp_path / "x.pdf")})
    ) == ("not_found")


def test_atlas_folder_export_obeys_the_write_policy(
    districts: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit: one file per page went to any folder, unchecked and missing from the changes log."""
    from mcp_for_qgis_host import policy

    ok(districts.call("layout.create_atlas", {"name": "atlas", "coverage": "districts"}))
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))  # tmp_path is under /tmp
    before = policy.current()
    policy.set_current(policy.HostPolicy(write_roots=(str(allowed),)))
    try:
        outside = tmp_path / "outside"
        args = {"layout": "atlas", "dpi": 72, "preview": False}
        refused = districts.call("layout.export_atlas", {**args, "path": str(outside)})
        assert err(refused) == "path_not_allowed"
        assert not outside.exists()  # refused before anything was made
        out = allowed / "pages"
        res = ok(districts.call("layout.export_atlas", {**args, "path": str(out)}))
    finally:
        policy.set_current(before)
    files = sorted(str(p) for p in out.iterdir())
    assert len(files) == 3
    assert {f"created {f}" for f in files} <= set(res["change"]["changes"])


def test_atlas_filter_may_end_in_a_comment(districts: Any) -> None:
    """Audit: a trailing ``--`` comment swallowed the rest of the atlas filter: no pages."""
    res = ok(
        districts.call(
            "layout.create_atlas",
            {"name": "a", "coverage": "districts", "filter": "\"grp\" = 'A' -- only group A"},
        )
    )
    assert res["data"]["pages"] == 2 and res["data"]["page_names"] == ["Alpha", "Beta"]


# ------------------------------------------------------------------ scale bar, north arrow


def ground_km(lon0: float, lat0: float, lon1: float, lat1: float) -> float:
    """Distance between two nearby points on WGS 84, from its radii of curvature (km)."""
    import math

    a, e2 = 6378137.0, 0.00669437999014
    phi = math.radians((lat0 + lat1) / 2)
    w = math.sqrt(1 - e2 * math.sin(phi) ** 2)
    east = a / w * math.cos(phi) * math.radians(lon1 - lon0)  # along the parallel
    north = a * (1 - e2) / w**3 * math.radians(lat1 - lat0)  # along the meridian
    return math.hypot(east, north) / 1000


def bar_mm_per_km(layout: str) -> float:
    """Millimetres of scale bar per kilometre it is labelled with."""
    bar = layout_item(layout, "scalebar")
    unit_km = {"km": 1.0, "m": 0.001}[bar.unitLabel()]
    labelled_km = bar.unitsPerSegment() / bar.mapUnitsPerScaleBarUnit() * unit_km
    # QGIS does not tell a segment's length: one more segment widens the bar by exactly that
    count = bar.numberOfSegments()
    bar.setNumberOfSegments(count + 1)
    wide = bar.sizeWithUnits().width()
    bar.setNumberOfSegments(count)
    return float((wide - bar.sizeWithUnits().width()) / labelled_km)


def map_mm_per_km(layout: str) -> float:
    """Millimetres of page per ground kilometre along the middle of the map."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsPointXY,
        QgsProject,
    )

    item = layout_item(layout, "map")
    ext = item.extent()
    to_wgs = QgsCoordinateTransform(
        item.crs(), QgsCoordinateReferenceSystem("EPSG:4326"), QgsProject.instance()
    )
    steps = 64  # short pieces: the formula is for nearby points
    xs = [ext.xMinimum() + ext.width() * i / steps for i in range(steps + 1)]
    pts = [to_wgs.transform(QgsPointXY(x, ext.center().y())) for x in xs]
    km = sum(ground_km(p.x(), p.y(), q.x(), q.y()) for p, q in itertools.pairwise(pts))
    return float(item.sizeWithUnits().width() / km)


NORTH = "POLYGON((10 60, 12 60, 12 61, 10 61, 10 60))"  # southern Norway, about 60.5 N


@pytest.mark.parametrize("ellipsoid", ["NONE", "EPSG:7030"])
def test_scale_bar_in_degrees_is_true_far_from_the_equator(
    registry: Any, project: Any, ellipsoid: str
) -> None:
    """Audit: at 60.5 N the bar was 48.8 mm where 83.6 mm was right (no project ellipsoid)."""
    ok(registry.call("project.set_crs", {"crs": "EPSG:4326"}))
    project.setEllipsoid(ellipsoid)
    memory("area", "Polygon", [(NORTH, {})], crs="EPSG:4326")
    res = ok(registry.call("layout.create_map", {"name": "north", "grid": True}))
    assert bar_mm_per_km("north") == pytest.approx(map_mm_per_km("north"), rel=0.005)
    assert "scalebar_geographic" in codes(res)


def test_scale_bar_in_web_mercator_shows_ground_distance(registry: Any, project: Any) -> None:
    """Audit: Web Mercator stretches distances by 1/cos(latitude): 2 times at 60 N."""
    ok(registry.call("project.set_crs", {"crs": "EPSG:3857"}))
    for name, ellipsoid in (("plain", "NONE"), ("ell", "EPSG:7030")):
        project.setEllipsoid(ellipsoid)
        if not project.mapLayersByName("area"):
            memory("area", "Polygon", [(NORTH, {})], crs="EPSG:4326")
        res = ok(registry.call("layout.create_map", {"name": name}))
        assert bar_mm_per_km(name) == pytest.approx(map_mm_per_km(name), rel=0.005), name
        warning = next(w for w in res["warnings"] if w["code"] == "scalebar_projection_scale")
        assert warning["severity"] == "warning"
        assert warning["details"]["stretch"] == pytest.approx(2.03, abs=0.05)
    # UTM is true to scale: no such warning, and the bar is still right
    ok(registry.call("project.set_crs", {"crs": "EPSG:32632"}))
    res = ok(registry.call("layout.create_map", {"name": "utm"}))
    assert not codes(res) & {"scalebar_projection_scale", "scalebar_geographic"}
    assert bar_mm_per_km("utm") == pytest.approx(map_mm_per_km("utm"), rel=0.005)


def test_atlas_scale_bar_is_measured_on_the_ground_on_every_page(
    registry: Any, project: Any
) -> None:
    """Audit: without a project ellipsoid every atlas page had a wrong scale bar."""
    ok(registry.call("project.set_crs", {"crs": "EPSG:4326"}))
    south = "POLYGON((10 0, 11 0, 11 1, 10 1, 10 0))"
    layer = memory("area", "Polygon", [(NORTH, {"name": "N"}), (south, {"name": "S"})],
                   crs="EPSG:4326", fields=("name",))  # fmt: skip
    project.setEllipsoid("NONE")
    res = ok(registry.call("layout.create_atlas", {"name": "pages", "coverage": "area"}))
    assert "scalebar_wrong" not in codes(res)
    warning = next(w for w in res["warnings"] if w["code"] == "project_ellipsoid_set")
    assert warning["severity"] == "warning"
    assert project.ellipsoid() == "EPSG:7030"
    layout = project.layoutManager().layoutByName("pages")
    atlas = layout.atlas()
    assert atlas.beginRender() and atlas.updateFeatures() == 2
    seen = {}
    for page in range(2):
        assert atlas.seekTo(page)
        seen[atlas.nameForPage(page)] = (bar_mm_per_km("pages"), map_mm_per_km("pages"))
    atlas.endRender()
    assert set(seen) == {"N", "S"}
    for name, (bar_scale, map_scale) in seen.items():
        assert bar_scale == pytest.approx(map_scale, rel=0.005), name
    # the two pages really differ (a degree of longitude at 60 N is half one at the equator)
    assert seen["N"][1] != pytest.approx(seen["S"][1], rel=0.2)
    assert layer.isValid()
    # a project that has an ellipsoid is left alone
    res = ok(registry.call("layout.create_atlas", {"name": "good", "coverage": "area"}))
    assert not codes(res) & {"scalebar_wrong", "project_ellipsoid_set"}


def test_north_arrow_points_to_true_north(registry: Any, project: Any) -> None:
    """Audit: the arrow pointed up the page (grid north), 90 degrees off in a polar CRS."""
    import math

    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsPointXY

    ok(registry.call("project.set_crs", {"crs": "EPSG:3995"}))  # Arctic polar stereographic
    memory("area", "Polygon", [("POLYGON((88 70, 92 70, 92 72, 88 72, 88 70))", {})],
           crs="EPSG:4326")  # fmt: skip
    ok(registry.call("layout.create_map", {"name": "polar"}))
    arrow, map_item = layout_item("polar", "north_arrow"), layout_item("polar", "map")
    to_wgs = QgsCoordinateTransform(map_item.crs(), QgsCoordinateReferenceSystem("EPSG:4326"),
                                    project)  # fmt: skip
    centre = map_item.extent().center()
    here = to_wgs.transform(centre)
    north = to_wgs.transform(QgsPointXY(here.x(), here.y() + 0.01),
                             QgsCoordinateTransform.TransformDirection.ReverseTransform
                             if hasattr(QgsCoordinateTransform, "TransformDirection")
                             else QgsCoordinateTransform.ReverseTransform)  # fmt: skip
    # direction of true north on the page, clockwise from "up"
    want = math.degrees(math.atan2(north.x() - centre.x(), north.y() - centre.y())) % 360
    assert 80 < want < 280  # far from grid north, so the test means something
    assert arrow.pictureRotation() % 360 == pytest.approx(want, abs=1.0)
    ok(registry.call("project.set_crs", {"crs": "EPSG:4326"}))
    ok(registry.call("layout.create_map", {"name": "plain"}))
    assert layout_item("plain", "north_arrow").pictureRotation() == pytest.approx(0, abs=0.01)


def test_data_cover_draws_rules_that_use_map_variables(registry: Any, project: Any) -> None:
    """The corner check renders the data itself: without the map variables it saw nothing."""
    from qgis.core import QgsRuleBasedRenderer, QgsSymbol

    from mcp_for_qgis_host.toolsets import layout as lay

    ok(registry.call("project.set_crs", {"crs": "EPSG:32644"}))
    layer = memory("blocks", "Polygon", [("POLYGON((0 0, 1000 0, 1000 1000, 0 1000, 0 0))", {})])
    root = QgsRuleBasedRenderer.Rule(None)
    symbol = QgsSymbol.defaultSymbol(layer.geometryType())
    root.appendChild(QgsRuleBasedRenderer.Rule(symbol, 0, 0, "@map_scale > 0"))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    ok(registry.call("layout.create_map", {"name": "rules"}))
    frame = frame_mm("rules")
    spec = lay.PageSpec(title=None, subtitle=None, page="A4", orientation="landscape",
                        layers=[layer], theme=None, crs=project.crs(), rect=None, fit=True,
                        legend=False, legend_layers=None, units={}, scalebar=True,
                        north_arrow=True, grid=False, credits=None)  # fmt: skip
    share = lay._data_cover(layout_item("rules", "map"), spec, frame)
    assert share(frame) > 0.5


# ---------------------------------------------------------------------- bookmarks, themes


def red_share(image: Any) -> tuple[float, float]:
    """Shares of strongly red and strongly blue pixels."""
    red = blue = n = 0
    for x in range(0, image.width(), 4):
        for y in range(0, image.height(), 4):
            c = image.pixelColor(x, y)
            n += 1
            red += c.red() > 180 and c.green() < 80 and c.blue() < 80
            blue += c.blue() > 180 and c.red() < 80 and c.green() < 80
    return red / n, blue / n


def decode(result: dict[str, Any]) -> Any:
    import base64

    from qgis.PyQt.QtGui import QImage

    img = QImage()
    img.loadFromData(base64.b64decode(result["images"][0]["data"]))
    return img


def test_themes_keep_their_look(registry: Any, project: Any) -> None:
    call = registry.call
    ok(call("project.set_crs", {"crs": "EPSG:32644"}))
    for name, x in (("zones", 300000), ("roads", 302000)):
        memory(
            name,
            "Polygon",
            [
                (
                    f"POLYGON(({x} 3400000,{x + 1500} 3400000,{x + 1500} "
                    f"3401500,{x} 3401500,{x} 3400000))",
                    {},
                )
            ],
        )
    from qgis.core import QgsProject
    from qgis.PyQt.QtGui import QColor

    zones = QgsProject.instance().mapLayersByName("zones")[0]
    zones.renderer().symbol().setColor(QColor(255, 0, 0))
    res = ok(call("themes.create", {"name": "red zones", "layers": ["zones"]}))
    assert res["data"]["layers"] == ["zones"] and res["data"]["pinned"] is True
    ok(call("themes.create", {"name": "loose", "layers": ["zones"], "pin_styles": False}))
    zones.renderer().symbol().setColor(QColor(0, 0, 255))  # restyle after saving the themes
    zones.triggerRepaint()
    root = QgsProject.instance().layerTreeRoot()
    assert root.findLayer(zones.id()).isVisible()  # creating themes changed no visibility

    pinned = decode(ok(call("map.render", {"theme": "red zones", "width": 300, "extent": "zones"})))
    loose = decode(ok(call("map.render", {"theme": "loose", "width": 300, "extent": "zones"})))
    assert red_share(pinned)[0] > 0.5 and red_share(pinned)[1] == 0  # the saved red
    assert red_share(loose)[1] > 0.5  # QGIS's own theme follows the restyle
    assert zones.renderer().symbol().color().name() == "#0000ff"  # render changed nothing

    ok(call("themes.apply", {"name": "red zones"}))
    roads = QgsProject.instance().mapLayersByName("roads")[0]
    assert not root.findLayer(roads.id()).isVisible()
    assert zones.renderer().symbol().color().name() == "#ff0000"
    names = [t["name"] for t in ok(call("themes.list", {}))["data"]]
    assert sorted(names) == ["loose", "red zones"]
    assert err(call("themes.create", {"name": "loose"})) == "already_exists"
    ok(call("themes.remove", {"name": "red zones"}))
    assert all(s != "theme: red zones" for s in zones.styleManager().styles())
    assert err(call("map.render", {"theme": "red zones"})) == "not_found"
    lay = ok(call("layout.create_map", {"name": "themed", "theme": "loose"}))
    assert lay["data"]["layers"] == [] or lay["data"]["layers"] == ["zones"]
    from qgis.core import QgsProject as P

    item = P.instance().layoutManager().layoutByName("themed").itemById("map")
    assert item.followVisibilityPreset() and item.followVisibilityPresetName() == "loose"


def test_bookmarks_are_named_extents(registry: Any, project: Any) -> None:
    call = registry.call
    ok(call("project.set_crs", {"crs": "EPSG:32644"}))
    memory("pts", "Point", [("POINT(79.07 30.73)", {})], crs="EPSG:4326")
    bm = ok(
        call(
            "bookmarks.add",
            {
                "name": "Kedarnath",
                "group": "sites",
                "extent": {
                    "xmin": 79.0,
                    "ymin": 30.7,
                    "xmax": 79.1,
                    "ymax": 30.8,
                    "crs": "EPSG:4326",
                },
            },
        )
    )
    assert bm["data"]["crs"] == "EPSG:4326" and bm["data"]["extent"]["xmax"] == 79.1
    assert err(call("bookmarks.add", {"name": "kedarnath", "extent": "pts"})) == "already_exists"
    res = ok(call("map.render", {"extent": "Kedarnath", "width": 200}))
    ext = res["data"]["extent"]
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
        QgsRectangle,
    )

    want = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:4326"),
        QgsCoordinateReferenceSystem("EPSG:32644"),
        QgsProject.instance(),
    ).transformBoundingBox(QgsRectangle(79.0, 30.7, 79.1, 30.8))
    assert ext["xmin"] <= want.xMinimum() and ext["xmax"] >= want.xMaximum()
    assert ext["xmax"] - ext["xmin"] < want.width() * 1.2  # framed on the bookmark
    lay = ok(call("layout.create_map", {"name": "b", "extent": "Kedarnath", "legend": False}))
    got = lay["data"]["extent"]
    assert got["xmin"] == pytest.approx(want.xMinimum(), abs=1)  # fitted frame: exact
    assert got["ymax"] == pytest.approx(want.yMaximum(), abs=1)
    assert len(ok(call("bookmarks.list", {}))["data"]) == 1
    assert err(call("map.render", {"extent": "Nowhere"})) == "not_found"
    from qgis.core import QgsBookmark, QgsReferencedRectangle

    dup = QgsBookmark()  # a duplicate made outside MCP for QGIS (QGIS allows it)
    dup.setName("Kedarnath")
    dup.setExtent(
        QgsReferencedRectangle(QgsRectangle(0, 0, 1, 1), QgsCoordinateReferenceSystem("EPSG:4326"))
    )
    dup_id, _ = QgsProject.instance().bookmarkManager().addBookmark(dup)
    assert err(call("map.render", {"extent": "Kedarnath"})) == "ambiguous"
    assert err(call("bookmarks.remove", {"name": "Kedarnath"})) == "ambiguous"
    QgsProject.instance().bookmarkManager().removeBookmark(dup_id)
    ok(call("bookmarks.remove", {"name": "Kedarnath"}))
    assert ok(call("bookmarks.list", {}))["data"] == []
    from qgis.core import QgsApplication

    # only project bookmarks: the user's own (profile) bookmarks are never written
    assert all(b.name() != "Kedarnath" for b in QgsApplication.bookmarkManager().bookmarks())


# -------------------------------------------------------------------------------- 3D


def is_red(c: Any) -> bool:
    return bool(c.red() > 200 and c.green() < 60 and c.blue() < 60)


def have_gl() -> bool:
    if sys.platform in ("win32", "darwin"):  # Qt's own platform plugin has OpenGL
        return True
    return bool(shutil.which("xvfb-run") or os.environ.get("DISPLAY"))


def render_3d(call: Any, args: dict[str, Any]) -> dict[str, Any]:
    """map.render_3d; the test is skipped where this computer cannot draw 3D (no OpenGL 3.3),
    as it is skipped on Linux without a display."""
    res = call("map.render_3d", args)
    if res["is_error"] and res["error"]["code"] == "gl_unavailable":
        pytest.skip(f"no usable OpenGL here: {res['error']['message']}")
    return ok(res)


def test_an_empty_3d_render_is_caught(tmp_path: Path) -> None:
    """Real CI run (Windows, no graphics driver): the 3D view came back as a blank image,
    reported as a success. The child now checks what it drew."""
    from qgis.PyQt.QtGui import QColor, QImage, QPainter

    from mcp_for_qgis_host import scene3d

    def image(name: str, *colours: str, alpha: int = 255) -> str:
        img = QImage(200, 120, QImage.Format.Format_ARGB32)
        first = QColor(colours[0])
        first.setAlpha(alpha)
        img.fill(first)
        if len(colours) > 1:  # a terrain band across the middle
            painter = QPainter(img)
            painter.fillRect(0, 40, 200, 40, QColor(colours[1]))
            painter.end()
        path = str(tmp_path / f"{name}.png")
        assert img.save(path)
        return path

    assert scene3d.blank_reason(image("bg", "#ffffff"), "#ffffff") == "every pixel is #ffffff"
    assert scene3d.blank_reason(image("black", "#000000"), "#ffffff") == "every pixel is #000000"
    assert scene3d.blank_reason(image("clear", "#336699", alpha=0), "#ffffff")
    assert scene3d.blank_reason(image("view", "#ffffff", "#8a7f6e"), "#ffffff") is None
    # terrain filling the whole frame is one colour, but not an empty view
    assert scene3d.blank_reason(image("terrain", "#8a7f6e"), "#ffffff") is None
    assert scene3d.blank_reason(str(tmp_path / "none.png"), "#ffffff")
    version = scene3d.opengl_version()
    assert version is None or (isinstance(version, tuple) and len(version) == 2)
    assert scene3d.describe_gl((2, 0)) == "OpenGL 2.0"
    assert scene3d.describe_gl((0, 0)) == "no OpenGL context could be created"
    assert scene3d.describe_gl(None) == "OpenGL version unknown"


@pytest.mark.skipif(not have_gl(), reason="needs xvfb-run or a display")
def test_3d_view_looks_where_asked(registry: Any, project: Any, tmp_path: Path) -> None:
    import numpy as np
    from osgeo import gdal, osr

    yy, xx = np.mgrid[0:200, 0:200]
    z = 1000 + 800 * np.exp(-((xx - 100) ** 2 + (yy - 100) ** 2) / (2 * 40**2))
    path = tmp_path / "hill.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(path), 200, 200, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((X0, 30, 0, Y0, 0, -30))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).WriteArray(z.astype("float32"))
    ds = None
    call = registry.call
    ok(call("project.set_crs", {"crs": "EPSG:32644"}))
    ok(call("layers.add", {"source": str(path), "name": "hill"}))
    memory("sw", "Point", [(f"POINT({X0 + 600} {Y0 - 6000 + 600})", {})])
    from qgis.core import QgsMarkerSymbol, QgsProject

    sw = QgsProject.instance().mapLayersByName("sw")[0]
    sw.renderer().setSymbol(
        QgsMarkerSymbol.createSimple({"color": "255,0,0", "size": "10", "outline_style": "no"})
    )
    before = set(Path(tempfile.gettempdir()).glob("mcp-for-qgis-3d-*"))

    def red_centre(azimuth: float) -> tuple[float, float]:
        res = render_3d(
            call,
            {
                "dem": "hill",
                "layers": ["sw", "hill"],
                "azimuth": azimuth,
                "pitch": 50,
                "width": 480,
                "height": 320,
                "timeout": 240,
            },
        )
        assert res["data"]["center_elevation"] > 1000 and res["data"]["seconds"] >= 0
        img = decode(res)
        pts = [
            (x / img.width(), y / img.height())
            for x in range(0, img.width(), 2)
            for y in range(0, img.height(), 2)
            if is_red(img.pixelColor(x, y))
        ]
        assert len(pts) > 5, "the red marker is not in the view"
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

    x, y = red_centre(0)  # looking north: the south-west corner is near and to the left
    assert x < 0.5 and y > 0.5
    x, y = red_centre(180)  # looking south: it is far and to the right
    assert x > 0.5 and y < 0.5
    x, y = red_centre(90)  # looking east: it is near and to the right
    assert x > 0.5 and y > 0.5
    saved = tmp_path / "view.png"
    render_3d(call, {"dem": "hill", "width": 200, "height": 150, "path": str(saved)})
    from qgis.PyQt.QtGui import QImage

    image = QImage(str(saved))
    assert (image.width(), image.height()) == (200, 150)
    assert len({image.pixel(x, y) for x in range(0, 200, 5) for y in range(0, 150, 5)}) > 5
    assert set(Path(tempfile.gettempdir()).glob("mcp-for-qgis-3d-*")) == before  # cleaned up
    bare = render_3d(call, {"dem": "hill", "layers": ["sw"], "width": 200, "height": 150})
    assert "terrain_transparent" in codes(bare)
    assert err(call("map.render_3d", {"dem": "hill", "pitch": 95})) == "invalid_arguments"
    assert err(call("map.render_3d", {"dem": "hill", "crs": "EPSG:4326"})) == "invalid_crs"
    assert err(call("map.render_3d", {"dem": "sw"})) == "invalid_arguments"


def test_3d_child_finds_the_plugins_own_packages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audit: a zip-installed plugin keeps mcp_for_qgis_host in its lib folder, which only the
    running QGIS had on its path: the child process could not import the renderer."""
    import subprocess

    import mcp_for_qgis_host
    import mcp_for_qgis_protocol
    from mcp_for_qgis_host import view3d

    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    _, env = view3d.launcher()
    paths = env["PYTHONPATH"].split(os.pathsep)
    for package in (mcp_for_qgis_host, mcp_for_qgis_protocol):
        assert str(Path(package.__file__).resolve().parents[1]) in paths
    # -S: no site-packages, as when the packages are not installed in the interpreter
    code = (
        "import mcp_for_qgis_host.scene3d, mcp_for_qgis_protocol; "
        "print(mcp_for_qgis_host.scene3d.FOV_DEG)"
    )
    done = subprocess.run([view3d.python(), "-S", "-c", code], env=env, capture_output=True,
                          text=True, timeout=60, check=False)  # fmt: skip
    assert done.returncode == 0 and done.stdout.strip() == "45.0", done.stderr
    monkeypatch.setenv("PYTHONPATH", "/somewhere/else")
    kept = view3d.launcher()[1]["PYTHONPATH"].split(os.pathsep)
    assert kept[-1] == "/somewhere/else" and len(kept) >= 2  # the caller's path is kept, last


def test_3d_launcher_fits_the_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """Audit: xcb was forced and Xvfb asked for on Windows and macOS too."""
    from mcp_for_qgis_host import view3d
    from mcp_for_qgis_protocol import ToolError

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")  # how the host itself may run
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(view3d.shutil, "which", lambda name: None)  # no xvfb-run
    for platform in ("win32", "darwin"):
        monkeypatch.setattr(view3d.sys, "platform", platform)
        prefix, env = view3d.launcher()
        assert prefix == [] and "QT_QPA_PLATFORM" not in env  # the platform's own plugin
    monkeypatch.setattr(view3d.sys, "platform", "linux")
    with pytest.raises(ToolError) as caught:
        view3d.launcher()
    assert caught.value.code == "gl_unavailable" and "Xvfb" in str(caught.value.hint)
    monkeypatch.setenv("DISPLAY", ":7")
    prefix, env = view3d.launcher()
    assert prefix == [] and env["QT_QPA_PLATFORM"] == "xcb"
    monkeypatch.setattr(view3d.shutil, "which", lambda name: "/usr/bin/xvfb-run")
    prefix, env = view3d.launcher()
    assert prefix[0] == "/usr/bin/xvfb-run" and env["LIBGL_ALWAYS_SOFTWARE"] == "1"


def test_3d_timeout_is_capped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Audit: any timeout was taken, so one call could hold QGIS for hours."""
    from mcp_for_qgis_host import view3d
    from mcp_for_qgis_protocol import ToolError

    waited: list[float] = []

    class FakeChild:
        returncode = 0
        pid = 0

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            waited.append(float(timeout or 0))
            return '{"ok": true, "seconds": 1.5}\n', ""

    monkeypatch.setattr(view3d.subprocess, "Popen", FakeChild)
    monkeypatch.setattr(view3d, "launcher", lambda: ([], {}))
    assert view3d.run({}, tmp_path, 1e9) == 1.5
    assert view3d.run({}, tmp_path, 30) == 1.5
    assert waited == [view3d.MAX_TIMEOUT, 30.0] and view3d.MAX_TIMEOUT <= 900
    for bad in (0, -5, float("nan")):
        with pytest.raises(ToolError) as caught:
            view3d.run({}, tmp_path, bad)
        assert caught.value.code == "invalid_arguments"


# ------------------------------------------------------------- themes and layouts in the log


def test_theme_pins_are_journalled(registry: Any, project: Any) -> None:
    from qgis.PyQt.QtGui import QColor

    call = registry.call
    square = "POLYGON((0 0,1500 0,1500 1500,0 1500,0 0))"
    zones = memory("zones", "Polygon", [(square, {})])
    zones.renderer().symbol().setColor(QColor(255, 0, 0))
    pin = "theme: red zones"
    made = ok(call("themes.create", {"name": "red zones", "layers": ["zones"]}))["change"]
    assert pin in zones.styleManager().styles() and made["revertable"]
    ok(call("changes.revert", {"change_id": made["id"]}))
    assert pin not in zones.styleManager().styles()  # the pinned style went with the theme
    assert ok(call("themes.list", {}))["data"] == []

    ok(call("themes.create", {"name": "red zones", "layers": ["zones"]}))
    zones.renderer().symbol().setColor(QColor(0, 0, 255))  # restyled since the theme was made
    gone = ok(call("themes.remove", {"name": "red zones"}))["change"]
    assert pin not in zones.styleManager().styles()
    ok(call("changes.revert", {"change_id": gone["id"]}))
    assert ok(call("themes.list", {}))["data"][0]["pinned"] is True
    assert pin in zones.styleManager().styles()  # pinned says true, and the style is there
    shown = decode(ok(call("map.render", {"theme": "red zones", "width": 300, "extent": "zones"})))
    assert red_share(shown)[0] > 0.5 and red_share(shown)[1] == 0  # with the look it kept
    assert zones.renderer().symbol().color().name() == "#0000ff"
    # Applying the theme puts the pinned style in use; undoing that must not overwrite it.
    applied = ok(call("themes.apply", {"name": "red zones"}))["change"]
    assert zones.renderer().symbol().color().name() == "#ff0000"
    undone = ok(call("changes.revert", {"change_id": applied["id"]}))["change"]
    assert undone["changes"] == ["zones: style changed"]  # and not the theme
    assert zones.styleManager().currentStyle() == "default"
    assert zones.renderer().symbol().color().name() == "#0000ff"
    shown = decode(ok(call("map.render", {"theme": "red zones", "width": 300, "extent": "zones"})))
    assert red_share(shown)[0] > 0.5 and red_share(shown)[1] == 0


def test_reverts_leave_other_themes_and_layouts_alone(registry: Any, project: Any) -> None:
    from qgis.core import QgsLayerTreeModel, QgsMapThemeCollection, QgsPrintLayout

    call = registry.call
    ok(call("project.set_crs", {"crs": "EPSG:32644"}))
    memory("zones", "Polygon", [("POLYGON((0 0,1500 0,1500 1500,0 1500,0 0))", {})])
    theme = ok(call("themes.create", {"name": "ours", "layers": ["zones"]}))["change"]["id"]
    page = ok(call("layout.create_map", {"name": "ours"}))["change"]["id"]
    root = project.layerTreeRoot()
    themes = project.mapThemeCollection()  # made by hand, after the tool calls
    themes.insert("mine", QgsMapThemeCollection.createThemeFromCurrentState(
        root, QgsLayerTreeModel(root)))  # fmt: skip
    mine = QgsPrintLayout(project)
    mine.initializeDefaults()
    mine.setName("mine")
    manager = project.layoutManager()
    manager.addLayout(mine)
    ok(call("changes.revert", {"change_id": theme}))
    assert themes.mapThemes() == ["mine"]
    manager.layoutByName("ours").itemById("map").setMapRotation(30)  # edited by hand since
    refused = call("changes.revert", {"change_id": page})
    assert err(refused) == "conflict" and "layout 'ours'" in refused["error"]["message"]
    assert sorted(lay.name() for lay in manager.layouts()) == ["mine", "ours"]
    manager.layoutByName("ours").itemById("map").setMapRotation(0)  # as the call left it
    label = {"layout": "ours", "text": "draft", "x": 10, "y": 10}
    ok(call("changes.revert", {"change_id": ok(call("layout.add_label", label))["change"]["id"]}))
    # QGIS writes a layout it read back a little differently: that is not a change by hand.
    ok(call("changes.revert", {"change_id": page}))
    assert [lay.name() for lay in manager.layouts()] == ["mine"]
