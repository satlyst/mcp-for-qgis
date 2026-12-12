# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Expressions, aggregates, the field calculator, field changes and joins.

Areas are checked against the closed-form area of a latitude-longitude cell on the WGS 84
ellipsoid, not against QGIS. Each test reproduces a failure measured on QGIS 3.44
(docs/research/attributes-expressions-research.md).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

A, F = 6378137.0, 1 / 298.257223563  # WGS 84
E2 = F * (2 - F)
E = math.sqrt(E2)
B2 = A * A * (1 - E2)


def cell_area(lon0: float, lat0: float, lon1: float, lat1: float) -> float:
    """Exact area (m2) of a lon/lat cell on WGS 84 (authalic-latitude formula)."""

    def q(lat: float) -> float:
        s = math.sin(math.radians(lat))
        return s / (1 - E2 * s * s) + math.log((1 + E * s) / (1 - E * s)) / (2 * E)

    return math.radians(lon1 - lon0) * B2 / 2 * (q(lat1) - q(lat0))


#: QGIS measures polygon edges as geodesics (GeographicLib gives the same digits, see the
#: research note); the closed-form cell is bounded by parallels: they differ by < 0.003 %.
REL = 1e-4


def ok(result: dict[str, Any]) -> Any:
    assert result["is_error"] is False, result
    return result["data"]


def codes(result: dict[str, Any]) -> dict[str, str]:
    return {w["code"]: w["severity"] for w in result["warnings"]}


CELLS = [  # lon0, lat0, district, population (None for unknown), name
    (79, 30, 1, 1000, "Uttarkashi"),
    (80, 30, 1, 2000, "Tehri"),
    (79, 60, 2, None, "Far north"),
    (0, 0, 3, 500, "Equator"),
]


@pytest.fixture
def cells(project: Any) -> Any:
    """1 x 1 degree cells in EPSG:4326 (the project has no CRS, so no ellipsoid)."""
    from qgis.core import QgsFeature, QgsGeometry, QgsRectangle, QgsVectorLayer

    lyr = QgsVectorLayer(
        "Polygon?crs=EPSG:4326&field=district:integer&field=pop:integer&field=name:string(20)",
        "cells",
        "memory",
    )
    feats = []
    for lon, lat, d, pop, name in CELLS:
        f = QgsFeature(lyr.fields())
        f.setAttributes([d, pop, name])
        f.setGeometry(QgsGeometry.fromRect(QgsRectangle(lon, lat, lon + 1, lat + 1)))
        feats.append(f)
    lyr.dataProvider().addFeatures(feats)
    project.addMapLayer(lyr)
    assert project.ellipsoid() in ("", "NONE")
    return lyr


def gpkg_copy(layer: Any, path: Path, driver: str = "GPKG") -> Any:
    from qgis.core import QgsCoordinateTransformContext, QgsVectorFileWriter, QgsVectorLayer

    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = driver
    err = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, str(path), QgsCoordinateTransformContext(), opts
    )
    assert err[0] == QgsVectorFileWriter.NoError, err
    return QgsVectorLayer(str(path), path.stem, "ogr")


# ----------------------------------------------------------------------------------------
# expressions.evaluate / aggregate
# ----------------------------------------------------------------------------------------


