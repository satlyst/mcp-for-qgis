# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""QGIS side of the hydrology algorithms: parameters, feature sinks and polygons."""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_host.hydro.analysis import OutletPoint
from mcp_for_qgis_host.hydro.grid import Array, Grid
from mcp_for_qgis_protocol import ToolError


def field(name: str, kind: str) -> Any:
    """A ``QgsField`` of kind ``int``, ``double``, ``string`` or ``bool``."""
    from qgis.core import QgsField
    from qgis.PyQt.QtCore import QMetaType

    names = {"int": "Int", "double": "Double", "string": "QString", "bool": "Bool"}
    return QgsField(name, enum(QMetaType, "Type", names[kind]))


def fields(spec: list[tuple[str, str]]) -> Any:
    """A ``QgsFields`` from (name, kind) pairs."""
    from qgis.core import QgsFields

    out = QgsFields()
    for name, kind in spec:
        out.append(field(name, kind))
    return out


def wkb(name: str) -> Any:
    """``Qgis.WkbType.<name>`` (Point, LineString, Polygon, MultiPolygon, NoGeometry)."""
    from qgis.core import Qgis

    return getattr(Qgis.WkbType, name)


def fast_insert() -> Any:
    """The sink flag for fast inserts (QGIS 3 and 4)."""
    from qgis.core import QgsFeatureSink

    return enum(QgsFeatureSink, "Flag", "FastInsert")


def add_feature(sink: Any, flds: Any, attrs: list[Any], geometry: Any = None) -> None:
    """Add one feature with attributes (and geometry) to a sink."""
    from qgis.core import QgsFeature

    feat = QgsFeature(flds)
    if geometry is not None:
        feat.setGeometry(geometry)
    feat.setAttributes([_qvalue(a) for a in attrs])
    sink.addFeature(feat, fast_insert())


def _qvalue(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, float) and math.isnan(value):  # NaN -> NULL
        return None
    return value


def raster_source(alg: Any, parameters: dict[str, Any], name: str, context: Any) -> tuple[str, Any]:
    """Local file and CRS of a raster parameter (GDAL rasters only)."""
    from mcp_for_qgis_host.processing_params import layer_file

    layer = alg.parameterAsRasterLayer(parameters, name, context)
    if layer is None:
        raise ToolError(f"{name}: no raster given.", code="invalid_arguments")
    if layer.providerType() != "gdal":
        raise ToolError(
            f"{name}: '{layer.name()}' is not a file raster ({layer.providerType()}).",
            code="invalid_arguments",
            hint="Save it as a GeoTIFF first (layers.export).",
        )
    return layer_file(layer), layer.crs()


def output_path(alg: Any, parameters: dict[str, Any], name: str, context: Any) -> str | None:
    """Destination of an output, or ``None`` when an optional output was not requested."""
    if parameters.get(name) in (None, ""):
        return None
    path = alg.parameterAsOutputLayer(parameters, name, context)
    return str(path) if path else None


def outlet_points(
    alg: Any,
    parameters: dict[str, Any],
    context: Any,
    crs: Any,
    *,
    id_field: str | None = None,
    expected_field: str | None = None,
    name: str = "OUTLETS",
) -> list[OutletPoint]:
    """Points of a vector parameter, transformed to ``crs``."""
    from qgis.core import QgsCoordinateTransform

    source = alg.parameterAsSource(parameters, name, context)
    if source is None:
        raise ToolError(f"{name}: no point layer given.", code="invalid_arguments")
    transform = QgsCoordinateTransform(source.sourceCrs(), crs, context.transformContext())
    out: list[OutletPoint] = []
    for feat in source.getFeatures():
        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            continue
        geom.transform(transform)
        pt = geom.centroid().asPoint() if not geom.isMultipart() else geom.asMultiPoint()[0]
        ident: Any = feat[id_field] if id_field else feat.id()
        expected = None
        if expected_field:
            value = feat[expected_field]
            try:
                expected = float(value)
            except (TypeError, ValueError):
                expected = None
        out.append(OutletPoint(_qvalue(ident), pt.x(), pt.y(), expected))
    if not out:
        raise ToolError(f"{name}: the layer has no points.", code="invalid_arguments")
    return out


def polygons_by_label(labels: Array, grid: Grid) -> dict[int, Any]:
    """One (multi)polygon per positive label, traced with 8-connectivity like D8 flow."""
    from osgeo import gdal, ogr
    from qgis.core import QgsGeometry

    mem = gdal.GetDriverByName("MEM").Create("", grid.cols, grid.rows, 1, gdal.GDT_Int32)
    mem.SetGeoTransform(grid.transform)
    mem.SetProjection(grid.wkt)
    band = mem.GetRasterBand(1)
    band.WriteArray(labels.reshape(grid.rows, grid.cols).astype(np.int32))
    band.SetNoDataValue(0)
    driver = ogr.GetDriverByName("Memory") or ogr.GetDriverByName("MEM")
    vec = driver.CreateDataSource("mcp_for_qgis")
    layer = vec.CreateLayer("polygons", geom_type=ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("label", ogr.OFTInteger))
    gdal.Polygonize(band, band.GetMaskBand(), layer, 0, ["8CONNECTED=8"])
    parts: dict[int, list[Any]] = {}
    for feat in layer:
        geom = QgsGeometry.fromWkt(feat.GetGeometryRef().ExportToWkt())
        parts.setdefault(int(feat.GetField(0)), []).append(geom)
    out: dict[int, Any] = {}
    for label, geoms in parts.items():
        merged = QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else geoms[0]
        if not merged.isGeosValid():
            merged = merged.makeValid()
        out[label] = merged
    return out


def measurer(crs: Any, context: Any) -> Any:
    """A ``QgsDistanceArea`` on the CRS's ellipsoid (areas in m², lengths in m)."""
    from qgis.core import QgsDistanceArea

    da = QgsDistanceArea()
    da.setSourceCrs(crs, context.transformContext())
    da.setEllipsoid(crs.ellipsoidAcronym() or "EPSG:7030")
    return da


def perimeter_km(geom: Any, grid: Grid, da: Any) -> tuple[float, float]:
    """(perimeter simplified by one cell, raw raster perimeter) in km."""
    raw = da.measurePerimeter(geom) if grid.geographic else geom.length() * grid.unit
    smooth_geom = geom.simplify(abs(grid.transform[1]))
    smooth = (
        da.measurePerimeter(smooth_geom) if grid.geographic else smooth_geom.length() * grid.unit
    )
    return smooth / 1000, raw / 1000


def polyline(grid: Grid, cells: list[int] | Array) -> Any:
    """A line through the centres of cells."""
    from qgis.core import QgsGeometry, QgsPointXY

    x, y = grid.xy(np.asarray(cells))
    return QgsGeometry.fromPolylineXY(
        [QgsPointXY(float(a), float(b)) for a, b in zip(x, y, strict=True)]
    )


def point(x: float, y: float) -> Any:
    """A point geometry."""
    from qgis.core import QgsGeometry, QgsPointXY

    return QgsGeometry.fromPointXY(QgsPointXY(x, y))
