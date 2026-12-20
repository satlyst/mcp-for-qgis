# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Hydrology algorithms (ADR-0018) against cases with exact, known answers.

Real-data validation (Mandakini, benchmark 01) is in docs/research/hydrology-validation.md.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

np = pytest.importorskip("numpy")

CELL = 30.0
ORIGIN = (500000.0, 3400000.0)


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["is_error"] is False, json.dumps(result)[:2000]
    return result


def report(result: dict[str, Any]) -> dict[str, Any]:
    return next(o for o in result["data"]["outputs"] if o["name"] == "REPORT")["value"]


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result["warnings"]}


def utm_wkt() -> str:
    from osgeo import osr

    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    return str(srs.ExportToWkt())


def grid(rows: int, cols: int) -> Any:
    from mcp_for_qgis_host.hydro.grid import make_grid

    return make_grid(rows, cols, (ORIGIN[0], CELL, 0, ORIGIN[1], 0, -CELL), utm_wkt(), {})


def write_tif(path: Path, values: Any, dtype: str = "float32", nodata: float = -9999) -> str:
    from osgeo import gdal

    types = {"float32": gdal.GDT_Float32, "uint8": gdal.GDT_Byte}
    rows, cols = values.shape
    ds = gdal.GetDriverByName("GTiff").Create(str(path), cols, rows, 1, types[dtype])
    ds.SetGeoTransform((ORIGIN[0], CELL, 0, ORIGIN[1], 0, -CELL))
    ds.SetProjection(utm_wkt())
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(nodata)
    band.WriteArray(values)
    ds = None
    return str(path)


def xy(row: float, col: float) -> tuple[float, float]:
    return ORIGIN[0] + (col + 0.5) * CELL, ORIGIN[1] - (row + 0.5) * CELL


def valley(rows: int = 120, cols: int = 81) -> Any:
    """V-shaped valley draining south: side slope 0.10, down-valley slope 0.02."""
    r, c = np.mgrid[0:rows, 0:cols]
    mid = cols // 2
    return 1000 + np.abs(c - mid) * CELL * 0.10 + (rows - 1 - r) * CELL * 0.02


def y_network() -> Any:
    """ESRI D8 codes for river A flowing south along column 25 and river B joining it from the
    east along row 30 (a confluence at row 30, column 25)."""
    k = np.zeros((50, 50), dtype=np.uint8)
    r, c = np.mgrid[0:50, 0:50]
    k[c < 25] = 1  # east, onto river A
    k[c == 25] = 4  # river A: south
    k[(c > 25) & (r < 30)] = 4  # south, onto river B
    k[(c > 25) & (r > 30)] = 64  # north, onto river B
    k[(c > 25) & (r == 30)] = 16  # river B: west
    return k


# ------------------------------------------------------------------------- core algorithms


def test_tilted_plane_directions_and_accumulation() -> None:
    from mcp_for_qgis_host.hydro import flow

    z = np.tile(np.arange(6, 0, -1, dtype=float), (5, 1)) * 10
    valid = np.ones(z.shape, bool)
    fd = flow.d8_directions(z, valid, grid(5, 6))
    assert (fd.codes().reshape(5, 6)[:, :-1] == 1).all()  # all east
    assert (fd.codes().reshape(5, 6)[:, -1] == 0).all()  # east edge drains out
    acc = flow.accumulate(flow.topology(fd.rcv, valid), fd.rcv, np.ones(z.size))
    assert acc.reshape(5, 6)[0].tolist() == [1, 2, 3, 4, 5, 6]


def test_ellipsoidal_cell_areas_sum_to_the_earth() -> None:
    from osgeo import osr

    from mcp_for_qgis_host.hydro.grid import make_grid

    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    g = make_grid(180, 360, (-180.0, 1.0, 0, 90.0, 0, -1.0), srs.ExportToWkt(), {})
    total_km2 = float(g.area.sum()) * 360 / 1e6
    assert total_km2 == pytest.approx(510_065_621.7, rel=1e-6)  # WGS 84 surface area
    assert g.dx[90] == pytest.approx(111_319.5, rel=1e-4)  # 1° of longitude at the equator


