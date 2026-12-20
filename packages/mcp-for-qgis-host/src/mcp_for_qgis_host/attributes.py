# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Reading vector attributes: filtered, paged feature reads and field statistics.

Results are summaries, never dumps: pages are bounded, long geometries are cut, and a partial
result says so (``complete=False``).
"""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal

from mcp_for_qgis_host.compat import enum, no_geometry_flag
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

#: Most features returned in one page.
MAX_PAGE = 500
#: Longest WKT returned per feature.
MAX_WKT = 4000
#: Most features counted or scanned for statistics before giving a partial answer.
MAX_SCAN = 1_000_000

_MEASURE = re.compile(r"\$(area|length|perimeter)\b", re.IGNORECASE)

GeometryMode = Literal["none", "wkt", "centroid", "bbox"]


@dataclass
class FeatureRow:
    """One feature."""

    fid: int
    attributes: dict[str, Any]
    geometry: Any = None


@dataclass
class FeaturePage:
    """A page of features.

    Args:
        layer: Layer name.
        crs: CRS of the geometries (authority id) and its units.
        fields: Fields returned.
        features: The features on this page.
        offset: Index of the first feature on this page.
        total: Features matching the filter (``None`` if counting was stopped early).
        more: True if more features follow this page.
    """

    layer: str
    crs: str
    units: str
    fields: list[str]
    features: list[FeatureRow]
    offset: int
    total: int | None
    more: bool


@dataclass
class FieldStats:
    """Statistics of one field over the features matching a filter.

    Args:
        field: Field name.
        type: Field type.
        count: Features scanned.
        nulls: Features with no value.
        distinct: Distinct non-null values.
        min: Smallest value (numbers, dates, text).
        max: Largest value.
        mean: Mean (numbers only).
        median: Median (numbers only).
        stddev: Sample standard deviation (numbers only).
        sum: Sum (numbers only).
        top: Most common values with counts (up to 10).
    """

    field: str
    type: str
    count: int
    nulls: int
    distinct: int
    min: Any = None
    max: Any = None
    mean: float | None = None
    median: float | None = None
    stddev: float | None = None
    sum: float | None = None
    top: list[list[Any]] = dataclasses.field(default_factory=list)


def vector_layer(layer: Any) -> Any:
    """``layer`` if it is a vector layer, else a clear error."""
    from qgis.core import QgsVectorLayer

    if not isinstance(layer, QgsVectorLayer):
        raise ToolError(
            f"'{layer.name()}' is not a vector layer.",
            code="invalid_arguments",
            hint="For raster values use raster.sample.",
        )
    return layer


def check_field_names(layer: Any, names: list[str]) -> None:
    """Every name must be a field of ``layer`` (exact or unique case-insensitive match)."""
    canonical_fields(layer, names, None)


def canonical_fields(layer: Any, names: list[str], result: ToolResult[Any] | None) -> list[str]:
    """The layer's own spelling of each field name.

    QGIS expressions match field names case-insensitively, so ``pop_est`` finds ``POP_EST``;
    tools accept the same and say so (``field_matched``). Unknown names fail with a did-you-mean.
    """
    available = [f.name() for f in layer.fields()]
    by_lower: dict[str, list[str]] = {}
    for name in available:
        by_lower.setdefault(name.lower(), []).append(name)
    out: list[str] = []
    matched: list[str] = []
    for name in names:
        if name in available:
            out.append(name)
            continue
        hits = by_lower.get(name.lower(), [])
        if len(hits) == 1:
            out.append(hits[0])
            matched.append(f"{name} -> {hits[0]}")
            continue
        close = hits or [
            by_lower[c][0] for c in difflib.get_close_matches(name.lower(), list(by_lower), n=3)
        ]
        raise ToolError(
            f"'{layer.name()}' has no field '{name}'.",
            code="not_found",
            hint=(f"Did you mean {', '.join(close)}? " if close else "")
            + f"Fields: {', '.join(available[:40])}"
            + (" ..." if len(available) > 40 else ""),
            details={"fields": available[:200]},
        )
    if matched and result is not None:
        result.warn(
            "field_matched",
            f"Field names matched ignoring case: {', '.join(matched)}.",
            Severity.INFO,
        )
    return out


def prepared_request(
    layer: Any, filter_expr: str | None, result: ToolResult[Any] | None = None
) -> Any:
    """A feature request with a checked filter expression (parse errors and unknown fields)."""
    from qgis.core import (
        QgsExpression,
        QgsExpressionContext,
        QgsExpressionContextUtils,
        QgsFeatureRequest,
        QgsProject,
        QgsUnitTypes,
    )

    request = QgsFeatureRequest()
    context = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    ellipsoid, _from_layer = measure_ellipsoid(layer)
    context.appendScope(measure_scope(ellipsoid))
    request.setExpressionContext(context)
    if filter_expr:
        expr = QgsExpression(filter_expr)
        if expr.hasParserError():
            raise ToolError(
                f"The filter is not a valid QGIS expression: {expr.parserErrorString()}",
                code="invalid_arguments",
                hint='Example: "population" > 1000 AND "type" = \'river\' (fields in double '
                "quotes, text in single quotes).",
            )
        refuse_writing_functions(expr, "filter")
        names = {f.name() for f in layer.fields()}
        unknown = [
            c
            for c in expr.referencedColumns()
            if c not in names and c != QgsFeatureRequest.ALL_ATTRIBUTES
        ]
        if unknown:
            canonical_fields(layer, sorted(unknown), result)
        if result is not None and _MEASURE.search(filter_expr):
            project = QgsProject.instance()
            result.warn(
                "measure_units",
                "$area, $length and $perimeter in the filter are ellipsoidal, in "
                f"{QgsUnitTypes.toString(project.areaUnits())} and "
                f"{QgsUnitTypes.toString(project.distanceUnits())} (not layer units).",
                Severity.INFO,
            )
        request.setFilterExpression(filter_expr)
    return request


_TRUE_TEXT = frozenset({"true", "t", "yes", "y", "1"})
_FALSE_TEXT = frozenset({"false", "f", "no", "n", "0"})


def text_conversion_problem(value: str, converted: Any) -> str | None:
    """Why storing the text ``value`` as ``converted`` would change it, or None if it is exact.

    QGIS converts text leniently: "2.7" becomes 3 in an integer field, "1,5" becomes 15.0 and
    any non-empty text becomes true (audit 2026-12-12). A changed value is refused, not stored.
    """
    if isinstance(converted, str) or converted is None:
        return None
    text = value.strip()
    if isinstance(converted, bool):
        expected = (
            True if text.lower() in _TRUE_TEXT else False if text.lower() in _FALSE_TEXT else None
        )
        return None if expected is converted else f"the text {value!r} is not true or false"
    if isinstance(converted, (int, float)):
        try:
            number = float(text)
        except ValueError:
            return f"the text {value!r} is not a plain number (it would be stored as {converted!r})"
        if not math.isfinite(number) or number != float(converted):
            return f"the text {value!r} would be stored as {converted!r}"
    return None


#: Expression functions that change something outside QGIS; expressions here only read.
WRITING_FUNCTIONS = frozenset({"sqlite_fetch_and_increment"})


def refuse_writing_functions(expr: Any, what: str = "expression") -> None:
    """Refuse an expression that would write (audit 2026-12-12: a read-only tool wrote a file)."""
    used = {f.lower() for f in expr.referencedFunctions()} & WRITING_FUNCTIONS
    if used:
        raise ToolError(
            f"The {what} calls {', '.join(sorted(used))}(), which writes to a database file.",
            code="not_allowed",
            hint="MCP for QGIS evaluates expressions read-only. "
            "Use db_execute for database writes.",
        )


def measure_ellipsoid(layer: Any) -> tuple[str, bool]:
    """The ellipsoid $area/$length/$perimeter use, and whether it came from the layer.

    A project without an ellipsoid (the default for a new headless project) makes QGIS measure
    on the plane, which in a geographic CRS means square degrees scaled at the equator. MCP for QGIS
    always measures on an ellipsoid: the project's, else the layer CRS's, else WGS 84.
    """
    from qgis.core import QgsProject

    ellipsoid = QgsProject.instance().ellipsoid()
    if ellipsoid and ellipsoid.upper() != "NONE":
        return ellipsoid, False
    crs = layer.crs() if layer is not None else None
    return (
        crs.ellipsoidAcronym() if crs is not None and crs.isValid() else ""
    ) or "EPSG:7030", True


def measure_scope(ellipsoid: str, area_unit: Any = None, distance_unit: Any = None) -> Any:
    """A context scope that makes every measure in an evaluation use ``ellipsoid`` and units.

    Setting a calculator on one expression is not enough: aggregates (``sum($area)``) and
    request filters evaluate inner expressions that take the ellipsoid and units from the
    context's project variables. Audit 2026-12-12: ``sum($area)`` was planar while the result
    said ellipsoidal.
    """
    from qgis.core import QgsExpressionContextScope, QgsUnitTypes

    scope = QgsExpressionContextScope("mcp_for_qgis_measures")
    scope.setVariable("project_ellipsoid", ellipsoid)
    if area_unit is not None:
        scope.setVariable("project_area_units", QgsUnitTypes.toString(area_unit))
    if distance_unit is not None:
        scope.setVariable("project_distance_units", QgsUnitTypes.toString(distance_unit))
    return scope


def read_features(
    layer: Any,
    *,
    filter_expr: str | None,
    fields: list[str] | None,
    limit: int,
    offset: int,
    order_by: str | None,
    descending: bool,
    geometry: GeometryMode,
) -> ToolResult[FeaturePage]:
    """A bounded, filtered page of features."""
    from qgis.core import QgsFeatureRequest

    layer = vector_layer(layer)
    if not 1 <= limit <= MAX_PAGE:
        raise ToolError(f"limit must be 1 to {MAX_PAGE}.", code="invalid_arguments")
    if offset < 0:
        raise ToolError("offset must be >= 0.", code="invalid_arguments")
    result: ToolResult[FeaturePage] = ToolResult()
    names = (
        canonical_fields(layer, fields, result) if fields else [f.name() for f in layer.fields()]
    )
    request = prepared_request(layer, filter_expr, result)
    request.setSubsetOfAttributes(names, layer.fields())
    needs_geometry = geometry != "none" or (
        filter_expr is not None and _needs_geometry(filter_expr)
    )
    if not needs_geometry:
        request.setFlags(no_geometry_flag())
    if order_by:
        clause = QgsFeatureRequest.OrderByClause(order_by, not descending)
        request.setOrderBy(QgsFeatureRequest.OrderBy([clause]))
    request.setLimit(offset + limit + 1)

    rows: list[FeatureRow] = []
    cut = 0
    seen = 0
    for feat in layer.getFeatures(request):
        seen += 1
        if seen <= offset:
            continue
        if len(rows) == limit:
            break
        attrs = {name: to_json(feat[name]) for name in names}
        geom, was_cut = _geometry(feat, geometry, layer.crs().isGeographic())
        cut += was_cut
        rows.append(FeatureRow(int(feat.id()), attrs, geom))
    more = seen > offset + len(rows)
    total = _count(layer, filter_expr) if (more or offset) else offset + len(rows)
    if cut:
        result.warn(
            "geometry_truncated",
            f"{cut} geometries were longer than {MAX_WKT} characters of WKT and were cut. "
            "Use geometry='bbox' or 'centroid', or processing to measure them.",
            Severity.INFO,
        )
    if filter_expr and not rows and offset == 0:
        result.warn(
            "no_match",
            f"No feature of '{layer.name()}' matches the filter.",
            Severity.INFO,
        )
    result.complete = not more
    result.data = FeaturePage(
        layer=layer.name(),
        crs=layer.crs().authid(),
        units=_units(layer.crs()),
        fields=names,
        features=rows,
        offset=offset,
        total=total,
        more=more,
    )
    return result


def field_statistics(
    layer: Any, field_name: str, filter_expr: str | None
) -> ToolResult[FieldStats]:
    """Statistics of one field (numbers, text or dates)."""
    layer = vector_layer(layer)
    result: ToolResult[FieldStats] = ToolResult()
    field_name = canonical_fields(layer, [field_name], result)[0]
    fld = layer.fields().field(field_name)
    request = prepared_request(layer, filter_expr, result)
    request.setSubsetOfAttributes([field_name], layer.fields())
    if not (filter_expr and _needs_geometry(filter_expr)):
        request.setFlags(no_geometry_flag())
    values: list[Any] = []
    nulls = count = 0
    for feat in layer.getFeatures(request):
        count += 1
        if count > MAX_SCAN:
            count -= 1
            result.complete = False
            result.warn(
                "scan_limit",
                f"Only the first {MAX_SCAN:,} features were scanned.",
                Severity.WARNING,
            )
            break
        value = to_json(feat[field_name])
        if value is None:
            nulls += 1
        else:
            values.append(value)
    stats = FieldStats(field_name, fld.typeName(), count, nulls, 0)
    numbers = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    stats.distinct = len({_hashable(v) for v in values})
    if numbers and len(numbers) == len(values):
        numbers.sort()
        n = len(numbers)
        stats.min, stats.max = numbers[0], numbers[-1]
        stats.sum = math.fsum(numbers)
        stats.mean = stats.sum / n
        mid = n // 2
        stats.median = numbers[mid] if n % 2 else (numbers[mid - 1] + numbers[mid]) / 2
        if n > 1:
            var = math.fsum((x - stats.mean) ** 2 for x in numbers) / (n - 1)
            stats.stddev = math.sqrt(var)
    elif values:
        with contextlib.suppress(TypeError):  # mixed types have no order
            stats.min, stats.max = min(values), max(values)
    if values and stats.distinct <= max(50, len(values) // 2):
        common = Counter(_hashable(v) for v in values).most_common(10)
        stats.top = [[v, c] for v, c in common]
    if count and nulls == count:
        result.warn(
            "all_null", f"Every scanned value of '{field_name}' is empty.", Severity.WARNING
        )
    result.data = stats
    return result


def to_json(value: Any) -> Any:
    """A QGIS attribute value as plain JSON (NULL -> None, dates -> ISO strings)."""
    if value is None:
        return None
    if hasattr(value, "isNull") and callable(value.isNull) and value.isNull():
        return None
    if isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if hasattr(value, "toString") and type(value).__name__ in ("QDate", "QDateTime", "QTime"):
        from qgis.PyQt.QtCore import Qt

        return str(value.toString(enum(Qt, "DateFormat", "ISODate")))
    if isinstance(value, (list, tuple)):
        return [to_json(v) for v in value]
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    return str(value)


def _hashable(value: Any) -> Any:
    return (
        tuple(value)
        if isinstance(value, list)
        else (str(value) if isinstance(value, dict) else value)
    )


def _needs_geometry(expression: str) -> bool:
    from qgis.core import QgsExpression

    return bool(QgsExpression(expression).needsGeometry())


def _geometry(feat: Any, mode: GeometryMode, geographic: bool) -> tuple[Any, int]:
    if mode == "none":
        return None, 0
    geom = feat.geometry()
    if geom is None or geom.isNull():
        return None, 0
    digits = 7 if geographic else 3
    if mode == "centroid":
        p = geom.centroid().asPoint()
        return [round(p.x(), digits), round(p.y(), digits)], 0
    if mode == "bbox":
        b = geom.boundingBox()
        return [
            round(v, digits) for v in (b.xMinimum(), b.yMinimum(), b.xMaximum(), b.yMaximum())
        ], 0
    wkt = geom.asWkt(digits)
    if len(wkt) > MAX_WKT:
        return wkt[:MAX_WKT] + " ...", 1
    return wkt, 0


def _count(layer: Any, filter_expr: str | None) -> int | None:

    if not filter_expr:
        n = layer.featureCount()
        return int(n) if n >= 0 else None
    request = prepared_request(layer, filter_expr)
    request.setSubsetOfAttributes([])
    if not _needs_geometry(filter_expr):
        request.setFlags(no_geometry_flag())
    request.setLimit(MAX_SCAN + 1)
    n = sum(1 for _ in layer.getFeatures(request))
    return n if n <= MAX_SCAN else None


def _units(crs: Any) -> str:
    from qgis.core import QgsUnitTypes

    return str(QgsUnitTypes.toString(crs.mapUnits())) if crs.isValid() else "unknown"