def test_area_is_ellipsoidal_without_project_ellipsoid(registry: Any, cells: Any) -> None:
    res = registry.call(
        "expressions.evaluate", {"expression": "$area", "layer": "cells", "area_units": "km2"}
    )
    data = ok(res)
    for (lon, lat, *_), got in zip(CELLS, data["values"], strict=True):
        assert got["value"] == pytest.approx(cell_area(lon, lat, lon + 1, lat + 1) / 1e6, rel=REL)
        assert got["value"] == pytest.approx(cell_area(lon, lat, lon + 1, lat + 1) / 1e6, rel=1e-4)
    assert data["values"][0]["value"] == pytest.approx(10642.456, abs=0.01)  # QGIS alone: 12392
    assert data["type"] == "number" and data["measures"] == [
        "$area: ellipsoidal on WGS 84 (EPSG:7030), in km²"
    ]
    assert codes(res)["ellipsoid_from_layer"] == "info"

    planar = registry.call(
        "expressions.evaluate", {"expression": "area($geometry)", "layer": "cells"}
    )
    assert codes(planar)["planar_measure_in_degrees"] == "critical" and planar["complete"] is False
    assert ok(planar)["values"][0]["value"] == pytest.approx(1.0)  # square degrees
    buffer = registry.call(
        "expressions.evaluate", {"expression": "area(buffer($geometry, 100))", "layer": "cells"}
    )
    assert codes(buffer)["planar_measure_in_degrees"] == "critical"  # a 100-degree buffer
    utm = registry.call(
        "expressions.evaluate",
        {
            "expression": "area(transform($geometry, 'EPSG:4326', 'EPSG:32644')) / 1e6",
            "layer": "cells",
            "fids": [1],
        },
    )
    assert "planar_measure_in_degrees" not in codes(utm)
    assert ok(utm)["measures"] == ["area(): planar in EPSG:32644, in m²"]
    assert ok(utm)["values"][0]["value"] == pytest.approx(10642.456, rel=2e-3)  # UTM scale
    text = registry.call("expressions.evaluate", {"expression": 'length("name")', "layer": "cells"})
    assert codes(text) == {} and ok(text)["values"][0]["value"] == len("Uttarkashi")
    length = registry.call("expressions.evaluate", {"expression": "$length", "layer": "cells"})
    assert codes(length)["length_of_polygon"] == "warning" and ok(length)["nulls"] == 4


def test_area_inside_aggregates_and_filters_is_ellipsoidal(registry: Any, cells: Any) -> None:
    """Audit 2026-12-12: sum($area) was planar (12392... for a 6123 km2 cell) but said ellipsoidal.

    Aggregates and request filters evaluate inner expressions that take the ellipsoid and the
    units from the context, not from the calculator set on the outer expression.
    """
    total = sum(cell_area(lon, lat, lon + 1, lat + 1) for lon, lat, *_ in CELLS) / 1e6
    summed = ok(registry.call(
        "expressions.evaluate", {"expression": "sum($area)", "layer": "cells", "area_units": "km2"}
    ))  # fmt: skip
    assert summed["values"][0]["value"] == pytest.approx(total, rel=1e-4)
    assert summed["measures"] == ["$area: ellipsoidal on WGS 84 (EPSG:7030), in km²"]
    grouped = ok(registry.call("expressions.evaluate", {
        "expression": 'sum($area, group_by:="district")', "layer": "cells", "area_units": "ha",
    }))  # fmt: skip
    by_district: dict[int, float] = {}
    for lon, lat, district, *_ in CELLS:
        by_district[district] = by_district.get(district, 0.0) + (
            cell_area(lon, lat, lon + 1, lat + 1) / 1e4
        )
    for (_lon, _lat, district, *_), got in zip(CELLS, grouped["values"], strict=True):
        assert got["value"] == pytest.approx(by_district[district], rel=1e-4)

    # The first cell is 10642 km2 on the ellipsoid; QGIS's planar figure would be 12392 km2.
    smallest = min(cell_area(lon, lat, lon + 1, lat + 1) for lon, lat, *_ in CELLS)
    over = ok(registry.call("layers.features", {
        "layer": "cells", "filter": f"$area > {smallest * 1.0001}", "geometry": "none",
    }))  # fmt: skip
    expected = sum(
        cell_area(lon, lat, lon + 1, lat + 1) > smallest * 1.0001 for lon, lat, *_ in CELLS
    )
    assert len(over["features"]) == expected < len(CELLS)
    none = ok(registry.call("layers.features", {
        "layer": "cells", "filter": "$area > 12350e6", "geometry": "none",
    }))  # fmt: skip
    assert none["features"] == []  # planar: 12392 km2 each, all would match