@pytest.mark.parametrize("method", ["fill", "breach"])
def test_conditioning_drains_a_pit(method: str) -> None:
    from mcp_for_qgis_host.hydro import flow

    z = np.full((7, 7), 10.0)
    z[3, 3] = 1.0  # a 9 m pit
    z[3, 6] = 5.0  # notch on the east edge
    valid = np.ones(z.shape, bool)
    out, rep = flow.condition(z, valid, grid(7, 7), method=method)
    assert flow.d8_directions(out, valid, grid(7, 7)).sinks.size == 0
    if method == "fill":
        assert out[3, 3] == 10.0  # raised to the spill level, nothing lowered
        assert rep.cells_raised == 1
        assert rep.fill_volume_m3 == pytest.approx(9 * CELL * CELL)
        assert (out >= z).all()
    else:
        assert out[3, 3] == 1.0  # breaching never raises
        assert rep.pits_breached == 1
        assert rep.cells_raised == 0
        assert (out <= z).all()
        assert rep.max_breach_depth == pytest.approx(9.0, abs=1e-4)


def test_breach_depth_limit_falls_back_to_fill() -> None:
    from mcp_for_qgis_host.hydro import flow

    z = np.full((7, 7), 10.0)
    z[3, 3] = 1.0
    valid = np.ones(z.shape, bool)
    out, rep = flow.condition(z, valid, grid(7, 7), method="breach", max_breach_depth=2.0)
    assert rep.breaches_abandoned == 1
    assert rep.pits_breached == 0
    assert out[3, 3] == 10.0


def test_flat_plateau_drains_through_its_only_outlet() -> None:
    from mcp_for_qgis_host.hydro import flow

    z = np.full((9, 9), 20.0)
    z[1:-1, 1:-1] = 10.0
    z[4, 0] = 5.0
    valid = np.ones(z.shape, bool)
    filled, _ = flow.condition(z, valid, grid(9, 9), method="fill")
    fd = flow.d8_directions(filled, valid, grid(9, 9))
    assert fd.sinks.size == 0
    assert fd.flats_resolved > 0
    acc = flow.accumulate(flow.topology(fd.rcv, valid), fd.rcv, np.ones(81))
    assert acc[4 * 9 + 0] == 81  # every cell reaches the notch


def test_mass_balance_d8_dinf_mfd() -> None:
    from mcp_for_qgis_host.hydro import flow

    rng = np.random.default_rng(7)
    z = rng.normal(0, 5, (40, 60)).cumsum(0) + np.arange(60) * 0.5
    valid = np.ones(z.shape, bool)
    valid[15:20, 25:30] = False  # a no-data hole
    g = grid(40, 60)
    zc, _ = flow.condition(z, valid, g)
    fd = flow.d8_directions(zc, valid, g)
    w = np.where(valid, g.cell_area(), 0).ravel()
    acc = flow.accumulate(flow.topology(fd.rcv, valid), fd.rcv, w)
    assert acc[(fd.rcv < 0) & valid.ravel()].sum() == pytest.approx(w.sum(), rel=1e-12)
    for rcv, frac in (flow.dinf_receivers(zc, valid, g, fd), flow.mfd_receivers(zc, valid, g, fd)):
        a = flow.accumulate(flow.topology(rcv, valid), rcv, w, frac)
        terminal = ((rcv >= 0).sum(axis=1) == 0) & valid.ravel()
        assert a[terminal].sum() == pytest.approx(w.sum(), rel=1e-6)


