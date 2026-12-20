# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Mean areal precipitation over catchments: Thiessen, arithmetic mean, IDW or a raster."""

from __future__ import annotations

import json
import math
from typing import Any

import numpy as np
from qgis.core import Qgis, QgsProcessingParameterFeatureSource, QgsProcessingParameterField

from mcp_for_qgis_host.hydro import qgis_io as io
from mcp_for_qgis_host.hydro.analysis import Report, r
from mcp_for_qgis_host.hydro.flow import Monitor
from mcp_for_qgis_host.hydro.grid import read_raster
from mcp_for_qgis_host.hydro.provider import HydroAlgorithm, Run, write_table
from mcp_for_qgis_protocol import ToolError

METHODS = ["thiessen", "arithmetic", "idw", "raster"]
IDW_SAMPLES = 120  # per side of the catchment's bounding box


class ArealPrecipitation(HydroAlgorithm):
    ID = "hydro_areal_precipitation"
    NAME = "Mean areal precipitation over catchments"
    TAGS = (
        "hydrology,rainfall,precipitation,thiessen,voronoi,areal rainfall,basin rainfall,"
        "idw,gauge,catchment average"
    )
    HELP = (
        "Mean precipitation depth over each catchment polygon from rain gauges (points with a "
        "value field) or a rainfall raster: thiessen (Thiessen 1911 polygons of all gauges, "
        "clipped to the catchment, area-weighted; the weights are reported), arithmetic (gauges "
        "inside the catchment), idw (inverse-distance weighting on a grid inside the catchment) "
        "or raster (area-weighted mean of the cells inside). Areas are ellipsoidal; volume = "
        "depth x area (1 mm over 1 km² = 1,000 m³ when depths are in mm)."
    )

    def define(self) -> None:
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                "CATCHMENTS", "Catchments", [Qgis.ProcessingSourceType.VectorPolygon]
            )
        )
        self.p_field("ID_FIELD", "Catchment id field (default: feature id)", "CATCHMENTS")
        self.p_points("GAUGES", "Rain gauges", optional=True)
        self.addParameter(
            QgsProcessingParameterField(
                "VALUE_FIELD",
                "Gauge value field (e.g. mm)",
                None,
                "GAUGES",
                Qgis.ProcessingFieldParameterDataType.Numeric,
                optional=True,
            )
        )
        self.p_raster("RAINFALL", "Rainfall raster (raster method)", optional=True)
        self.p_enum("METHOD", "Method", METHODS)
        self.p_number("IDW_POWER", "IDW power", 2.0, minimum=0.1)
        self.p_sink("OUTPUT", "Areal precipitation table", "table")

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        from qgis.core import QgsCoordinateTransform, QgsGeometry

        method = self.enum(p, "METHOD", METHODS, ctx)
        source = self.parameterAsSource(p, "CATCHMENTS", ctx)
        if source is None:
            raise ToolError("CATCHMENTS: no polygon layer given.", code="invalid_arguments")
        crs = source.sourceCrs()
        da = io.measurer(crs, ctx)
        id_field = self.text(p, "ID_FIELD", ctx)
        catchments = []
        for feat in source.getFeatures():
            geom = feat.geometry()
            if geom is not None and not geom.isEmpty():
                catchments.append((feat[id_field] if id_field else feat.id(), geom))
        if not catchments:
            raise ToolError("CATCHMENTS has no polygons.", code="invalid_arguments")
        gauges: list[tuple[float, float, float]] = []
        if method != "raster":
            gauges = self._gauges(p, ctx, crs, rep)
        rows = []
        for n, (ident, geom) in enumerate(catchments):
            mon(n / len(catchments))
            area_m2 = da.measureArea(geom)
            if method == "thiessen":
                mean, used, weights = thiessen(geom, gauges, da, area_m2)
            elif method == "arithmetic":
                mean, used, weights = arithmetic(geom, gauges)
            elif method == "idw":
                mean, used, weights = idw(geom, gauges, crs, self.num(p, "IDW_POWER", ctx))
            else:
                path, rcrs = io.raster_source(self, p, "RAINFALL", ctx)
                g = QgsGeometry(geom)
                g.transform(QgsCoordinateTransform(crs, rcrs, ctx.transformContext()))
                mean, used, weights = raster_mean(g, path)
            if mean is None:
                rep.warn(
                    "no_rainfall",
                    f"Catchment {ident}: no gauge or cell contributes, so no mean is given.",
                    catchment=str(ident),
                )
            elif method == "arithmetic" and used < 3:
                rep.warn(
                    "few_gauges",
                    f"Catchment {ident}: the mean is from only {used} gauge(s) inside it; "
                    "Thiessen or IDW use gauges outside too.",
                    catchment=str(ident),
                    gauges=used,
                )
            rows.append(
                {
                    "catchment": ident,
                    "method": method,
                    "mean": r(mean, 3),
                    "area_km2": r(area_m2 / 1e6, 4),
                    "volume_m3_if_mm": r(mean / 1000 * area_m2, 1) if mean is not None else None,
                    "contributors": used,
                    "weights": json.dumps(weights)[:5000],
                }
            )
        rep.data["areal_precipitation"] = rows
        spec = [
            ("catchment", "string"),
            ("method", "string"),
            ("mean", "double"),
            ("area_km2", "double"),
            ("volume_m3_if_mm", "double"),
            ("contributors", "int"),
            ("weights", "string"),
        ]
        return {"OUTPUT": write_table(Run(self, p, ctx, crs, rep), "OUTPUT", rows, spec)}

    def _gauges(
        self, p: dict[str, Any], ctx: Any, crs: Any, rep: Report
    ) -> list[tuple[float, float, float]]:
        from qgis.core import QgsCoordinateTransform

        source = self.parameterAsSource(p, "GAUGES", ctx)
        field = self.text(p, "VALUE_FIELD", ctx)
        if source is None or not field:
            raise ToolError(
                "GAUGES and VALUE_FIELD are needed for this method.",
                code="invalid_arguments",
                hint="Or use METHOD raster with a RAINFALL raster.",
            )
        transform = QgsCoordinateTransform(source.sourceCrs(), crs, ctx.transformContext())
        seen: set[tuple[float, float]] = set()
        out = []
        skipped = 0
        for feat in source.getFeatures():
            geom = feat.geometry()
            value = feat[field]
            try:
                v = float(value)
            except (TypeError, ValueError):
                skipped += 1
                continue
            if geom is None or geom.isEmpty() or not math.isfinite(v):
                skipped += 1
                continue
            geom.transform(transform)
            pt = geom.asPoint() if not geom.isMultipart() else geom.asMultiPoint()[0]
            key = (round(pt.x(), 9), round(pt.y(), 9))
            if key in seen:
                skipped += 1
                continue
            seen.add(key)
            out.append((pt.x(), pt.y(), v))
        if skipped:
            rep.warn(
                "gauges_skipped",
                f"{skipped} gauge(s) skipped: no value, no geometry or a duplicate location.",
                gauges=skipped,
            )
        if not out:
            raise ToolError("No gauge has a usable value.", code="invalid_arguments")
        return out