def test_transform_back_to_degrees_is_caught(registry: Any, project: Any) -> None:
    """Real-data test (Mandakini, EPSG:32644): this gave 0.154 'square degrees' unflagged."""
    from qgis.core import QgsFeature, QgsGeometry, QgsVectorLayer

    lyr = QgsVectorLayer("Polygon?crs=EPSG:32644", "utm", "memory")
    f = QgsFeature()
    f.setGeometry(
        QgsGeometry.fromWkt(
            "POLYGON((300000 3400000,310000 3400000,310000 3410000,300000 3410000,300000 3400000))"
        )
    )
    lyr.dataProvider().addFeatures([f])
    project.addMapLayer(lyr)
    res = registry.call(
        "expressions.evaluate",
        {"expression": "area(transform($geometry, 'EPSG:32644', 'EPSG:4326'))", "layer": "utm"},
    )
    assert codes(res)["planar_measure_in_degrees"] == "critical" and res["complete"] is False
    good = ok(registry.call("expressions.evaluate", {"expression": "$area", "layer": "utm"}))
    assert good["values"][0]["value"] == pytest.approx(1e8, rel=2e-3)  # 10 km x 10 km


def test_evaluate_checks(registry: Any, cells: Any) -> None:
    quoted = registry.call(
        "expressions.evaluate", {"expression": "'name' = 'Tehri'", "layer": "cells"}
    )
    assert codes(quoted)["quoted_field_name"] == "warning"
    assert {v["value"] for v in ok(quoted)["values"]} == {0}  # always false
    right = ok(
        registry.call(
            "expressions.evaluate", {"expression": "\"name\" = 'Tehri'", "layer": "cells"}
        )
    )
    assert [v["value"] for v in right["values"]] == [0, 1, 0, 0]

    errors = registry.call(
        "expressions.evaluate", {"expression": 'to_int("name")', "layer": "cells"}
    )
    data = ok(errors)
    assert data["errors"] == 4 and errors["complete"] is False
    assert codes(errors)["evaluation_errors"] == "critical"
    assert "convert" in data["values"][0]["error"]
    div = registry.call("expressions.evaluate", {"expression": '"pop" / 0', "layer": "cells"})
    assert ok(div)["nulls"] == 4 and codes(div)["all_null"] == "warning"

    typo = registry.call("expressions.evaluate", {"expression": '"popp" * 2', "layer": "cells"})
    assert typo["error"]["code"] == "not_found" and "pop" in typo["error"]["hint"]
    parse = registry.call("expressions.evaluate", {"expression": '"pop" +', "layer": "cells"})
    assert parse["error"]["code"] == "invalid_arguments"
    alone = ok(registry.call("expressions.evaluate", {"expression": "1 + 2 * 3"}))
    assert (alone["value"], alone["type"], alone["layer"]) == (7, "integer", None)
    nolayer = registry.call("expressions.evaluate", {"expression": '"pop" + 1'})
    assert nolayer["error"]["code"] == "invalid_arguments"
    agg = ok(registry.call("expressions.evaluate", {"expression": 'sum("pop")', "layer": "cells"}))
    assert agg["value"] == 3500
    some = ok(
        registry.call(
            "expressions.evaluate", {"expression": '"name"', "layer": "cells", "fids": [2, 99]}
        )
    )
    assert [v["value"] for v in some["values"]] == ["Tehri"]


def test_aggregate_by_group(registry: Any, cells: Any) -> None:
    res = registry.call(
        "expressions.aggregate",
        {
            "layer": "cells",
            "expression": "$area",
            "aggregates": ["sum", "count"],
            "group_by": '"district"',
            "area_units": "km2",
        },
    )
    data = ok(res)
    want = {
        1: (cell_area(79, 30, 80, 31) + cell_area(80, 30, 81, 31)) / 1e6,
        2: cell_area(79, 60, 80, 61) / 1e6,
        3: cell_area(0, 0, 1, 1) / 1e6,
    }
    got = {g["group"]: g["values"]["sum"] for g in data["groups"]}
    assert got == pytest.approx(want, rel=REL)
    assert data["groups"][0]["group"] == 1 and data["groups"][0]["features"] == 2
    assert data["total"]["sum"] == pytest.approx(sum(want.values()), rel=REL)
    assert data["measures"] == ["$area: ellipsoidal on WGS 84 (EPSG:7030), in km²"]

    pop = ok(
        registry.call(
            "expressions.aggregate",
            {
                "layer": "cells",
                "expression": '"pop"',
                "aggregates": ["sum", "mean", "count", "count_missing", "median", "min", "max"],
            },
        )
    )
    assert pop["total"] == {
        "sum": 3500,
        "mean": pytest.approx(3500 / 3),
        "count": 3,
        "count_missing": 1,
        "median": 1000,
        "min": 500,
        "max": 2000,
    }
    assert pop["nulls"] == 1
    text = registry.call("expressions.aggregate", {"layer": "cells", "expression": '"name"'})
    assert text["error"]["code"] == "invalid_arguments"
    words = ok(
        registry.call(
            "expressions.aggregate",
            {
                "layer": "cells",
                "expression": '"name"',
                "aggregates": ["count_distinct", "max"],
                "filter": '"district" = 1',
            },
        )
    )
    assert words["total"] == {"count_distinct": 2, "max": "Uttarkashi"} and words["features"] == 2