def test_dinf_splits_flow_by_angle() -> None:
    """On a plane sloping 1 east and 0.5 south, D∞ sends 26.57/45 of the flow south-east."""
    from mcp_for_qgis_host.hydro import flow

    r, c = np.mgrid[0:9, 0:9]
    z = 100 - c * CELL * 1.0 - r * CELL * 0.5
    valid = np.ones(z.shape, bool)
    g = grid(9, 9)
    fd = flow.d8_directions(z, valid, g)
    rcv, frac = flow.dinf_receivers(z, valid, g, fd)
    i = 4 * 9 + 4
    shares = {int(t) - i: float(f) for t, f in zip(rcv[i], frac[i], strict=True) if t >= 0}
    to_se = math.degrees(math.atan(0.5)) / 45
    assert shares[9 + 1] == pytest.approx(to_se, rel=1e-6)
    assert shares[1] == pytest.approx(1 - to_se, rel=1e-6)


def test_horn_slope_of_a_plane() -> None:
    from mcp_for_qgis_host.hydro import network

    z = valley()
    tan_b = network.horn_slope(z, np.ones(z.shape, bool), grid(*z.shape))
    assert tan_b[50, 10] == pytest.approx(math.hypot(0.10, 0.02), rel=1e-9)


def test_stream_orders_on_a_known_tree() -> None:
    from mcp_for_qgis_host.hydro.network import Link, Network, _orders, horton_stats

    empty = np.zeros(1, dtype=np.int64)
    # 0 and 1 join into 2; 2 and 3 join into 4 (the outlet). Areas decide Hack's main stream.
    spec = [(2, 1.0), (2, 2.0), (4, 3.5), (4, 1.0), (-1, 5.0)]
    links = [
        Link(i, empty, d, d >= 0, length_m=1000.0, area_km2=a) for i, (d, a) in enumerate(spec)
    ]
    for link in links:
        if link.down >= 0:
            links[link.down].up.append(link.id)
    _orders(links)
    assert [link.strahler for link in links] == [1, 1, 2, 1, 2]
    assert [link.shreve for link in links] == [1, 1, 2, 1, 3]
    assert [link.hack for link in links] == [2, 1, 1, 2, 1]
    stats, _ = horton_stats(Network(links, empty, empty, [4]))
    assert [(s.order, s.streams, s.links) for s in stats] == [(1, 3, 3), (2, 1, 2)]
    assert stats[0].bifurcation_ratio == 3


def test_y_network_orders_snapping_and_confluence_warning() -> None:
    from mcp_for_qgis_host.hydro import flow, network
    from mcp_for_qgis_host.hydro.analysis import Model, OutletPoint, Report, resolve_outlets

    k = y_network()
    valid = np.ones(k.shape, bool)
    model = Model(flow.directions_from_codes(k, valid), grid(50, 50))
    net = network.extract_network(model.fd, model.topo, model.area_km2, 0.05, model.grid)
    by_order = sorted((link.strahler, link.shreve) for link in net.links)
    assert by_order == [(1, 1), (1, 1), (2, 2)]
    # just above the confluence on river A; max_area jumps below it
    rep = Report()
    x, y = xy(28, 25)
    (outlet,) = resolve_outlets(
        model, [OutletPoint("A", x, y)], radius_m=4 * CELL, mode="max_area", stream_km2=0.05,
        report=rep,
    )  # fmt: skip
    assert outlet.cell // 50 > 30  # below the confluence
    assert "outlet_near_confluence" in {w["code"] for w in rep.warnings}
    rep = Report()
    (outlet,) = resolve_outlets(
        model, [OutletPoint("A", x, y)], radius_m=4 * CELL, mode="nearest_stream",
        stream_km2=0.05, report=rep,
    )  # fmt: skip
    assert outlet.cell == 28 * 50 + 25  # stays on river A
    assert "outlet_other_river" in {w["code"] for w in rep.warnings}


def test_hand_in_a_v_valley_is_distance_times_side_slope() -> None:
    from mcp_for_qgis_host.hydro import flow, network

    z = valley()
    valid = np.ones(z.shape, bool)
    g = grid(*z.shape)
    fd = flow.d8_directions(z, valid, g)
    topo = flow.topology(fd.rcv, valid)
    area = network.d8_area(fd, topo, g)
    hand, _, reached = network.hand(fd, topo, z, area >= 0.5, g)
    row = hand.reshape(z.shape)[60]
    assert reached.reshape(z.shape)[60].all()
    assert row[40 - 5 : 40 + 6].tolist() == pytest.approx([15, 12, 9, 6, 3, 0, 3, 6, 9, 12, 15])