def thiessen(
    geom: Any, gauges: list[tuple[float, float, float]], da: Any, area_m2: float
) -> tuple[float | None, int, dict[str, float]]:
    """Area-weighted mean over Thiessen (Voronoi) cells clipped to the catchment."""
    from qgis.core import QgsGeometry, QgsPointXY, QgsRectangle

    if len(gauges) == 1:
        return gauges[0][2], 1, {"0": 1.0}
    pts = [QgsPointXY(x, y) for x, y, _ in gauges]
    box = geom.boundingBox()
    for pt in pts:
        box.combineExtentWith(pt.x(), pt.y())
    pad = max(box.width(), box.height()) or 1.0
    extent = QgsRectangle(
        box.xMinimum() - pad, box.yMinimum() - pad, box.xMaximum() + pad, box.yMaximum() + pad
    )
    cells = QgsGeometry.fromMultiPointXY(pts).voronoiDiagram(
        QgsGeometry.fromRect(extent), 0.0, False
    )
    weights: dict[str, float] = {}
    total = 0.0
    for cell in cells.asGeometryCollection():
        part = cell.intersection(geom)
        if part.isEmpty():
            continue
        for i, pt in enumerate(pts):
            if cell.contains(QgsGeometry.fromPointXY(pt)):
                w = da.measureArea(part) / area_m2 if area_m2 else 0.0
                if w > 0:
                    weights[str(i)] = round(w, 6)
                    total += w * gauges[i][2]
                break
    if not weights:
        return None, 0, {}
    norm = sum(weights.values())
    return total / norm, len(weights), weights


def arithmetic(
    geom: Any, gauges: list[tuple[float, float, float]]
) -> tuple[float | None, int, dict[str, float]]:
    """Mean of the gauges inside the catchment."""
    from qgis.core import QgsGeometry, QgsPointXY

    inside = [
        (i, v)
        for i, (x, y, v) in enumerate(gauges)
        if geom.contains(QgsGeometry.fromPointXY(QgsPointXY(x, y)))
    ]
    if not inside:
        return None, 0, {}
    w = 1 / len(inside)
    return (
        sum(v for _, v in inside) / len(inside),
        len(inside),
        {str(i): round(w, 6) for i, _ in inside},
    )