# ----------------------------------------------------------------------------------------
# fields.calculate
# ----------------------------------------------------------------------------------------


def test_calculate_area_into_geopackage(
    registry: Any, cells: Any, tmp_path: Path, project: Any
) -> None:
    from qgis.core import QgsVectorLayer

    gpkg = gpkg_copy(cells, tmp_path / "cells.gpkg")
    project.addMapLayer(gpkg)
    res = registry.call(
        "fields.calculate",
        {"layer": gpkg.id(), "field": "area_km2", "expression": "$area", "area_units": "km2"},
    )
    data = ok(res)
    assert data["created"] and data["type"] == "double" and data["saved"] and data["written"] == 4
    assert data["measures"] == ["$area: ellipsoidal on WGS 84 (EPSG:7030), in km²"]
    reread = QgsVectorLayer(str(tmp_path / "cells.gpkg"), "re", "ogr")
    stored = [f["area_km2"] for f in reread.getFeatures()]
    expect = [cell_area(lon, lat, lon + 1, lat + 1) / 1e6 for lon, lat, *_ in CELLS]
    assert stored == pytest.approx(expect, rel=REL)

    again = registry.call(
        "fields.calculate", {"layer": gpkg.id(), "field": "AREA_KM2", "expression": "1"}
    )
    assert again["error"]["code"] == "already_exists"
    rounded = registry.call(
        "fields.calculate",
        {"layer": gpkg.id(), "field": "pop", "expression": '"pop" / 3', "overwrite": True},
    )
    assert codes(rounded)["rounded"] == "warning"  # 333.33 -> 333 in the integer field
    density = registry.call(
        "fields.calculate",
        {
            "layer": gpkg.id(),
            "field": "density",
            "expression": '"pop" / "area_km2"',
            "filter": '"district" = 1',
        },
    )
    d = ok(density)
    assert d["written"] == 2 and d["features"] == 2
    vals = {
        f["name"]: f["density"]
        for f in QgsVectorLayer(str(tmp_path / "cells.gpkg"), "r", "ogr").getFeatures()
    }
    assert vals["Far north"] is None or str(vals["Far north"]) == "NULL"
    assert vals["Tehri"] == pytest.approx(667 / expect[1], rel=REL)  # 2000 / 3 stored as 667


def test_calculate_refuses_unstorable_values(
    registry: Any, cells: Any, tmp_path: Path, project: Any
) -> None:
    from qgis.core import QgsVectorLayer

    long_text = registry.call(
        "fields.calculate",
        {
            "layer": "cells",
            "field": "name",
            "expression": "\"name\" || ' district headquarters'",
            "overwrite": True,
        },
    )
    assert (
        long_text["error"]["code"] == "invalid_arguments"
        and "length" in long_text["error"]["message"]
    )
    assert {f["name"] for f in cells.getFeatures()} == {c[4] for c in CELLS}  # nothing written

    shp = gpkg_copy(cells, tmp_path / "cshp.shp", "ESRI Shapefile")
    project.addMapLayer(shp)
    before = [f.name() for f in shp.fields()]
    cut = registry.call(
        "fields.calculate",
        {"layer": shp.id(), "field": "population_density", "expression": '"pop" / 2'},
    )
    assert cut["error"]["code"] == "invalid_arguments" and "popula" in cut["error"]["message"]
    reread = QgsVectorLayer(str(tmp_path / "cshp.shp"), "re", "ogr")
    assert [f.name() for f in reread.fields()] == before  # no half-added field
    short = ok(
        registry.call(
            "fields.calculate", {"layer": shp.id(), "field": "pop_half", "expression": '"pop" / 2'}
        )
    )
    assert short["type"] == "double" and short["nulls"] == 1
    when = registry.call("fields.add", {"layer": shp.id(), "name": "seen", "type": "datetime"})
    assert when["error"]["code"] == "not_supported" and "Date" in when["error"]["hint"]

    errors = registry.call(
        "fields.calculate", {"layer": "cells", "field": "num", "expression": 'to_int("name")'}
    )
    assert errors["error"]["code"] == "evaluation_failed"