def test_d8_encodings_round_trip_and_wrong_encoding_is_refused() -> None:
    from mcp_for_qgis_host.hydro import flow
    from mcp_for_qgis_protocol import ToolError

    k = y_network()
    valid = np.ones(k.shape, bool)
    esri = flow.directions_from_codes(k, valid)
    for name in ("grass", "taudem"):
        other = esri.codes(name).reshape(k.shape)
        assert (flow.directions_from_codes(other, valid, name).rcv == esri.rcv).all()
    with pytest.raises(ToolError, match="taudem D8 codes"):
        flow.directions_from_codes(k, valid, "taudem")


def test_drop_test_and_kirpich() -> None:
    from mcp_for_qgis_host.hydro import network

    t, n1, n2 = network.drop_test({1: [10.0, 12.0, 11.0], 2: [11.0, 13.0], 3: [9.0]})
    assert (n1, n2) == (3, 3)
    assert abs(t) < 2
    assert network.kirpich_minutes(1000, 0.05) == pytest.approx(0.0195 * 1000**0.77 * 0.05**-0.385)
    hi, curve = network.hypsometry(np.array([0.0, 1.0, 2.0, 3.0]), np.ones(4))
    assert hi == pytest.approx(0.5)
    assert curve[0] == (0.0, 1.0)


def test_smoothed_length_removes_d8_stair_steps() -> None:
    from mcp_for_qgis_host.hydro import network

    g = grid(100, 100)
    # a staircase along a 26.6° line: E, SE, E, SE, ...
    cells = [((i + 1) // 2) * 100 + i for i in range(60)]
    true_len = math.hypot(59 * CELL, 29.5 * CELL)
    assert network.smoothed_length(g, cells) == pytest.approx(true_len, rel=0.02)


# ------------------------------------------------------------- through processing.run


def test_hydrology_algorithms_are_searchable(registry: Any) -> None:
    for query, alg in (
        ("strahler stream order", "mcp_for_qgis:hydro_streams"),
        ("watershed catchment", "mcp_for_qgis:hydro_watershed"),
        ("longest flow path", "mcp_for_qgis:hydro_flow_paths"),
        ("height above nearest drainage", "mcp_for_qgis:hydro_hand"),
        ("topographic wetness index", "mcp_for_qgis:hydro_terrain_indices"),
    ):
        found = ok(registry.call("processing.search", {"query": query, "limit": 5}))["data"]
        assert alg in [a["id"] for a in found], (query, [a["id"] for a in found])


def test_basin_analysis_on_a_valley(registry: Any, project: Any, tmp_path: Path) -> None:
    dem = write_tif(tmp_path / "dem.tif", valley())
    x, y = xy(117.7, 39.4)
    (tmp_path / "outlet.csv").write_text(f"id,x,y\nA,{x},{y}\n")
    ok(registry.call("layers.add", {"source": dem, "name": "dem"}))
    ok(
        registry.call(
            "layers.add",
            {"source": str(tmp_path / "outlet.csv"), "name": "outlet", "crs": "EPSG:32644",
             "x_field": "x", "y_field": "y"},
        )
    )  # fmt: skip
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "mcp_for_qgis:hydro_basin_analysis",
                "parameters": {
                    "DEM": "dem", "OUTLETS": "outlet", "ID_FIELD": "id", "SNAP_RADIUS": 100,
                    "THRESHOLD": 0.5, "DIRECTION": str(tmp_path / "d8.tif"),
                },
            },
        )
    )  # fmt: skip
    rep = report(res)
    (catchment,) = rep["catchments"]
    assert catchment["area_km2"] == pytest.approx(120 * 81 * 0.0009, rel=1e-6)
    # the synthetic valley is cut by the DEM's edges: flagged, critically
    assert "catchment_contaminated" in codes(res)
    assert any(w["severity"] == "critical" for w in res["warnings"])
    (morph,) = rep["morphometry"]
    assert morph["hypsometric_integral"] == pytest.approx(0.5, abs=0.01)
    assert morph["max_strahler_order"] == 1
    assert rep["max_strahler_order"] == 1
    names = {o["name"]: o for o in res["data"]["outputs"]}
    assert names["CATCHMENTS"]["feature_count"] == 1
    assert names["STREAMS"]["feature_count"] == 1
    assert names["FLOW_PATHS"]["feature_count"] == 2
    # the D8 raster is reusable and tagged
    from osgeo import gdal

    assert gdal.Open(str(tmp_path / "d8.tif")).GetMetadataItem("MCP_FOR_QGIS_D8") == "esri"


