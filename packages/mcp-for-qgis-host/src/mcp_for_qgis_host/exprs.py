# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Checked QGIS expressions: parsed, fields resolved, measured on an ellipsoid, units stated.

Measured on QGIS 3.44 (docs/research/attributes-expressions-research.md):

- An MCP for QGIS project starts with ellipsoid NONE, and adding a layer does not set one. ``$area``
  on EPSG:4326 is then square degrees times the equator's scale: 12,392 km2 for a 1 x 1 degree
  cell at 30 N whose true area is 10,642 km2 (+16 %; +100 % at 60 N), reported as m2 without a
  word. Every expression here is measured on an ellipsoid - the project's, else the layer
  CRS's - and the result says which, and in which units.
- ``area($geometry)`` is planar in layer units: square degrees on a geographic CRS.
- ``'name' = 'river'`` compares two pieces of text (always false): the field is ``"name"``.
- ``1/0`` and ``$length`` of a polygon are NULL without an error; ``to_int('abc')`` and an
  unknown field are per-feature evaluation errors a field calculation would write as NULL.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp_for_qgis_host.attributes import (
    MAX_WKT,
    canonical_fields,
    measure_ellipsoid,
    measure_scope,
    refuse_writing_functions,
    to_json,
)
from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

AreaUnits = Literal["m2", "km2", "ha", "acres", "ft2", "mi2"]
DistanceUnits = Literal["m", "km", "ft", "mi", "nmi"]

_AREA = {
    "m2": "SquareMeters", "km2": "SquareKilometers", "ha": "Hectares", "acres": "Acres",
    "ft2": "SquareFeet", "mi2": "SquareMiles",
}  # fmt: skip
_DISTANCE = {"m": "Meters", "km": "Kilometers", "ft": "Feet", "mi": "Miles", "nmi": "NauticalMiles"}

ELLIPSOIDAL = re.compile(r"\$(area|length|perimeter)\b", re.IGNORECASE)
#: Planar measuring functions (first argument: the geometry).
PLANAR_FUNCTIONS = {"area", "perimeter", "length", "distance", "buffer"}
#: Functions that return geometries (for length(), which also measures text).
GEOMETRY_FUNCTIONS = {
    "$geometry", "geometry", "transform", "buffer", "centroid", "boundary", "make_line",
    "intersection", "difference", "union", "sym_difference", "convex_hull", "simplify",
    "smooth", "exterior_ring", "geom_from_wkt", "make_polygon", "segments_to_lines",
    "shortest_line", "offset_curve", "single_sided_buffer", "line_merge", "geometry_n",
}  # fmt: skip
#: Functions that aggregate over features: the same value for every feature.
AGGREGATES = {
    "aggregate", "relation_aggregate", "count", "count_distinct", "count_missing", "minimum",
    "maximum", "sum", "mean", "median", "stdev", "range", "minority", "majority", "q1", "q3",
    "iqr", "min_length", "max_length", "concatenate", "concatenate_unique", "array_agg",
}  # fmt: skip


@dataclass
class Prepared:
    """A parsed expression with its evaluation context.

    Args:
        expression: The ``QgsExpression`` (prepared).
        context: Its ``QgsExpressionContext`` (set the feature before each evaluation).
        fields: Fields it reads.
        needs_geometry: True if it reads geometries.
        measures: What each measurement in it means (method, ellipsoid, units).
        aggregate: True if it aggregates over the layer (same value for every feature).
    """

    expression: Any
    context: Any
    fields: list[str] = field(default_factory=list)
    needs_geometry: bool = False
    measures: list[str] = field(default_factory=list)
    aggregate: bool = False

    def evaluate(self, feature: Any = None) -> tuple[Any, str | None]:
        """The value for ``feature`` (or without one) and the evaluation error, if any."""
        if feature is not None:
            self.context.setFeature(feature)
        value = self.expression.evaluate(self.context)
        if self.expression.hasEvalError():
            return None, str(self.expression.evalErrorString())
        return value, None