def test_calculate_virtual_and_edit_session(registry: Any, cells: Any, project: Any) -> None:
    res = registry.call(
        "fields.calculate",
        {"layer": "cells", "field": "area_m2", "expression": "$area", "virtual": True},
    )
    data = ok(res)
    assert data["virtual"] and data["written"] == 0 and codes(res)["ellipsoid_set"] == "info"
    assert project.ellipsoid() == "EPSG:7030"
    live = [f["area_m2"] for f in cells.getFeatures()]
    assert live[0] == pytest.approx(cell_area(79, 30, 80, 31), rel=REL)
    km = registry.call(
        "fields.calculate",
        {
            "layer": "cells",
            "field": "a_km",
            "expression": "$area",
            "virtual": True,
            "area_units": "km2",
        },
    )
    assert km["error"]["code"] == "invalid_arguments"

    cells.startEditing()
    res = registry.call(
        "fields.calculate", {"layer": "cells", "field": "pop2", "expression": '"pop" * 2'}
    )
    data = ok(res)
    assert data["saved"] is False and codes(res)["in_edit_session"] == "warning"
    assert cells.isEditable() and cells.isModified()
    assert "pop2" not in [f.name() for f in cells.dataProvider().fields()]
    cells.rollBack()


# ----------------------------------------------------------------------------------------
# fields.add / rename / delete
# ----------------------------------------------------------------------------------------


def test_add_rename_delete(registry: Any, cells: Any, tmp_path: Path, project: Any) -> None:
    from qgis.core import QgsPalLayerSettings, QgsVectorLayer, QgsVectorLayerSimpleLabeling

    gpkg = gpkg_copy(cells, tmp_path / "c.gpkg")
    project.addMapLayer(gpkg)
    added = ok(
        registry.call(
            "fields.add",
            {"layer": gpkg.id(), "name": "note", "type": "string", "length": 50, "alias": "Note"},
        )
    )
    assert added["saved"] and "note" in [f["name"] for f in added["fields"]]
    assert gpkg.attributeAlias(gpkg.fields().indexFromName("note")) == "Note"
    dup = registry.call("fields.add", {"layer": gpkg.id(), "name": "NAME", "type": "string"})
    assert dup["error"]["code"] == "already_exists"

    settings = QgsPalLayerSettings()
    settings.fieldName = "name"
    gpkg.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    gpkg.setLabelsEnabled(True)
    renamed = registry.call(
        "fields.rename", {"layer": gpkg.id(), "field": "name", "new_name": "place"}
    )
    assert codes(renamed)["field_in_use"] == "warning" and ok(renamed)["changed"] == ["place"]
    names = [f.name() for f in QgsVectorLayer(str(tmp_path / "c.gpkg"), "r", "ogr").fields()]
    assert "place" in names and "name" not in names

    pk = registry.call("fields.delete", {"layer": gpkg.id(), "fields": ["fid"]})
    assert pk["error"]["code"] == "invalid_arguments"
    gone = ok(registry.call("fields.delete", {"layer": gpkg.id(), "fields": ["note", "pop"]}))
    assert gone["saved"]
    names = [f.name() for f in QgsVectorLayer(str(tmp_path / "c.gpkg"), "r", "ogr").fields()]
    assert "note" not in names and "pop" not in names and "place" in names


# ----------------------------------------------------------------------------------------
# Joins
# ----------------------------------------------------------------------------------------


