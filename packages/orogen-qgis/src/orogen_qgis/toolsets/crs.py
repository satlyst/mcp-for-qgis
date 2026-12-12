# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""CRS toolset: describe CRSs, transform coordinates, choose a metric CRS for an area."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from orogen_protocol import Severity, ToolError, ToolResult, Toolset, tool
from orogen_qgis.describe import CrsInfo, crs_info
from orogen_qgis.toolsets.project import parse_crs

#: Most points transformed in one call.
MAX_POINTS = 10_000


@dataclass
class CrsDetails:
    """A CRS described for choosing and checking.

    Args:
        crs: Identity, kind and units.
        description: Full name.
        ellipsoid: Ellipsoid acronym.
        area_of_use: Valid area as [west, south, east, north] in degrees, if known.
        proj: PROJ definition.
        deprecated: True if the authority has deprecated this CRS.
    """

    crs: CrsInfo
    description: str
    ellipsoid: str
    area_of_use: list[float] | None
    proj: str
    deprecated: bool


@dataclass
class TransformResult:
    """Transformed coordinates.

    Args:
        from_crs: Source CRS.
        to_crs: Target CRS.
        to_units: Units of the output coordinates.
        operation: Coordinate operation used.
        accuracy_m: Its accuracy in metres, if known (-1 or None: unknown or ballpark).
        points: Output ``[x, y]`` per input point (``None`` where the transform failed).
    """

    from_crs: str
    to_crs: str
    to_units: str
    operation: str | None
    accuracy_m: float | None
    points: list[list[float] | None] = field(default_factory=list)


@dataclass
class ProjectedSuggestion:
    """A metric CRS suited to an area.

    Args:
        crs: The suggested CRS (authority id).
        name: Its name.
        reason: Why it fits.
        center: Centre of the area as [longitude, latitude].
        width_degrees: East-west size of the area in degrees.
        alternatives: Other reasonable choices with when to prefer them.
    """

    crs: str
    name: str
    reason: str
    center: list[float]
    width_degrees: float
    alternatives: list[dict[str, str]] = field(default_factory=list)


