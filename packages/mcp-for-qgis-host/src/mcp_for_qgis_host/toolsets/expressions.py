# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Expressions toolset: check and evaluate QGIS expressions, and aggregate them over features.

Areas and lengths are always ellipsoidal (the project's ellipsoid, else the layer CRS's) in the
units asked for, and every result says so (benchmark B8/B9: areas once needed "Add geometry
attributes" plus a read, and were shown next to ``units: degrees``).
"""

from __future__ import annotations

import math
import statistics
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp_for_qgis_host.attributes import MAX_SCAN, prepared_request, vector_layer
from mcp_for_qgis_host.compat import no_geometry_flag
from mcp_for_qgis_host.exprs import (
    AreaUnits,
    DistanceUnits,
    Prepared,
    is_number,
    kind_of,
    plain,
    prepare,
)
from mcp_for_qgis_host.refs import LayerRef
from mcp_for_qgis_host.toolsets.layers import resolve_layer
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool

#: Most features evaluate returns values for.
MAX_EVALUATE = 100
#: Most groups aggregate returns.
MAX_GROUPS = 1000

Aggregate = Literal[
    "count", "count_distinct", "count_missing", "sum", "mean", "median", "min", "max", "range",
    "stdev", "majority", "minority",
]  # fmt: skip
NUMERIC = {"sum", "mean", "median", "range", "stdev"}


@dataclass
class FeatureValue:
    """The value for one feature (None with the error when it could not be evaluated)."""

    fid: int
    value: Any
    error: str | None = None


@dataclass
class Evaluation:
    """An evaluated expression.

    Args:
        expression: The expression.
        layer: Layer evaluated on (None for a project-level expression).
        value: The value, when evaluated once (no layer, or an aggregate the same for all).
        values: Values per feature (first features matching the filter).
        type: Type of the result: integer, number, text, boolean, date, datetime, geometry,
            array, map, null or mixed.
        features: Features evaluated.
        nulls: Results that were NULL.
        errors: Features where evaluation failed (those values are None).
        fields_used: Fields the expression reads.
        needs_geometry: True if it reads geometries.
        measures: What each measurement means (method, ellipsoid, units).
    """

    expression: str
    layer: str | None
    value: Any = None
    values: list[FeatureValue] = field(default_factory=list)
    type: str = "null"
    features: int = 0
    nulls: int = 0
    errors: int = 0
    fields_used: list[str] = field(default_factory=list)
    needs_geometry: bool = False
    measures: list[str] = field(default_factory=list)


@dataclass
class AggregateGroup:
    """Aggregates of one group."""

    group: Any
    features: int
    values: dict[str, Any]


@dataclass
class Aggregation:
    """Aggregates of an expression over features.

    Args:
        layer: Layer name.
        expression: The expression aggregated.
        group_by: Grouping expression, if any.
        features: Features matching the filter.
        nulls: Features whose value was NULL (left out of every aggregate but count_missing).
        errors: Features where evaluation failed (left out like NULLs).
        total: Aggregates over all features.
        groups: Aggregates per group (largest first), if grouped.
        more_groups: Groups not returned (beyond max_groups).
        measures: What each measurement means (method, ellipsoid, units).
    """

    layer: str
    expression: str
    group_by: str | None
    features: int
    nulls: int
    errors: int
    total: dict[str, Any]
    groups: list[AggregateGroup] | None = None
    more_groups: int = 0
    measures: list[str] = field(default_factory=list)


class ExpressionsToolset(Toolset):
    """Check, evaluate and aggregate QGIS expressions."""

    name = "expressions"
    description = (
        "Check and evaluate QGIS expressions (on a layer's features or on their own) and "
        "aggregate them (sum($area) by district, mean of a field), with units stated."
    )

    @tool(read_only=True, idempotent=True)
    def evaluate(
        self,
        expression: str,
        layer: LayerRef | None = None,
        *,
        filter: str | None = None,
        fids: list[int] | None = None,
        limit: int = 10,
        area_units: AreaUnits = "m2",
        distance_units: DistanceUnits = "m",
    ) -> ToolResult[Evaluation]:
        """Check an expression and evaluate it, on its own or on a layer's features.

        Use it to test an expression before fields.calculate or a filter. Errors per feature
        (unknown field, to_int('abc')) and NULLs (1/0 gives NULL) are counted, and field
        names in single quotes are flagged. $area/$length/$perimeter are ellipsoidal in the
        units asked for.

        Args:
            expression: QGIS expression, e.g. ``"pop" / ($area / 1e6)`` or ``now()``.
            layer: Vector layer to evaluate on (omit for a project-level expression).
            filter: Expression choosing the features.
            fids: Feature ids to evaluate (instead of the first matching features).
            limit: Features to evaluate (1 to 100).
            area_units: Units of $area: m2, km2, ha, acres, ft2, mi2.
            distance_units: Units of $length/$perimeter: m, km, ft, mi, nmi.
        """
        result: ToolResult[Evaluation] = ToolResult()
        lyr = vector_layer(resolve_layer(layer)) if layer else None
        if not 1 <= limit <= MAX_EVALUATE:
            raise ToolError(f"limit must be 1 to {MAX_EVALUATE}.", code="invalid_arguments")
        if lyr is None and (filter or fids):
            raise ToolError("filter and fids need a layer.", code="invalid_arguments")
        prep = prepare(
            expression, lyr, result, area_units=area_units, distance_units=distance_units
        )
        data = Evaluation(
            expression=expression,
            layer=lyr.name() if lyr else None,
            fields_used=prep.fields,
            needs_geometry=prep.needs_geometry,
            measures=prep.measures,
        )
        result.data = data
        if lyr is None:
            value, error = prep.evaluate()
            if error:
                raise ToolError(
                    f"The expression could not be evaluated: {error}", code="evaluation_failed"
                )
            data.value, data.type, data.features = plain(value), kind_of(value), 0
            data.nulls = int(data.value is None)
            return result
        kinds: set[str] = set()
        first_error: str | None = None
        for feat in _features(lyr, prep, result, filter_expr=filter, fids=fids, limit=limit):
            value, error = prep.evaluate(feat)
            data.features += 1
            if error:
                data.errors += 1
                first_error = first_error or error
            elif plain(value) is None:
                data.nulls += 1
            else:
                kinds.add(kind_of(value))
            data.values.append(FeatureValue(int(feat.id()), plain(value), error))
        data.type = kinds.pop() if len(kinds) == 1 else ("mixed" if kinds else "null")
        if prep.aggregate and data.values and len({repr(v.value) for v in data.values}) == 1:
            data.value = data.values[0].value
        _report(result, data.features, data.nulls, data.errors, first_error)
        return result

    @tool(read_only=True, idempotent=True)
    def aggregate(
        self,
        layer: LayerRef,
        expression: str,
        *,
        aggregates: list[Aggregate] | None = None,
        group_by: str | None = None,
        filter: str | None = None,
        area_units: AreaUnits = "m2",
        distance_units: DistanceUnits = "m",
        max_groups: int = 100,
    ) -> ToolResult[Aggregation]:
        """Aggregate an expression over a layer's features, optionally per group.

        ``expression="$area", aggregates=["sum"], group_by='"district"', area_units="km2"``
        gives the ellipsoidal area per district in km2 - no helper fields needed. NULLs and
        evaluation errors are left out and counted.

        Args:
            layer: Vector layer id or name.
            expression: Field or expression to aggregate, e.g. ``"population"`` or ``$area``.
            aggregates: Any of count, count_distinct, count_missing, sum, mean, median, min,
                max, range, stdev (sample), majority, minority. Default: count, sum, mean,
                min, max.
            group_by: Field or expression to group by, e.g. ``"district"``.
            filter: Expression choosing the features.
            area_units: Units of $area: m2, km2, ha, acres, ft2, mi2.
            distance_units: Units of $length/$perimeter: m, km, ft, mi, nmi.
            max_groups: Most groups returned (largest first; 1 to 1000).
        """
        result: ToolResult[Aggregation] = ToolResult()
        lyr = vector_layer(resolve_layer(layer))
        wanted = list(aggregates or ["count", "sum", "mean", "min", "max"])
        if not 1 <= max_groups <= MAX_GROUPS:
            raise ToolError(f"max_groups must be 1 to {MAX_GROUPS}.", code="invalid_arguments")
        prep = prepare(
            expression, lyr, result, area_units=area_units, distance_units=distance_units
        )
        group = (
            prepare(group_by, lyr, result, what="group_by", area_units=area_units,
                    distance_units=distance_units)
            if group_by else None
        )  # fmt: skip
        values: dict[Any, list[Any]] = {}
        counts: Counter[Any] = Counter()
        n = nulls = errors = 0
        first_error: str | None = None
        for feat in _features(lyr, prep, result, filter_expr=filter, other=group):
            n += 1
            key = plain(group.evaluate(feat)[0]) if group else None
            key = key if not isinstance(key, (list, dict)) else repr(key)
            counts[key] += 1
            value, error = prep.evaluate(feat)
            value = plain(value)
            if error:
                errors += 1
                first_error = first_error or error
                values.setdefault(key, [])
                continue
            if value is None:
                nulls += 1
            values.setdefault(key, []).append(value)
        everything = [v for vs in values.values() for v in vs]
        _check_numeric(wanted, everything)
        data = Aggregation(
            layer=lyr.name(),
            expression=expression,
            group_by=group_by,
            features=n,
            nulls=nulls,
            errors=errors,
            total=_aggregates(everything, wanted),
            measures=prep.measures,
        )
        if group:
            order = sorted(counts, key=lambda k: (-counts[k], str(k)))
            data.groups = [
                AggregateGroup(k, counts[k], _aggregates(values.get(k, []), wanted))
                for k in order[:max_groups]
            ]
            data.more_groups = max(0, len(order) - max_groups)
            if data.more_groups:
                result.warn(
                    "groups_truncated",
                    f"{len(order)} groups; the {max_groups} largest are returned (total covers "
                    "all). Raise max_groups or filter.",
                    Severity.INFO,
                )
        result.data = data
        _report(result, n, nulls, errors, first_error)
        if n == 0:
            result.warn("no_features", "No feature matched, so there is nothing to aggregate.",
                        Severity.WARNING)  # fmt: skip
        return result


def _features(
    layer: Any,
    prep: Prepared,
    result: ToolResult[Any],
    *,
    filter_expr: str | None = None,
    fids: list[int] | None = None,
    limit: int | None = None,
    other: Prepared | None = None,
) -> Any:
    """Features for evaluation (geometry only if something needs it), at most MAX_SCAN."""
    if fids and filter_expr:
        # QGIS keeps one kind of filter per request: setFilterFids would drop the expression
        # (audit 2026-12-12), so the ids join the expression instead.
        ids = ", ".join(str(int(f)) for f in fids)
        request = prepared_request(layer, f"({filter_expr}) AND $id IN ({ids})", result)
    else:
        request = prepared_request(layer, filter_expr, result)
        if fids:
            request.setFilterFids(fids)
    needs_geometry = prep.needs_geometry or (other is not None and other.needs_geometry)
    if not needs_geometry and not (filter_expr and _needs_geometry(filter_expr)):
        request.setFlags(no_geometry_flag())
    cap = limit if limit is not None else MAX_SCAN
    request.setLimit(cap + (0 if limit is not None else 1))
    for seen, feat in enumerate(layer.getFeatures(request), start=1):
        if limit is None and seen > MAX_SCAN:
            result.complete = False
            result.warn(
                "scan_limit",
                f"Stopped after {MAX_SCAN:,} features; the aggregates cover those only. Filter "
                "to fewer features.",
                Severity.WARNING,
            )
            return
        yield feat
    if fids:
        missing = sorted(set(fids) - {f for f in fids if layer.getFeature(f).isValid()})
        if missing:
            result.warn(
                "fids_not_found",
                f"{len(missing)} feature id(s) are not in '{layer.name()}': "
                f"{', '.join(map(str, missing[:10]))}.",
                Severity.WARNING,
                fids=missing[:100],
            )


def _needs_geometry(text: str) -> bool:
    from qgis.core import QgsExpression

    return bool(QgsExpression(text).needsGeometry())


def _report(
    result: ToolResult[Any], n: int, nulls: int, errors: int, first_error: str | None
) -> None:
    if errors:
        result.warn(
            "evaluation_errors",
            f"The expression failed on {errors} of {n} features ({first_error}); those values "
            "are missing. A field calculation would write NULL there.",
            Severity.CRITICAL if errors == n else Severity.WARNING,
            first_error=first_error,
        )
        if errors == n:
            result.complete = False
    if n and nulls == n:
        result.warn(
            "all_null",
            "Every value is NULL. Common causes: NULL inputs, division by zero (1/0 is NULL), "
            "$length of a polygon (use $perimeter).",
            Severity.WARNING,
        )
    elif nulls:
        result.warn("nulls", f"{nulls} of {n} values are NULL.", Severity.INFO, nulls=nulls)


def _check_numeric(wanted: list[str], values: list[Any]) -> None:
    numeric = [a for a in wanted if a in NUMERIC]
    bad = next((v for v in values if v is not None and not is_number(v)), None)
    if numeric and bad is not None:
        raise ToolError(
            f"{', '.join(numeric)} need numbers, but the expression gives {kind_of(bad)} "
            f"values such as {bad!r}.",
            code="invalid_arguments",
            hint="Use count, count_distinct, min, max, majority for text and dates, or convert "
            'with to_real("field").',
        )


def _aggregates(values: list[Any], wanted: list[str]) -> dict[str, Any]:
    present = [v for v in values if v is not None]
    nums = [float(v) for v in present if is_number(v)]
    out: dict[str, Any] = {}
    for name in wanted:
        out[name] = _one(name, values, present, nums)
    return out


def _one(name: str, values: list[Any], present: list[Any], nums: list[float]) -> Any:
    if name == "count":
        return len(present)
    if name == "count_missing":
        return len(values) - len(present)
    if name == "count_distinct":
        return len({repr(v) for v in present})
    if name in ("majority", "minority"):
        if not present:
            return None
        freq = Counter(repr(v) for v in present)
        pick = max(freq.values()) if name == "majority" else min(freq.values())
        return next(v for v in present if freq[repr(v)] == pick)
    if name in ("min", "max"):
        if not present:
            return None
        try:
            return min(present) if name == "min" else max(present)
        except TypeError:
            return None
    if not nums:
        return None
    if name == "sum":
        return math.fsum(nums)
    if name == "mean":
        return math.fsum(nums) / len(nums)
    if name == "median":
        return statistics.median(nums)
    if name == "range":
        return max(nums) - min(nums)
    if name == "stdev":
        return statistics.stdev(nums) if len(nums) > 1 else None
    raise ToolError(f"Unknown aggregate '{name}'.", code="invalid_arguments")