@pytest.fixture
def census(project: Any, cells: Any) -> Any:
    from qgis.core import QgsFeature, QgsVectorLayer

    tbl = QgsVectorLayer("None?field=code:string&field=households:integer", "census", "memory")
    rows = [("01", 100), ("2", 200), ("2", 250), ("03", 300), ("99", 9)]
    feats = []
    for code, n in rows:
        f = QgsFeature(tbl.fields())
        f.setAttributes([code, n])
        feats.append(f)
    tbl.dataProvider().addFeatures(feats)
    project.addMapLayer(tbl)
    return tbl


def test_table_join_reports_keys(registry: Any, cells: Any, census: Any) -> None:
    res = registry.call(
        "fields.join",
        {"layer": "cells", "join_layer": "census", "field": "district", "join_field": "code"},
    )
    data = ok(res)
    # districts 1, 1, 2, 3 vs codes '01', '2', '2', '03': only district 2 matches as text
    assert (data["features"], data["matched"], data["unmatched"]) == (4, 1, 3)
    assert data["duplicate_keys"] == 1 and data["fields_added"] == ["census_households"]
    c = codes(res)
    assert c["key_format"] == "warning" and c["duplicate_keys"] == "warning"
    assert c["unmatched"] == "warning"
    joined = {f["name"]: f["census_households"] for f in cells.getFeatures()}
    assert joined["Far north"] == 250  # the LAST of the duplicate rows, as reported
    assert joined["Tehri"] is None or str(joined["Tehri"]) == "NULL"

    again = registry.call(
        "fields.join",
        {"layer": "cells", "join_layer": "census", "field": "district", "join_field": "code"},
    )
    assert again["error"]["code"] == "already_exists"
    calc = registry.call(
        "fields.calculate",
        {"layer": "cells", "field": "census_households", "expression": "1", "overwrite": True},
    )
    assert calc["error"]["code"] == "invalid_arguments"
    gone = registry.call("fields.delete", {"layer": "cells", "fields": ["census_households"]})
    assert gone["error"]["code"] == "invalid_arguments"
    out = ok(registry.call("fields.unjoin", {"layer": "cells", "join_layer": "census"}))
    assert "census_households" not in out["fields"]

    # Fix the keys as the warning says, then every district finds its row.
    ok(
        registry.call(
            "fields.calculate",
            {"layer": "census", "field": "district", "expression": 'to_int("code")'},
        )
    )
    fixed = ok(
        registry.call(
            "fields.join",
            {
                "layer": "cells",
                "join_layer": "census",
                "field": "district",
                "join_field": "district",
                "fields": ["households"],
                "prefix": "c_",
            },
        )
    )
    assert (fixed["matched"], fixed["unmatched"]) == (4, 0) and fixed["fields_added"] == [
        "c_households"
    ]
    none = registry.call(
        "fields.join",
        {"layer": "census", "join_layer": "cells", "field": "code", "join_field": "name"},
    )
    assert none["error"]["code"] == "join_failed"  # cells is joined to census: circular
    ok(registry.call("fields.unjoin", {"layer": "cells", "join_layer": "census"}))
    none = registry.call(
        "fields.join",
        {"layer": "census", "join_layer": "cells", "field": "code", "join_field": "name"},
    )
    assert codes(none)["no_matches"] == "critical" and none["complete"] is False