class CrsToolset(Toolset):
    """Coordinate reference systems."""

    name = "crs"
    description = "Describe CRSs, transform coordinates, and pick a metric (UTM) CRS for an area."

    @tool(read_only=True, idempotent=True)
    def info(self, crs: str) -> ToolResult[CrsDetails]:
        """Describe a CRS: kind, units, ellipsoid, area of use.

        Args:
            crs: Authority id (EPSG:32644), WKT or PROJ string.
        """
        obj = parse_crs(crs)
        bounds = obj.bounds()
        area = (
            [
                round(v, 4)
                for v in (
                    bounds.xMinimum(),
                    bounds.yMinimum(),
                    bounds.xMaximum(),
                    bounds.yMaximum(),
                )
            ]
            if not bounds.isEmpty()
            else None
        )
        result: ToolResult[CrsDetails] = ToolResult(
            data=CrsDetails(
                crs=crs_info(obj),
                description=obj.description(),
                ellipsoid=obj.ellipsoidAcronym(),
                area_of_use=area,
                proj=obj.toProj(),
                deprecated=bool(obj.isDeprecated()) if hasattr(obj, "isDeprecated") else False,
            )
        )
        if result.data is not None and result.data.deprecated:
            result.warn("deprecated_crs", f"{obj.authid()} is deprecated by its authority.")
        return result

    @tool(read_only=True, idempotent=True)
    def transform(
        self, points: list[list[float]], from_crs: str, to_crs: str
    ) -> ToolResult[TransformResult]:
        """Transform coordinates between CRSs.

        Geographic CRSs take and give ``[longitude, latitude]`` (x first).

        Args:
            points: ``[[x, y], ...]`` in ``from_crs``.
            from_crs: Source CRS, e.g. EPSG:4326.
            to_crs: Target CRS, e.g. EPSG:32644.
        """
        from qgis.core import QgsCoordinateTransform, QgsPointXY, QgsProject

        if not points or len(points) > MAX_POINTS:
            raise ToolError(
                f"Give 1 to {MAX_POINTS} points; got {len(points)}.", code="invalid_arguments"
            )
        bad = [i for i, p in enumerate(points) if len(p) != 2 or not all(map(_finite, p))]
        if bad:
            raise ToolError(
                f"Points must be [x, y] pairs of numbers; check point(s) {bad[:10]}.",
                code="invalid_arguments",
            )
        src, dest = parse_crs(from_crs), parse_crs(to_crs)
        if src.isGeographic():
            swapped = [i for i, (_, y) in enumerate(points) if abs(y) > 90]
            if swapped:
                raise ToolError(
                    f"Point(s) {swapped[:10]} have |y| > 90, impossible for a latitude.",
                    code="invalid_arguments",
                    hint="Give [longitude, latitude] (x first) for geographic CRSs.",
                )
        tr = QgsCoordinateTransform(src, dest, QgsProject.instance())
        details = tr.instantiatedCoordinateOperationDetails()
        accuracy = float(details.accuracy) if details.accuracy and details.accuracy > 0 else None
        digits = 8 if dest.isGeographic() else 3
        out = TransformResult(
            from_crs=src.authid() or "custom",
            to_crs=dest.authid() or "custom",
            to_units=crs_info(dest).units,
            operation=details.name or None,
            accuracy_m=accuracy,
        )
        failed = 0
        for x, y in points:
            try:
                p = tr.transform(QgsPointXY(x, y))
                ok = _finite(p.x()) and _finite(p.y())
            except Exception:
                ok = False
            if ok:
                out.points.append([round(p.x(), digits), round(p.y(), digits)])
            else:
                failed += 1
                out.points.append(None)
        result: ToolResult[TransformResult] = ToolResult(data=out)
        if failed:
            result.warn(
                "transform_failed",
                f"{failed} point(s) could not be transformed (outside the valid area of the "
                "CRSs?). They are null.",
                Severity.WARNING,
            )
        area = dest.bounds()
        if not area.isEmpty() and not dest.isGeographic():
            outside = _outside_area(points, src, area)
            if outside:
                result.warn(
                    "outside_area_of_use",
                    f"{outside} point(s) lie outside the area of use of {dest.authid()}; "
                    "distances and areas there are distorted. crs.suggest_projected picks a "
                    "better CRS.",
                    Severity.WARNING,
                )
        return result

    @tool(read_only=True, idempotent=True)
    def suggest_projected(
        self,
        *,
        point: list[float] | None = None,
        extent: dict[str, Any] | None = None,
        layer: str | None = None,
    ) -> ToolResult[ProjectedSuggestion]:
        """Suggest a metric CRS (usually UTM) for an area, for distances, areas and terrain.

        Give exactly one of ``point``, ``extent`` or ``layer``.

        Args:
            point: ``[longitude, latitude]``.
            extent: ``{"xmin", "ymin", "xmax", "ymax", "crs"?}`` (default CRS: EPSG:4326).
            layer: A layer whose extent defines the area.
        """
        given = [v for v in (point, extent, layer) if v is not None]
        if len(given) != 1:
            raise ToolError("Give exactly one of point, extent or layer.", code="invalid_arguments")
        west, south, east, north = _lonlat_box(point, extent, layer)
        lon, lat = (west + east) / 2, (south + north) / 2
        width = east - west
        result: ToolResult[ProjectedSuggestion] = ToolResult()
        alternatives = [
            {"crs": "EPSG:6933", "when": "areas over a continent (equal-area, global)"},
        ]
        if width > 60:
            code = "EPSG:6933"
            reason = (
                f"The area is {width:.0f}° wide: no UTM zone fits. EASE-Grid 2.0 "
                "(cylindrical equal-area) keeps areas right everywhere; shapes and distances "
                "are distorted."
            )
            alternatives = [
                {"crs": "EPSG:8857", "when": "world maps (Equal Earth, equal-area, nicer shape)"},
                {"crs": "UTM per region", "when": "distances: split the data by UTM zone"},
            ]
        elif abs(lat) > 84:
            code = "EPSG:5041" if lat > 0 else "EPSG:5042"
            reason = "UTM is not defined beyond 84°; polar stereographic (UPS) is the standard."
        else:
            zone = math.floor((lon + 180) / 6) + 1
            zone = min(max(zone, 1), 60)
            code = f"EPSG:{32600 + zone if lat >= 0 else 32700 + zone}"
            reason = (
                f"The area's centre ({lon:.3f}, {lat:.3f}) is in UTM zone {zone}"
                f"{'N' if lat >= 0 else 'S'}: metres, low distortion within the zone."
            )
            if width > 6:  # one UTM zone
                result.warn(
                    "area_spans_utm_zones",
                    f"The area is {width:.1f}° wide, more than one UTM zone (6°); distortion "
                    "grows away from the zone. For areas this large an equal-area CRS may be "
                    "better.",
                    Severity.WARNING,
                )
        name = parse_crs(code).description()
        result.data = ProjectedSuggestion(
            code, name, reason, [round(lon, 5), round(lat, 5)], round(width, 4), alternatives
        )
        return result


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _lonlat_box(
    point: list[float] | None, extent: dict[str, Any] | None, layer: str | None
) -> tuple[float, float, float, float]:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
        QgsRectangle,
    )

    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    if point is not None:
        if len(point) != 2 or not all(map(_finite, point)) or abs(point[1]) > 90:
            raise ToolError(
                "point must be [longitude, latitude] with |latitude| <= 90.",
                code="invalid_arguments",
            )
        return point[0], point[1], point[0], point[1]
    if extent is not None:
        try:
            rect = QgsRectangle(
                float(extent["xmin"]), float(extent["ymin"]),
                float(extent["xmax"]), float(extent["ymax"]),
            )  # fmt: skip
        except (KeyError, TypeError, ValueError) as exc:
            raise ToolError(
                "extent needs numeric xmin, ymin, xmax and ymax.", code="invalid_arguments"
            ) from exc
        src = parse_crs(str(extent.get("crs") or "EPSG:4326"))
    else:
        from orogen_qgis.toolsets.layers import resolve_layer

        lyr = resolve_layer(str(layer))
        rect, src = lyr.extent(), lyr.crs()
        if not src.isValid():
            raise ToolError(
                f"'{lyr.name()}' has no valid CRS, so its location is unknown.",
                code="invalid_arguments",
                hint="Give a point or an extent in longitude/latitude instead.",
            )
        if rect.isNull() or not rect.isFinite():
            raise ToolError(
                f"'{lyr.name()}' has no extent (it is empty).", code="invalid_arguments",
                hint="Give a point or an extent instead.",
            )  # fmt: skip
    if src.isValid() and src != wgs84:
        rect = QgsCoordinateTransform(src, wgs84, QgsProject.instance()).transformBoundingBox(rect)
    box = (rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
    # Audit 2026-12-12: metres given without a CRS (500000, 3400000) were read as degrees and
    # answered with a polar projection.
    if (
        not all(map(math.isfinite, box))
        or box[0] > box[2]
        or box[1] > box[3]
        or min(box[1], box[3]) < -90
        or max(box[1], box[3]) > 90
        or min(box[0], box[2]) < -180
        or max(box[0], box[2]) > 360
    ):
        raise ToolError(
            "The area is not a valid longitude/latitude box: "
            f"x {box[0]:g} to {box[2]:g}, y {box[1]:g} to {box[3]:g}.",
            code="invalid_arguments",
            hint="Give xmin <= xmax and ymin <= ymax, and the extent's crs if it is not "
            "longitude/latitude (EPSG:4326).",
        )
    return box


def _outside_area(points: list[list[float]], src: Any, area: Any) -> int:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsPointXY,
        QgsProject,
    )

    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    tr = QgsCoordinateTransform(src, wgs84, QgsProject.instance())
    count = 0
    for x, y in points:
        try:
            p = tr.transform(QgsPointXY(x, y))
        except Exception:  # noqa: S112 - counted by transform_failed instead
            continue
        if not area.contains(p):
            count += 1
    return count