def idw(
    geom: Any, gauges: list[tuple[float, float, float]], crs: Any, power: float
) -> tuple[float | None, int, dict[str, float]]:
    """IDW on a regular grid of points inside the catchment, then their (area-)weighted mean."""
    from qgis.core import QgsGeometry, QgsPointXY

    box = geom.boundingBox()
    xs = np.linspace(box.xMinimum(), box.xMaximum(), IDW_SAMPLES + 2)[1:-1]
    ys = np.linspace(box.yMinimum(), box.yMaximum(), IDW_SAMPLES + 2)[1:-1]
    engine = QgsGeometry.createGeometryEngine(geom.constGet())
    engine.prepareGeometry()
    sample = [
        (x, y)
        for y in ys
        for x in xs
        if engine.contains(QgsGeometry.fromPointXY(QgsPointXY(x, y)).constGet())
    ]
    if not sample:
        c = geom.pointOnSurface().asPoint()
        sample = [(c.x(), c.y())]
    sx = np.array([s[0] for s in sample])
    sy = np.array([s[1] for s in sample])
    gx = np.array([g[0] for g in gauges])
    gy = np.array([g[1] for g in gauges])
    gv = np.array([g[2] for g in gauges])
    if crs.isGeographic():
        lat = np.radians(sy)[:, None]
        dx = np.radians(sx[:, None] - gx[None, :]) * 6371008.8 * np.cos(lat)
        dy = np.radians(sy[:, None] - gy[None, :]) * 6371008.8
        area_w = np.cos(np.radians(sy))
    else:
        dx = sx[:, None] - gx[None, :]
        dy = sy[:, None] - gy[None, :]
        area_w = np.ones(sx.size)
    d = np.hypot(dx, dy)
    exact = d < 1e-6
    w = 1 / np.power(np.maximum(d, 1e-6), power)
    w[exact.any(axis=1)] = exact[exact.any(axis=1)].astype(float)
    w /= w.sum(axis=1, keepdims=True)
    values = w @ gv
    mean = float((values * area_w).sum() / area_w.sum())
    share = (w * area_w[:, None]).sum(axis=0) / area_w.sum()
    weights = {str(i): round(float(s), 6) for i, s in enumerate(share) if s >= 1e-4}
    return mean, len(gauges), weights


def raster_mean(geom: Any, path: str) -> tuple[float | None, int, dict[str, float]]:
    """Area-weighted mean of the raster cells whose centres fall inside the polygon."""
    from osgeo import gdal, ogr, osr

    values, valid, grid = read_raster(path)
    box = geom.boundingBox()
    t = grid.transform
    c1 = max(0, math.floor((box.xMinimum() - t[0]) / t[1]))
    c2 = min(grid.cols, math.ceil((box.xMaximum() - t[0]) / t[1]) + 1)
    r1 = max(0, math.floor((box.yMaximum() - t[3]) / t[5]))
    r2 = min(grid.rows, math.ceil((box.yMinimum() - t[3]) / t[5]) + 1)
    if c2 <= c1 or r2 <= r1:
        return None, 0, {}
    mem = gdal.GetDriverByName("MEM").Create("", c2 - c1, r2 - r1, 1, gdal.GDT_Byte)
    mem.SetGeoTransform((t[0] + c1 * t[1], t[1], 0, t[3] + r1 * t[5], 0, t[5]))
    mem.SetProjection(grid.wkt)
    driver = ogr.GetDriverByName("Memory") or ogr.GetDriverByName("MEM")
    vec = driver.CreateDataSource("mcp_for_qgis")
    srs = osr.SpatialReference()
    srs.ImportFromWkt(grid.wkt)
    layer = vec.CreateLayer("p", srs=srs, geom_type=ogr.wkbMultiPolygon)
    feat = ogr.Feature(layer.GetLayerDefn())
    feat.SetGeometry(ogr.CreateGeometryFromWkt(geom.asWkt()))
    layer.CreateFeature(feat)
    gdal.RasterizeLayer(mem, [1], layer, burn_values=[1])
    inside = mem.GetRasterBand(1).ReadAsArray().astype(bool)
    sub = values[r1:r2, c1:c2]
    ok = inside & valid[r1:r2, c1:c2]
    if not ok.any():
        return None, 0, {}
    area = np.repeat(grid.area[r1:r2, None], c2 - c1, axis=1)
    mean = float((sub[ok] * area[ok]).sum() / area[ok].sum())
    return mean, int(ok.sum()), {}