def test_watershed_nesting_tiles_and_overlaps(registry: Any, project: Any, tmp_path: Path) -> None:
    d8 = write_tif(tmp_path / "d8.tif", y_network(), dtype="uint8", nodata=255)
    pts = [("down", *xy(49, 25)), ("tributary", *xy(30, 26))]
    (tmp_path / "o.csv").write_text("id,x,y\n" + "".join(f"{i},{x},{y}\n" for i, x, y in pts))
    ok(
        registry.call(
            "layers.add",
            {"source": str(tmp_path / "o.csv"), "name": "o", "crs": "EPSG:32644",
             "x_field": "x", "y_field": "y"},
        )
    )  # fmt: skip
    areas = {}
    for nesting in ("exclusive", "full"):
        res = ok(
            registry.call(
                "processing.run",
                {
                    "algorithm": "mcp_for_qgis:hydro_watershed",
                    "parameters": {"DIRECTION": d8, "OUTLETS": "o", "ID_FIELD": "id",
                                   "NESTING": nesting, "THRESHOLD": 0.02},
                    "add_to_project": False,
                },
            )
        )  # fmt: skip
        areas[nesting] = {c["outlet"]: c["area_km2"] for c in report(res)["catchments"]}
    total = 50 * 50 * 0.0009
    assert areas["full"]["down"] == pytest.approx(total)
    assert areas["exclusive"]["down"] + areas["exclusive"]["tributary"] == pytest.approx(total)
    assert areas["full"]["tributary"] == pytest.approx(areas["exclusive"]["tributary"])


def test_hydro_errors_name_the_fix(registry: Any, project: Any, tmp_path: Path) -> None:
    d8 = write_tif(tmp_path / "d8.tif", y_network(), dtype="uint8", nodata=255)
    res = registry.call(
        "processing.run",
        {
            "algorithm": "mcp_for_qgis:hydro_flow_length",
            "parameters": {"DIRECTION": d8, "D8_ENCODING": "taudem"},
        },
    )
    assert res["is_error"] is True
    assert "D8_ENCODING" in res["error"]["message"]


def test_thiessen_weights_for_symmetric_gauges(registry: Any, project: Any, tmp_path: Path) -> None:
    (tmp_path / "c.csv").write_text(
        'id,wkt\nC,"POLYGON((500000 3400000, 502000 3400000, 502000 3401000, 500000 3401000, '
        '500000 3400000))"\n'
    )
    (tmp_path / "g.csv").write_text("id,x,y,mm\nW,500500,3400500,10\nE,501500,3400500,30\n")
    for name, extra in (("c", {"wkt_field": "wkt"}), ("g", {"x_field": "x", "y_field": "y"})):
        ok(
            registry.call(
                "layers.add",
                {"source": str(tmp_path / f"{name}.csv"), "name": name, "crs": "EPSG:32644",
                 **extra},
            )
        )  # fmt: skip
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "mcp_for_qgis:hydro_areal_precipitation",
                "parameters": {"CATCHMENTS": "c", "ID_FIELD": "id", "GAUGES": "g",
                               "VALUE_FIELD": "mm", "METHOD": "thiessen"},
                "add_to_project": False,
            },
        )
    )  # fmt: skip
    (row,) = report(res)["areal_precipitation"]
    assert row["mean"] == pytest.approx(20.0, rel=1e-6)
    assert json.loads(row["weights"]) == pytest.approx({"0": 0.5, "1": 0.5}, rel=1e-3)