def prepare(
    text: str,
    layer: Any,
    result: ToolResult[Any],
    *,
    area_units: str = "m2",
    distance_units: str = "m",
    what: str = "expression",
) -> Prepared:
    """Parse ``text`` against ``layer`` (or the project alone) and check it.

    Raises:
        ToolError: ``invalid_arguments`` for a parse error or fields without a layer,
            ``not_found`` for an unknown field (with did-you-mean).
    """
    from qgis.core import (
        QgsExpression,
        QgsExpressionContext,
        QgsExpressionContextUtils,
        QgsFeatureRequest,
        QgsProject,
    )

    if not text or not text.strip():
        raise ToolError(f"The {what} is empty.", code="invalid_arguments")
    expr = QgsExpression(text)
    if expr.hasParserError():
        raise ToolError(
            f"The {what} is not a valid QGIS expression: {expr.parserErrorString().strip()}",
            code="invalid_arguments",
            hint="Fields go in double quotes, text in single quotes: \"name\" = 'river'. "
            "Measures: $area, $length, $perimeter (ellipsoidal).",
        )
    refuse_writing_functions(expr, what)
    project = QgsProject.instance()
    if layer is not None:
        context = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    else:
        context = QgsExpressionContext()
        context.appendScope(QgsExpressionContextUtils.globalScope())
        context.appendScope(QgsExpressionContextUtils.projectScope(project))
    columns = sorted(c for c in expr.referencedColumns() if c != QgsFeatureRequest.ALL_ATTRIBUTES)
    if columns and layer is None:
        raise ToolError(
            f"The {what} reads fields ({', '.join(columns)}) but no layer was given.",
            code="invalid_arguments",
            hint="Pass layer, or put text in single quotes if it was not meant as a field.",
        )
    names = {f.name() for f in layer.fields()} if layer is not None else set()
    unknown = [c for c in columns if c not in names]
    if unknown:
        canonical_fields(layer, unknown, result)
    if layer is not None:
        _quoted_field_names(expr, layer, result, what)
    prepared = Prepared(
        expression=expr,
        context=context,
        fields=columns,
        needs_geometry=bool(expr.needsGeometry()),
        aggregate=bool({f.lower() for f in expr.referencedFunctions()} & AGGREGATES),
    )
    _measures(
        prepared, text, layer, result,
        area_units=area_units, distance_units=distance_units, what=what,
    )  # fmt: skip
    expr.prepare(context)
    return prepared


def _walk(node: Any) -> Any:
    from qgis.core import (
        QgsExpressionNodeBinaryOperator,
        QgsExpressionNodeCondition,
        QgsExpressionNodeFunction,
        QgsExpressionNodeInOperator,
        QgsExpressionNodeUnaryOperator,
    )

    if node is None:
        return
    yield node
    kids: list[Any] = []
    if isinstance(node, QgsExpressionNodeBinaryOperator):
        kids = [node.opLeft(), node.opRight()]
    elif isinstance(node, QgsExpressionNodeUnaryOperator):
        kids = [node.operand()]
    elif isinstance(node, QgsExpressionNodeFunction):
        kids = list(node.args().list()) if node.args() else []
    elif isinstance(node, QgsExpressionNodeInOperator):
        kids = [node.node(), *node.list().list()]
    elif isinstance(node, QgsExpressionNodeCondition):
        for cond in node.conditions():
            kids += [cond.whenExp(), cond.thenExp()]
        kids.append(node.elseExp())
    for kid in kids:
        yield from _walk(kid)


def _quoted_field_names(expr: Any, layer: Any, result: ToolResult[Any], what: str) -> None:
    """``'name' = 'river'``: a field name in single quotes is text, so the test is always false."""
    from qgis.core import QgsExpressionNodeBinaryOperator, QgsExpressionNodeLiteral

    fields = {f.name().lower(): f.name() for f in layer.fields()}
    logical = {
        enum(QgsExpressionNodeBinaryOperator, "BinaryOperator", "boOr"),
        enum(QgsExpressionNodeBinaryOperator, "BinaryOperator", "boAnd"),
    }
    hits: list[str] = []
    for node in _walk(expr.rootNode()):
        if not isinstance(node, QgsExpressionNodeBinaryOperator) or node.op() in logical:
            continue
        for side in (node.opLeft(), node.opRight()):
            if isinstance(side, QgsExpressionNodeLiteral) and isinstance(side.value(), str):
                name = fields.get(side.value().lower())
                if name and name not in hits:
                    hits.append(name)
    if hits:
        shown = ", ".join(f"'{h}'" for h in hits)
        result.warn(
            "quoted_field_name",
            f"The {what} uses {shown} in single quotes, which is text, not the field: "
            f"\"{hits[0]}\" = ... compares the field, '{hits[0]}' = ... compares two pieces of "
            "text (always false or a type error).",
            Severity.WARNING,
            fields=hits,
        )


