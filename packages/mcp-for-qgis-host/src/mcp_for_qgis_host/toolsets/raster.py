# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Raster toolset: read pixel values at points."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from mcp_for_qgis_host.refs import CrsRef, LayerRef
from mcp_for_qgis_host.toolsets.layers import resolve_layer
from mcp_for_qgis_host.toolsets.project import parse_crs
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool

#: Most points sampled in one call.
MAX_POINTS = 10_000


@dataclass
class PointSample:
    """Values at one point.

    Args:
        x: X as given (in the points' CRS).
        y: Y as given.
        inside: False if the point is outside the raster.
        pixel: [column, row] of the pixel (0-based), if inside.
        values: One value per requested band (``None`` = no-data or outside), with any
            scale/offset already applied.
    """

    x: float
    y: float
    inside: bool
    pixel: list[int] | None
    values: list[float | None]


@dataclass
class SampleResult:
    """Pixel values at points.

    Args:
        layer: Raster layer name.
        points_crs: CRS the points were given in.
        layer_crs: The raster's CRS.
        bands: Bands sampled.
        scale_applied: Bands whose GDAL scale/offset was applied to the values.
        samples: One entry per point, in input order.
    """

    layer: str
    points_crs: str
    layer_crs: str
    bands: list[int]
    scale_applied: list[int] = field(default_factory=list)
    samples: list[PointSample] = field(default_factory=list)


class RasterToolset(Toolset):
    """Raster values."""

    name = "raster"
    description = "Read raster values at points (elevation at a gauge, slope at a site...)."

    @tool(read_only=True, idempotent=True)
    def sample(
        self,
        layer: LayerRef,
        points: list[list[float]],
        crs: CrsRef,
        *,
        bands: list[int] | None = None,
    ) -> ToolResult[SampleResult]:
        """Read raster values at points.

        Values are physical: a band's GDAL scale/offset is applied once (``scale_applied``
        lists those bands). No-data pixels and points outside the raster give ``null``.

        Args:
            layer: Raster layer id or name.
            points: ``[[x, y], ...]`` in ``crs`` (for EPSG:4326: ``[longitude, latitude]``).
            crs: CRS of the points, e.g. EPSG:4326. Required, so units are never guessed.
            bands: Bands to read (1-based). Default: all.
        """
        from qgis.core import (
            QgsCoordinateTransform,
            QgsPointXY,
            QgsProject,
            QgsRasterLayer,
        )

        lyr = resolve_layer(layer)
        if not isinstance(lyr, QgsRasterLayer):
            raise ToolError(
                f"'{lyr.name()}' is not a raster layer.",
                code="invalid_arguments",
                hint="For vector attributes use layers.features.",
            )
        if not points:
            raise ToolError("points is empty.", code="invalid_arguments")
        if len(points) > MAX_POINTS:
            raise ToolError(
                f"At most {MAX_POINTS} points per call; got {len(points)}.",
                code="invalid_arguments",
                hint="Split the points, or use processing (native:rastersampling) for many.",
            )
        bad = [i for i, p in enumerate(points) if len(p) != 2 or not all(map(_finite, p))]
        if bad:
            raise ToolError(
                f"Points must be [x, y] pairs of numbers; check point(s) {bad[:10]}.",
                code="invalid_arguments",
            )
        src = parse_crs(crs)
        result: ToolResult[SampleResult] = ToolResult()
        if src.isGeographic():
            swapped = [i for i, (x, y) in enumerate(points) if abs(y) > 90]
            if swapped:
                raise ToolError(
                    f"Point(s) {swapped[:10]} have |y| > 90, impossible for a latitude.",
                    code="invalid_arguments",
                    hint="Give [longitude, latitude] (x first) for geographic CRSs.",
                )
        count = lyr.bandCount()
        wanted = bands or list(range(1, count + 1))
        missing = [b for b in wanted if not 1 <= b <= count]
        if missing:
            raise ToolError(
                f"'{lyr.name()}' has bands 1 to {count}; no band {missing}.",
                code="invalid_arguments",
            )
        provider = lyr.dataProvider()
        tr = QgsCoordinateTransform(src, lyr.crs(), QgsProject.instance())
        extent = lyr.extent()
        res_x, res_y = lyr.rasterUnitsPerPixelX(), lyr.rasterUnitsPerPixelY()
        out = SampleResult(lyr.name(), src.authid(), lyr.crs().authid(), wanted)
        out.scale_applied = [
            b for b in wanted if provider.bandScale(b) != 1.0 or provider.bandOffset(b) != 0.0
        ]
        outside = nodata = 0
        for x, y in points:
            try:
                p = tr.transform(QgsPointXY(x, y))
            except Exception:
                p = None
            if p is None or not extent.contains(p):
                outside += 1
                out.samples.append(PointSample(x, y, False, None, [None] * len(wanted)))
                continue
            col = min(lyr.width() - 1, int((p.x() - extent.xMinimum()) / res_x))
            row = min(lyr.height() - 1, int((extent.yMaximum() - p.y()) / res_y))
            values: list[float | None] = []
            for b in wanted:
                value, ok = provider.sample(p, b)
                if ok and _finite(value):
                    values.append(float(value))
                else:
                    values.append(None)
                    nodata += 1
            out.samples.append(PointSample(x, y, True, [col, row], values))
        if outside:
            result.warn(
                "points_outside",
                f"{outside} of {len(points)} points fall outside '{lyr.name()}' "
                f"(extent in {lyr.crs().authid()}). Check the points' CRS and axis order.",
                Severity.CRITICAL if outside == len(points) else Severity.WARNING,
                count=outside,
            )
        if nodata:
            result.warn(
                "nodata_values",
                f"{nodata} value(s) are no-data (returned as null).",
                Severity.INFO,
            )
        result.data = out
        return result


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