# ------------------------------------------------------------------- audited defects


def test_dem_values_are_read_with_the_bands_scale_and_offset(tmp_path: Path) -> None:
    from osgeo import gdal

    from mcp_for_qgis_host.hydro.grid import read_raster
    from mcp_for_qgis_host.hydro.precip import raster_mean

    stored = np.array([[100, 150], [-32768, 0]], dtype=np.int16)
    ds = gdal.GetDriverByName("GTiff").Create(str(tmp_path / "s.tif"), 2, 2, 1, gdal.GDT_Int16)
    ds.SetGeoTransform((ORIGIN[0], CELL, 0, ORIGIN[1], 0, -CELL))
    ds.SetProjection(utm_wkt())
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(-32768)
    band.SetScale(0.1)
    band.SetOffset(500.0)
    band.WriteArray(stored)
    ds = None
    values, valid, _ = read_raster(str(tmp_path / "s.tif"))
    assert valid.tolist() == [[True, True], [False, True]]  # no-data is tested on stored values
    assert values[valid].tolist() == pytest.approx([510.0, 515.0, 500.0])

    from qgis.core import QgsGeometry, QgsRectangle

    box = QgsRectangle(ORIGIN[0], ORIGIN[1] - 2 * CELL, ORIGIN[0] + 2 * CELL, ORIGIN[1])
    mean, cells, _ = raster_mean(QgsGeometry.fromRect(box), str(tmp_path / "s.tif"))
    assert cells == 3
    assert mean == pytest.approx((510 + 515 + 500) / 3)


def test_no_cell_reaching_the_threshold_is_an_empty_network() -> None:
    from mcp_for_qgis_host.hydro import flow, network

    z = np.tile(np.arange(6, 0, -1, dtype=float), (5, 1)) * 10
    valid = np.ones(z.shape, bool)
    g = grid(5, 6)
    fd = flow.d8_directions(z, valid, g)
    topo = flow.topology(fd.rcv, valid)
    area = network.d8_area(fd, topo, g)
    net = network.extract_network(fd, topo, area, 1000.0, g)
    assert net.links == []
    assert net.outlets == []
    assert not net.stream_mask.any()


def test_threshold_above_every_cell_fails_or_warns_cleanly(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    dem = write_tif(tmp_path / "dem.tif", valley())
    x, y = xy(117.7, 39.4)
    (tmp_path / "outlet.csv").write_text(f"id,x,y\nA,{x},{y}\n")
    ok(registry.call("layers.add", {"source": dem, "name": "dem"}))
    ok(
        registry.call(
            "layers.add",
            {"source": str(tmp_path / "outlet.csv"), "name": "outlet", "crs": "EPSG:32644",
             "x_field": "x", "y_field": "y"},
        )
    )  # fmt: skip
    d8 = str(tmp_path / "d8.tif")
    ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "mcp_for_qgis:hydro_flow",
                "parameters": {"DEM": "dem", "DIRECTION": d8,
                               "ACCUMULATION": str(tmp_path / "acc.tif")},
                "add_to_project": False,
            },
        )
    )  # fmt: skip
    res = registry.call(
        "processing.run",
        {
            "algorithm": "mcp_for_qgis:hydro_streams",
            "parameters": {"DIRECTION": d8, "THRESHOLD": 5000},
            "add_to_project": False,
        },
    )
    assert res["is_error"] is True
    assert "no streams" in res["error"]["message"]
    assert "THRESHOLD" in json.dumps(res["error"])
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "mcp_for_qgis:hydro_stream_threshold",
                "parameters": {"DIRECTION": d8, "DEM": "dem", "THRESHOLDS": "5000"},
                "add_to_project": False,
            },
        )
    )
    assert report(res)["table"] == []
    assert "no_threshold_passed" in codes(res)
    res = ok(
        registry.call(
            "processing.run",
            {
                "algorithm": "mcp_for_qgis:hydro_basin_analysis",
                "parameters": {"DEM": "dem", "OUTLETS": "outlet", "ID_FIELD": "id",
                               "SNAP_RADIUS": 0, "THRESHOLD": 5000},
                "add_to_project": False,
            },
        )
    )  # fmt: skip
    assert "no_streams" in codes(res)
    assert "STREAMS" not in {o["name"] for o in res["data"]["outputs"]}