def _measures(
    prepared: Prepared,
    text: str,
    layer: Any,
    result: ToolResult[Any],
    *,
    area_units: str,
    distance_units: str,
    what: str,
) -> None:
    """Measure on an ellipsoid in the requested units, and say what each measurement means."""
    from qgis.core import Qgis, QgsDistanceArea, QgsProject, QgsUnitTypes

    if area_units not in _AREA:
        raise ToolError(f"area_units must be one of {', '.join(_AREA)}.", code="invalid_arguments")
    if distance_units not in _DISTANCE:
        raise ToolError(
            f"distance_units must be one of {', '.join(_DISTANCE)}.", code="invalid_arguments"
        )
    expr = prepared.expression
    au = getattr(Qgis.AreaUnit, _AREA[area_units])
    du = getattr(Qgis.DistanceUnit, _DISTANCE[distance_units])
    expr.setAreaUnits(au)
    expr.setDistanceUnits(du)
    if layer is None or not layer.crs().isValid():
        return
    project = QgsProject.instance()
    ellipsoid, from_layer = measure_ellipsoid(layer)
    prepared.context.appendScope(measure_scope(ellipsoid, au, du))  # for aggregates' inner parts
    calc = QgsDistanceArea()
    calc.setSourceCrs(layer.crs(), project.transformContext())
    calc.setEllipsoid(ellipsoid)
    expr.setGeomCalculator(calc)
    ell_name = _ellipsoid_name(ellipsoid)
    asym = QgsUnitTypes.toAbbreviatedString(au)
    dsym = QgsUnitTypes.toAbbreviatedString(du)
    found = {m.lower() for m in ELLIPSOIDAL.findall(text)}
    for m in sorted(found):
        unit = asym if m == "area" else dsym
        prepared.measures.append(f"${m}: ellipsoidal on {ell_name}, in {unit}")
    if found and from_layer:
        result.warn(
            "ellipsoid_from_layer",
            f"The project has no ellipsoid, so {ell_name} (from the layer CRS) was used. QGIS "
            "itself would measure in degrees scaled at the equator (+16 % at 30 deg latitude).",
            Severity.INFO,
            ellipsoid=ellipsoid,
        )
    crs = layer.crs()
    seen: set[tuple[str, str]] = set()
    for fn, crs in _planar_calls(expr, layer):
        unit = QgsUnitTypes.toAbbreviatedString(crs.mapUnits())
        if crs.isGeographic():
            what_unit = "the buffer distance" if fn == "buffer" else f"the {fn}"
            fix = f"${fn}" if fn in ("area", "length", "perimeter") else "a metric CRS"
            result.warn(
                "planar_measure_in_degrees",
                f"{fn}() in the {what} works on geometry in {crs.authid()}, which is "
                f"geographic: {what_unit} is in degrees, not metres. Use {fix} "
                f"(transform($geometry, '{crs.authid()}', '<metric EPSG>') or an ellipsoidal "
                "$area/$length/$perimeter).",
                Severity.CRITICAL,
                function=fn,
                crs=crs.authid(),
            )
            result.complete = False
        elif fn != "buffer" and (fn, crs.authid()) not in seen:
            seen.add((fn, crs.authid()))
            prepared.measures.append(
                f"{fn}(): planar in {crs.authid()}, in {unit}{'²' if fn == 'area' else ''}"
            )
    polygon = layer.geometryType() == Qgis.GeometryType.Polygon
    if polygon and re.search(r"\$length\b|\blength\s*\(\s*\$geometry", text, re.IGNORECASE):
        result.warn(
            "length_of_polygon",
            f"'{layer.name()}' has polygons: $length / length($geometry) of a polygon is NULL. "
            "Use $perimeter for the outline length.",
            Severity.WARNING,
        )
    if not polygon and re.search(r"\$area\b|\$perimeter\b", text, re.IGNORECASE):
        result.warn(
            "area_of_non_polygon",
            f"'{layer.name()}' has no polygons, so $area and $perimeter are 0 or NULL.",
            Severity.WARNING,
        )


def _planar_calls(expr: Any, layer: Any) -> Any:
    """(function, CRS of the geometry it measures) for each planar measuring call."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsExpression,
        QgsExpressionNodeFunction,
        QgsExpressionNodeLiteral,
    )

    functions = QgsExpression.Functions()

    def name(node: Any) -> str:
        return str(functions[node.fnIndex()].name()).lower()

    for node in _walk(expr.rootNode()):
        if not isinstance(node, QgsExpressionNodeFunction) or name(node) not in PLANAR_FUNCTIONS:
            continue
        args = list(node.args().list()) if node.args() else []
        if not args:
            continue
        geom = args[0]
        if not isinstance(geom, QgsExpressionNodeFunction):
            continue  # a field or literal: length("name") is text length
        if name(node) == "length" and name(geom) not in GEOMETRY_FUNCTIONS:
            continue
        crs = layer.crs()
        if name(geom) == "transform":
            targs = list(geom.args().list()) if geom.args() else []
            if len(targs) >= 3 and isinstance(targs[2], QgsExpressionNodeLiteral):
                target = QgsCoordinateReferenceSystem(str(targs[2].value()))
                crs = target if target.isValid() else crs
        yield name(node), crs


def _ellipsoid_name(acronym: str) -> str:
    from qgis.core import QgsEllipsoidUtils

    name = next(
        (d.description for d in QgsEllipsoidUtils.definitions() if d.acronym == acronym), ""
    )
    if not name or name == acronym:
        return acronym
    return name if acronym in name else f"{name} ({acronym})"


def plain(value: Any) -> Any:
    """An expression result as JSON (geometries as WKT, cut at MAX_WKT)."""
    from qgis.core import QgsGeometry

    if isinstance(value, QgsGeometry):
        wkt = value.asWkt(6)
        return wkt if len(wkt) <= MAX_WKT else wkt[:MAX_WKT] + " ..."
    return to_json(value)


def kind_of(value: Any) -> str:
    """The type name of an expression result."""
    from qgis.core import QgsGeometry

    qt = type(value).__name__
    if qt in ("QDate", "QDateTime", "QTime"):
        return {"QDate": "date", "QDateTime": "datetime", "QTime": "time"}[qt]
    value = to_json(value) if not isinstance(value, QgsGeometry) else value
    if value is None:
        return "null"
    if isinstance(value, QgsGeometry):
        return "geometry"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "map"
    return type(value).__name__


def is_number(value: Any) -> bool:
    """True for a finite int or float (not a bool)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