def test_spatial_join(registry: Any, cells: Any, project: Any) -> None:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsGeometry,
        QgsPointXY,
        QgsVectorLayer,
    )

    wells = QgsVectorLayer("Point?crs=EPSG:32644&field=depth:double", "wells", "memory")
    to_utm = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:4326"),
        QgsCoordinateReferenceSystem("EPSG:32644"),
        project,
    )
    feats = []
    for (lon, lat), depth in zip(
        [(79.2, 30.5), (79.7, 30.5), (80.5, 30.5), (85.0, 25.0)],
        [10.0, 20.0, 40.0, 99.0],
        strict=True,
    ):
        f = QgsFeature(wells.fields())
        f.setAttributes([depth])
        f.setGeometry(QgsGeometry.fromPointXY(to_utm.transform(QgsPointXY(lon, lat))))
        feats.append(f)
    wells.dataProvider().addFeatures(feats)
    project.addMapLayer(wells)

    first = registry.call("fields.spatial_join", {"layer": "cells", "join_layer": "wells"})
    data = ok(first)
    assert (data["joined"], data["unmatched"], data["extra_rows"]) == (2, 2, 0)
    assert data["features"] == 4 and codes(first)["reprojected"] == "info"
    many = ok(
        registry.call(
            "fields.spatial_join",
            {"layer": "cells", "join_layer": "wells", "method": "all", "name": "all"},
        )
    )
    assert (many["features"], many["extra_rows"]) == (5, 1)
    summary = registry.call(
        "fields.spatial_join",
        {
            "layer": "cells",
            "join_layer": "wells",
            "method": "summary",
            "fields": ["depth"],
            "summaries": ["sum", "mean"],
            "name": "per cell",
        },
    )
    s = ok(summary)
    assert s["joined"] == 2 and "depth_count" in s["fields_added"]
    out = project.mapLayersByName("per cell")[0]
    sums = {f["name"]: f["depth_sum"] for f in out.getFeatures()}
    assert sums["Uttarkashi"] == pytest.approx(30.0) and sums["Tehri"] == pytest.approx(40.0)
    wells_out = registry.call(
        "fields.spatial_join",
        {"layer": "wells", "join_layer": "cells", "predicates": ["within"], "name": "w"},
    )
    assert ok(wells_out)["joined"] == 3
    dup = registry.call("fields.spatial_join", {"layer": "cells", "join_layer": "wells"})
    assert dup["error"]["code"] == "already_exists"


# ----------------------------------------------------------------------------------------
# audit 2026-12-12
# ----------------------------------------------------------------------------------------


def test_expressions_cannot_write(registry: Any, cells: Any, tmp_path: Path) -> None:
    """A read-only tool incremented a counter in a SQLite file."""
    db = tmp_path / "seq.sqlite"
    text = f"sqlite_fetch_and_increment('{db}', 'seq', 'value', 'name', 'n')"
    for tool, args in (
        ("expressions.evaluate", {"expression": text}),
        ("layers.features", {"layer": "cells", "filter": f"{text} > 0"}),
    ):
        refused = registry.call(tool, args)
        assert refused["is_error"] and refused["error"]["code"] == "not_allowed", refused
    assert not db.exists()


def test_text_is_not_silently_altered_when_stored(registry: Any, project: Any) -> None:
    """ "2.7" became 3, "1,5" became 15.0 and "maybe" became true."""
    ok(registry.call("layers.create", {
        "name": "t", "geometry": "none",
        "fields": [{"name": "i", "type": "integer"}, {"name": "d", "type": "double"},
                   {"name": "b", "type": "boolean"}, {"name": "s", "type": "string"}],
    }))  # fmt: skip

    def add(**attributes: Any) -> dict[str, Any]:
        result: dict[str, Any] = registry.call(
            "features.add", {"layer": "t", "features": [{"attributes": attributes}]}
        )
        return result

    for bad in ({"i": "2.7"}, {"d": "1,5"}, {"b": "maybe"}, {"i": "12abc"}):
        refused = add(**bad)
        assert refused["is_error"] and refused["error"]["code"] == "invalid_value", (bad, refused)
    ok(add(i="7", d=" 1.5 ", b="true", s="2.7"))
    row = ok(registry.call("layers.features", {"layer": "t"}))["features"][0]["attributes"]
    assert row == {"i": 7, "d": 1.5, "b": True, "s": "2.7"}

    calc = registry.call("fields.calculate", {
        "layer": "t", "field": "d", "expression": "'1,5'", "overwrite": True,
    })  # fmt: skip
    assert calc["is_error"] and "would be stored" in str(calc["error"])


def test_evaluate_with_fids_keeps_the_filter(registry: Any, cells: Any) -> None:
    """Audit 2026-12-12: with fids given, the filter was dropped."""
    everything = ok(registry.call("expressions.evaluate", {"expression": "$id", "layer": "cells"}))
    ids = [v["value"] for v in everything["values"]]
    assert len(ids) >= 2
    keep = ids[0]
    res = ok(registry.call("expressions.evaluate", {
        "expression": "$id", "layer": "cells", "fids": ids, "filter": f"$id = {keep}",
    }))  # fmt: skip
    assert [v["value"] for v in res["values"]] == [keep]