def pitted() -> Any:
    z = np.full((7, 7), 10.0)
    z[3, 3] = 1.0  # a 9 m pit
    z[3, 6] = 5.0  # notch on the east edge
    return z


def test_unconditioned_output_is_not_tagged_as_conditioned(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    from osgeo import gdal

    from mcp_for_qgis_host.hydro.analysis import CONDITIONED_KEY

    dem = write_tif(tmp_path / "dem.tif", pitted())
    outputs = {}
    for cond in ("none", "fill"):
        outputs[cond] = str(tmp_path / f"dem_{cond}.tif")
        registry.call(
            "processing.run",
            {
                "algorithm": "mcp_for_qgis:hydro_flow",
                "parameters": {"DEM": dem, "CONDITION": cond,
                               "DIRECTION": str(tmp_path / f"d8_{cond}.tif"),
                               "ACCUMULATION": str(tmp_path / f"acc_{cond}.tif"),
                               "CONDITIONED_DEM": outputs[cond]},
                "add_to_project": False,
            },
        )  # fmt: skip
    assert gdal.Open(outputs["none"]).GetMetadataItem(CONDITIONED_KEY) is None
    assert gdal.Open(outputs["fill"]).GetMetadataItem(CONDITIONED_KEY) == "fill"


@pytest.mark.parametrize("tag", ["none", "", "fill"])
def test_conditioned_tag_is_trusted_only_when_the_dem_drains(tag: str) -> None:
    from mcp_for_qgis_host.hydro.analysis import CONDITIONED_KEY, Report, flow_from_dem
    from mcp_for_qgis_host.hydro.flow import Monitor

    # "none"/"" never meant conditioned; "fill" on a DEM with a pit is a stale tag (the tag
    # survives clipping and warping). Either way the pit must be conditioned away.
    z = pitted()
    valid = np.ones(z.shape, bool)
    g = grid(7, 7)
    g.metadata[CONDITIONED_KEY] = tag
    rep = Report()
    zc, fd = flow_from_dem(z, valid, g, condition="fill", report=rep, mon=Monitor())
    assert fd.sinks.size == 0
    assert zc[3, 3] == 10.0
    assert rep.data["conditioning"]["method"] == "fill"
    assert ("conditioned_tag_stale" in {w["code"] for w in rep.warnings}) == (tag == "fill")


def test_conditioned_tag_on_a_draining_dem_skips_conditioning() -> None:
    from mcp_for_qgis_host.hydro import flow
    from mcp_for_qgis_host.hydro.analysis import CONDITIONED_KEY, Report, flow_from_dem

    z = pitted()
    valid = np.ones(z.shape, bool)
    g = grid(7, 7)
    filled, _ = flow.condition(z, valid, g, method="fill")
    g.metadata[CONDITIONED_KEY] = "fill"
    rep = Report()
    zc, fd = flow_from_dem(filled, valid, g, condition="breach", report=rep, mon=flow.Monitor())
    assert zc is filled
    assert fd.sinks.size == 0
    assert rep.data["conditioning"]["method"].startswith("skipped")
    assert rep.warnings == []


def test_breach_length_limit_shorter_than_a_cell_is_still_a_limit() -> None:
    from mcp_for_qgis_host.hydro import flow

    z = np.full((9, 9), 10.0)
    z[4, 4] = 1.0  # the breach to any edge is several 30 m cells long
    valid = np.ones(z.shape, bool)
    out, rep = flow.condition(z, valid, grid(9, 9), method="breach", max_breach_length=10.0)
    assert rep.breaches_abandoned == 1
    assert rep.pits_breached == 0
    assert out[4, 4] == 10.0  # filled instead
