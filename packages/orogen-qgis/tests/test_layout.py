# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Print layouts: one-call map pages, export to PDF/PNG/SVG with a preview."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, result
    return result


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result["warnings"]}


@pytest.fixture
def gauges(registry: Any, project: Any, tmp_path: Path) -> Any:
    csv = tmp_path / "gauges.csv"
    csv.write_text(
        "name,lon,lat,elev_m\nKedarnath,79.0669,30.7352,3583\n"
        "Guptkashi,79.075,30.528,1319\nRudraprayag,78.98,30.284,895\n"
    )
    ok(registry.call("project.set_crs", {"crs": "EPSG:32644"}))
    ok(registry.call("layers.add", {"source": str(csv)}))
    ok(
        registry.call(
            "style.vector",
            {"layer": "gauges", "mode": "graduated", "field": "elev_m", "classes": 3},
        )
    )
    return registry


def test_create_map_builds_a_whole_page(gauges: Any) -> None:
    res = ok(
        gauges.call(
            "layout.create_map",
            {
                "name": "Gauges",
                "title": "Gauges",
                "subtitle": "test",
                "page": "A3",
                "credits": "Data: test",
            },
        )
    )
    data = res["data"]
    assert (data["width_mm"], data["height_mm"]) == (420.0, 297.0)
    assert (
        data["crs"] == "EPSG:32644"
        and data["layers"] == ["gauges"]
        and data["legend_layers"] == ["gauges"]
    )
    ids = {i["id"]: i for i in data["items"]}
    assert set(ids) == {"map", "legend", "scalebar", "north_arrow", "title", "subtitle", "credits"}
    assert ids["legend"]["width"] > 10 and ids["legend"]["height"] > 10  # measured, not 0 x 0
    for item in data["items"]:  # everything on the page
        assert (
            item["x"] >= 0
            and item["x"] + item["width"] <= 420
            and item["y"] + item["height"] <= 297
        )
    from qgis.core import QgsPointXY, QgsProject

    lay = QgsProject.instance().layoutManager().layoutByName("Gauges")
    extent = lay.itemById("map").extent()
    assert extent.contains(QgsPointXY(315500, 3401500))  # Kedarnath is inside the padded frame
    classes = [
        c["label"]
        for c in gauges.call(
            "style.vector",
            {"layer": "gauges", "mode": "graduated", "field": "elev_m", "classes": 3},
        )["data"]["classes"]
    ]
    assert classes[0] == "895 - 1,178"  # labels rounded to the class width


def test_layout_names_and_errors(gauges: Any) -> None:
    ok(gauges.call("layout.create_map", {"name": "A"}))
    assert gauges.call("layout.create_map", {"name": "A"})["error"]["code"] == "already_exists"
    ok(
        gauges.call(
            "layout.create_map",
            {"name": "A", "overwrite": True, "legend": False, "north_arrow": False},
        )
    )
    items = {i["id"] for i in ok(gauges.call("layout.info", {"layout": "A"}))["data"]["items"]}
    assert "legend" not in items and "north_arrow" not in items
    assert [x["name"] for x in gauges.call("layout.list", {})["data"]] == ["A"]
    assert gauges.call("layout.info", {"layout": "B"})["error"]["code"] == "not_found"
    assert (
        gauges.call("layout.create_map", {"name": "C", "layers": ["nope"]})["error"]["code"]
        == "not_found"
    )
    off = gauges.call("layout.add_label", {"layout": "A", "text": "x", "x": 500, "y": 10})
    assert off["error"]["code"] == "invalid_arguments"
    ok(gauges.call("layout.remove", {"layout": "A"}))
    assert gauges.call("layout.list", {})["data"] == []


def test_export_formats_with_preview(gauges: Any, tmp_path: Path) -> None:
    ok(
        gauges.call(
            "layout.create_map",
            {"name": "G", "title": "G", "orientation": "portrait", "grid": True},
        )
    )
    pdf = ok(
        gauges.call("layout.export", {"layout": "G", "path": str(tmp_path / "g.pdf"), "dpi": 150})
    )
    assert pdf["data"]["format"] == "pdf" and pdf["data"]["size_bytes"] > 1000
    assert (tmp_path / "g.pdf").read_bytes()[:4] == b"%PDF"
    assert pdf["images"] and pdf["images"][0]["mime_type"] == "image/png"
    assert pdf["data"]["preview_sent"][1] == 1400  # portrait: height is the long side
    png = ok(
        gauges.call(
            "layout.export",
            {"layout": "G", "path": str(tmp_path / "g.png"), "dpi": 100, "preview": False},
        )
    )
    assert (png["data"]["width_px"], png["data"]["height_px"]) == (827, 1169) and not png.get(
        "images"
    )
    svg = ok(
        gauges.call(
            "layout.export", {"layout": "G", "path": str(tmp_path / "g.svg"), "preview": False}
        )
    )
    assert b"<svg" in (tmp_path / "g.svg").read_bytes()[:500] and svg["data"]["format"] == "svg"
    again = gauges.call("layout.export", {"layout": "G", "path": str(tmp_path / "g.pdf")})
    assert again["error"]["code"] == "already_exists"
    assert gauges.call("layout.export", {"layout": "G", "path": str(tmp_path / "g.docx")})[
        "is_error"
    ]
    assert gauges.call("layout.export", {"layout": "G", "path": str(tmp_path / "x.pdf"), "dpi": 5})[
        "is_error"
    ]


def test_off_page_items_are_warned(gauges: Any, tmp_path: Path) -> None:
    ok(gauges.call("layout.create_map", {"name": "G"}))
    ok(
        gauges.call(
            "layout.add_label", {"layout": "G", "text": "Draft", "x": 280, "y": 5, "width": 40}
        )
    )
    res = ok(
        gauges.call(
            "layout.export",
            {"layout": "G", "path": str(tmp_path / "g.png"), "dpi": 72, "preview": False},
        )
    )
    assert "item_off_page" in codes(res)


def test_basemap_attribution_reaches_the_page(gauges: Any) -> None:
    ok(gauges.call("layers.add_web", {"service": "xyz", "layer": "osm"}))
    res = ok(
        gauges.call(
            "layout.create_map",
            {"name": "B", "layers": ["gauges", "osm"], "credits": "Gauges: test"},
        )
    )
    credits = next(i["text"] for i in res["data"]["items"] if i["id"] == "credits")
    assert "OpenStreetMap" in credits and "Gauges: test" in credits
    assert "attribution_added" in codes(res)
    assert res["data"]["legend_layers"] == ["gauges"]  # tiles are not listed in the legend
