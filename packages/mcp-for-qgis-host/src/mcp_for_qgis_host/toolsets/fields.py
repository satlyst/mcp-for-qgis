# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Fields toolset: field calculator, add/rename/delete fields, table and spatial joins.

Each write is checked before and verified after, because QGIS and OGR change or drop values
without a word (measured on QGIS 3.44, docs/research/attributes-expressions-research.md):

- A Shapefile cuts field names to 10 characters; the commit then fails with "field ... is not
  the same" after the fields were added, so every value is lost (NULL).
- GeoPackage and GeoJSON round 2.7 to 3 in an integer field; a memory layer refuses text
  longer than the field and the whole commit fails.
- A table join matches keys as text: integer 1 does not match "01"; with duplicate keys it
  takes one row - the last with the memory cache, the first without.
- A one-to-many spatial join adds rows (sums over the result double count).
"""

from __future__ import annotations

import contextlib
import math
import re
from dataclasses import dataclass
from typing import Any, Literal

from mcp_for_qgis_host.attributes import (
    canonical_fields,
    text_conversion_problem,
    to_json,
    vector_layer,
)
from mcp_for_qgis_host.compat import enum, no_geometry_flag
from mcp_for_qgis_host.exprs import AreaUnits, DistanceUnits, is_number, kind_of, plain, prepare
from mcp_for_qgis_host.refs import FieldRef, LayerRef
from mcp_for_qgis_host.toolsets.layers import resolve_layer
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool

FieldType = Literal["integer", "integer64", "double", "string", "date", "datetime", "boolean"]
_QT_TYPE = {
    "integer": "Int", "integer64": "LongLong", "double": "Double", "string": "QString",
    "date": "QDate", "datetime": "QDateTime", "boolean": "Bool",
}  # fmt: skip
#: Field-name limits by OGR storage type (bytes).
NAME_LIMITS = {"ESRI Shapefile": 10}
#: Examples of changed values reported.
EXAMPLES = 5

Predicate = Literal["intersects", "contains", "equals", "touches", "overlaps", "within", "crosses"]
_PREDICATES = ["intersects", "contains", "equals", "touches", "overlaps", "within", "crosses"]
JoinMethod = Literal["first", "all", "largest_overlap", "summary"]
Summary = Literal[
    "count", "unique", "min", "max", "range", "sum", "mean", "median", "stddev", "minority",
    "majority",
]  # fmt: skip
_SUMMARIES = [
    "count", "unique", "min", "max", "range", "sum", "mean", "median", "stddev", "minority",
    "majority",
]  # fmt: skip


@dataclass
class FieldSummary:
    """A field."""

    name: str
    type: str
    length: int = 0
    precision: int = 0
    origin: str = "provider"
    expression: str | None = None


@dataclass
class FieldChange:
    """The fields of a layer after a change.

    Args:
        layer: Layer name.
        changed: Field names added, renamed (new names) or deleted.
        fields: All fields after the change.
        saved: True if written to the data source; False if left in the layer's open edit
            session (the user is editing it) or held in the project (virtual fields, joins).
    """

    layer: str
    changed: list[str]
    fields: list[FieldSummary]
    saved: bool


@dataclass
class Calculation:
    """A field calculation.

    Args:
        layer: Layer name.
        field: Field written (its name as stored).
        type: Field type.
        created: True if the field was created.
        virtual: True for a virtual field (expression kept in the project, computed live).
        features: Features the expression was evaluated on.
        written: Values written.
        nulls: Values that are NULL.
        errors: Features where the expression failed (written as NULL).
        measures: What each measurement means (method, ellipsoid, units).
        sample: First values as stored (read back).
        saved: False if left in the layer's open edit session.
    """

    layer: str
    field: str
    type: str
    created: bool
    virtual: bool
    features: int
    written: int
    nulls: int
    errors: int
    measures: list[str]
    sample: list[dict[str, Any]]
    saved: bool


@dataclass
class TableJoin:
    """A table join and how well its keys matched.

    Args:
        layer: Target layer.
        join_layer: Layer joined.
        field: Key field of the target layer.
        join_field: Key field of the joined layer.
        fields_added: Joined fields as they appear on the target layer.
        features: Target features.
        matched: Target features whose key found a row.
        unmatched: Target features whose key found none (their joined fields are NULL).
        null_keys: Target features with a NULL key.
        duplicate_keys: Keys that occur more than once in the joined layer.
        unmatched_examples: Some keys that found no row.
    """

    layer: str
    join_layer: str
    field: str
    join_field: str
    fields_added: list[str]
    features: int
    matched: int
    unmatched: int
    null_keys: int
    duplicate_keys: int
    unmatched_examples: list[str]


@dataclass
class SpatialJoinResult:
    """A spatial join, written to a new layer.

    Args:
        layer: The new layer's name.
        layer_id: Its id.
        features: Features in the new layer.
        input_features: Features of the input layer.
        joined: Input features that matched at least one feature.
        unmatched: Input features that matched none.
        extra_rows: Rows added by a one-to-many join (input features repeated).
        fields_added: Fields added from the join layer.
        predicates: Spatial tests used.
        method: first, all, largest_overlap or summary.
    """

    layer: str
    layer_id: str
    features: int
    input_features: int
    joined: int
    unmatched: int
    extra_rows: int
    fields_added: list[str]
    predicates: list[str]
    method: str


class FieldsToolset(Toolset):
    """Change a layer's fields and their values; join attributes from other layers."""

    name = "fields"
    description = (
        "Field calculator (stored or virtual fields, units stated), add/rename/delete fields, "
        "table joins with key checks, and spatial joins."
    )

    @tool(destructive=True)
    def calculate(
        self,
        layer: LayerRef,
        field: str,
        expression: str,
        *,
        filter: str | None = None,
        type: FieldType | None = None,
        overwrite: bool = False,
        virtual: bool = False,
        area_units: AreaUnits = "m2",
        distance_units: DistanceUnits = "m",
    ) -> ToolResult[Calculation]:
        """Fill a field from an expression (the QGIS field calculator).

        A new field is created (type from the values unless given). Values are computed and
        checked against the field before anything is written (text too long, not a number,
        rounding into an integer field), then read back to verify. Existing values are
        replaced only with ``overwrite=true``. ``virtual=true`` keeps the expression in the
        project instead (computed live, nothing written to the data).

        Args:
            layer: Vector layer id or name.
            field: Field to fill (created if missing).
            expression: QGIS expression, e.g. ``$area`` with area_units="km2", or
                ``"pop" / ($area / 1e6)``.
            filter: Only update features matching this expression.
            type: Type of a new field: integer, integer64, double, string, date, datetime,
                boolean (default: from the values).
            overwrite: Allow replacing values of an existing field.
            virtual: Make a virtual field (no data written; saved with the project).
            area_units: Units of $area: m2, km2, ha, acres, ft2, mi2.
            distance_units: Units of $length/$perimeter: m, km, ft, mi, nmi.
        """
        result: ToolResult[Calculation] = ToolResult()
        lyr = vector_layer(resolve_layer(layer))
        prep = prepare(
            expression, lyr, result, area_units=area_units, distance_units=distance_units
        )
        existing = _find_field(lyr, field)
        if existing is not None:
            origin = _origin(lyr, existing)
            if origin == "join":
                raise ToolError(
                    f"'{existing}' comes from a join; it cannot be written here.",
                    code="invalid_arguments",
                    hint="Edit the joined layer, or calculate into a new field.",
                )
            if not overwrite:
                raise ToolError(
                    f"'{lyr.name()}' already has a field '{existing}'.",
                    code="already_exists",
                    hint="Pass overwrite=true to replace its values, or choose a new field name.",
                )
            if (origin == "virtual") != virtual:
                raise ToolError(
                    f"'{existing}' is {'a virtual' if origin == 'virtual' else 'a stored'} "
                    "field; delete it first to change that.",
                    code="invalid_arguments",
                )
        if virtual:
            return _calculate_virtual(
                lyr, field, existing=existing, expression=expression, prep=prep, kind=type,
                filter_expr=filter, result=result,
            )  # fmt: skip
        return _calculate_stored(
            lyr, field, existing=existing, prep=prep, kind=type, filter_expr=filter,
            result=result,
        )  # fmt: skip

    @tool(destructive=False)
    def add(
        self,
        layer: LayerRef,
        name: str,
        type: FieldType,
        *,
        length: int = 0,
        precision: int = 0,
        alias: str | None = None,
    ) -> ToolResult[FieldChange]:
        """Add an empty field (attribute-table column), written to the data source.

        Args:
            layer: Vector layer id or name.
            name: New field name.
            type: integer, integer64, double, string, date, datetime or boolean.
            length: Maximum text length / number width (0: the format's default).
            precision: Decimals for double fields (0: default).
            alias: Display name (saved with the project).
        """
        result: ToolResult[FieldChange] = ToolResult()
        lyr = vector_layer(resolve_layer(layer))
        _check_new_name(lyr, name)
        saved = _add_field(lyr, _make_field(name, type, length, precision), result)
        if alias:
            lyr.setFieldAlias(lyr.fields().indexFromName(_actual_name(lyr, name)), alias)
        result.data = _change(lyr, [_actual_name(lyr, name)], saved)
        return result

    @tool(destructive=True)
    def rename(self, layer: LayerRef, field: FieldRef, new_name: str) -> ToolResult[FieldChange]:
        """Rename a field (written to the data source; virtual fields in the project).

        Styles, labels and filters that use the old name are reported: they stop working.

        Args:
            layer: Vector layer id or name.
            field: Current field name.
            new_name: New field name.
        """
        result: ToolResult[FieldChange] = ToolResult()
        lyr = vector_layer(resolve_layer(layer))
        old = canonical_fields(lyr, [field], result)[0]
        idx = lyr.fields().indexFromName(old)
        origin = _origin(lyr, old)
        if origin == "join":
            raise ToolError(
                f"'{old}' comes from a join and cannot be renamed.",
                code="invalid_arguments",
                hint="Change the join's prefix instead.",
            )
        if new_name.lower() != old.lower():
            _check_new_name(lyr, new_name)
        _warn_usage(lyr, old, result, "renamed")
        if origin == "virtual":
            lyr.renameAttribute(idx, new_name)
            result.data = _change(lyr, [new_name], False)
            return result
        _capability(lyr, "RenameAttributes", "rename fields")
        saved = _edit(lyr, lambda: lyr.renameAttribute(idx, new_name), result, "rename the field")
        actual = _actual_name(lyr, new_name)
        if saved and old in {f.name() for f in lyr.dataProvider().fields()}:
            raise ToolError(f"QGIS reported success, but '{old}' is still in the data source.",
                            code="write_failed")  # fmt: skip
        result.data = _change(lyr, [actual], saved)
        return result

    @tool(destructive=True)
    def delete(self, layer: LayerRef, fields: list[FieldRef]) -> ToolResult[FieldChange]:
        """Delete fields and their values from a vector layer (virtual fields from the project).

        Styles, labels and filters that use them are reported: they stop working.

        Args:
            layer: Vector layer id or name.
            fields: Field names to delete.
        """
        result: ToolResult[FieldChange] = ToolResult()
        lyr = vector_layer(resolve_layer(layer))
        if not fields:
            raise ToolError("Give at least one field to delete.", code="invalid_arguments")
        names = canonical_fields(lyr, fields, result)
        pk = {lyr.fields().at(i).name() for i in lyr.dataProvider().pkAttributeIndexes()}
        for name in names:
            if _origin(lyr, name) == "join":
                raise ToolError(f"'{name}' comes from a join.", code="invalid_arguments",
                                hint="Remove the join with fields.unjoin.")  # fmt: skip
            if name in pk:
                raise ToolError(f"'{name}' is the layer's primary key and cannot be deleted.",
                                code="invalid_arguments")  # fmt: skip
            _warn_usage(lyr, name, result, "deleted")
        virtual = [n for n in names if _origin(lyr, n) == "virtual"]
        stored = [n for n in names if n not in virtual]
        for name in virtual:
            lyr.removeExpressionField(lyr.fields().indexFromName(name))
        saved = False
        if stored:
            _capability(lyr, "DeleteAttributes", "delete fields")
            idxs = [lyr.fields().indexFromName(n) for n in stored]
            saved = _edit(lyr, lambda: lyr.deleteAttributes(idxs), result, "delete the fields")
            left = {f.name() for f in lyr.dataProvider().fields()} & set(stored)
            if saved and left:
                raise ToolError(f"QGIS reported success, but {', '.join(sorted(left))} are "
                                "still in the data source.", code="write_failed")  # fmt: skip
        result.data = _change(lyr, names, saved)
        return result

    @tool(destructive=False)
    def join(
        self,
        layer: LayerRef,
        join_layer: LayerRef,
        field: FieldRef,
        join_field: FieldRef,
        *,
        fields: list[FieldRef] | None = None,
        prefix: str | None = None,
    ) -> ToolResult[TableJoin]:
        """Join attributes of another layer or table by a key field (a live QGIS join).

        Reports how many features matched, keys that differ only in format ('01' vs 1),
        and duplicate keys (a one-to-one join takes the last matching row). The joined
        fields live in the project, not the data source; layers.export writes them out.

        Args:
            layer: Target vector layer.
            join_layer: Layer or table providing the attributes.
            field: Key field of the target layer.
            join_field: Key field of the joined layer.
            fields: Fields to join (default: all but the key).
            prefix: Prefix for joined field names (default: "<join layer name>_").
        """
        result: ToolResult[TableJoin] = ToolResult()
        from qgis.core import QgsVectorLayerJoinInfo

        lyr = vector_layer(resolve_layer(layer))
        src = vector_layer(resolve_layer(join_layer))
        if src.id() == lyr.id():
            raise ToolError("A layer cannot be joined to itself.", code="invalid_arguments")
        if any(j.joinLayerId() == src.id() for j in lyr.vectorJoins()):
            raise ToolError(
                f"'{src.name()}' is already joined to '{lyr.name()}'.",
                code="already_exists",
                hint="Remove it first with fields.unjoin.",
            )
        key = canonical_fields(lyr, [field], result)[0]
        jkey = canonical_fields(src, [join_field], result)[0]
        subset = canonical_fields(src, fields, result) if fields else None
        stats = _key_match(lyr, key, src, jkey)
        extra = {k: stats.pop(k) for k in ("_near", "_dup_examples", "_join_examples")}
        before = [f.name() for f in lyr.fields()]
        info = QgsVectorLayerJoinInfo()
        info.setJoinLayer(src)
        info.setJoinFieldName(jkey)
        info.setTargetFieldName(key)
        info.setUsingMemoryCache(True)
        if subset is not None:
            info.setJoinFieldNamesSubset(subset)
        if prefix is not None:
            info.setPrefix(prefix)
        if not lyr.addJoin(info):
            raise ToolError("QGIS refused the join.", code="join_failed")
        added = [f.name() for f in lyr.fields() if f.name() not in before]
        data = TableJoin(
            layer=lyr.name(), join_layer=src.name(), field=key, join_field=jkey,
            fields_added=added, **stats,
        )  # fmt: skip
        _join_warnings(data, extra, result)
        result.data = data
        return result

    @tool(destructive=False, idempotent=True)
    def unjoin(self, layer: LayerRef, join_layer: LayerRef) -> dict[str, Any]:
        """Remove a table join (the joined fields disappear; no data is changed).

        Args:
            layer: Target vector layer.
            join_layer: The joined layer.
        """
        lyr = vector_layer(resolve_layer(layer))
        joins = {j.joinLayerId(): j for j in lyr.vectorJoins()}
        src = None
        try:
            src = resolve_layer(join_layer)
        except ToolError:
            src = None
        jid = src.id() if src is not None else join_layer
        if jid not in joins:
            names = [
                j.joinLayer().name() if j.joinLayer() else j.joinLayerId() for j in joins.values()
            ]
            raise ToolError(
                f"'{join_layer}' is not joined to '{lyr.name()}'.",
                code="not_found",
                hint=f"Joined layers: {', '.join(names) or 'none'}.",
            )
        lyr.removeJoin(jid)
        return {"layer": lyr.name(), "removed": src.name() if src is not None else jid,
                "fields": [f.name() for f in lyr.fields()]}  # fmt: skip

    @tool(destructive=False)
    def spatial_join(
        self,
        layer: LayerRef,
        join_layer: LayerRef,
        *,
        predicates: list[Predicate] | None = None,
        method: JoinMethod = "first",
        fields: list[FieldRef] | None = None,
        summaries: list[Summary] | None = None,
        keep_unmatched: bool = True,
        prefix: str = "",
        name: str | None = None,
    ) -> ToolResult[SpatialJoinResult]:
        """Join attributes by location into a new layer (QGIS "Join attributes by location").

        Layers in different CRSs are handled (the join layer is reprojected on the fly).
        Reports matched and unmatched features, and the rows a one-to-many join adds.

        Args:
            layer: Layer whose features get attributes (its geometries are kept).
            join_layer: Layer providing attributes.
            predicates: Spatial tests, any of intersects, contains, equals, touches,
                overlaps, within, crosses (a feature of ``layer`` <test> a join feature;
                default intersects).
            method: first (one-to-one, first match), largest_overlap (one-to-one),
                all (one row per match: features repeat), summary (statistics of all
                matches, e.g. count and sum).
            fields: Join-layer fields to add (default: all).
            summaries: For method=summary: count, unique, min, max, range, sum, mean, median,
                stddev, minority, majority (default count, sum, mean).
            keep_unmatched: Keep features with no match (their joined fields are NULL).
            prefix: Prefix for joined field names (not for summary).
            name: Name of the new layer (default "<layer> + <join layer>").
        """
        result: ToolResult[SpatialJoinResult] = ToolResult()
        return _spatial_join(
            result, vector_layer(resolve_layer(layer)), vector_layer(resolve_layer(join_layer)),
            predicates=[str(p) for p in predicates or ["intersects"]], method=method,
            fields=fields, summaries=[str(x) for x in summaries] if summaries else None,
            keep_unmatched=keep_unmatched, prefix=prefix, name=name,
        )  # fmt: skip


# ----------------------------------------------------------------------------------------
# Helpers: fields
# ----------------------------------------------------------------------------------------


def _find_field(layer: Any, name: str) -> str | None:
    names = [f.name() for f in layer.fields()]
    if name in names:
        return name
    hits = [n for n in names if n.lower() == name.lower()]
    return hits[0] if len(hits) == 1 else None


def _origin(layer: Any, name: str) -> str:
    """provider, join, virtual (expression) or edit (added in an open edit session)."""
    origin = layer.fields().fieldOrigin(layer.fields().indexFromName(name))
    # Qgis.FieldOrigin (3.38+, "FieldOrigin.Join") or the older QgsFields ints (2 = join).
    label = str(getattr(origin, "name", origin))
    by_int = {"2": "join", "3": "edit", "4": "virtual"}
    for key, kind in (("Join", "join"), ("Expression", "virtual"), ("Edit", "edit")):
        if key in label:
            return kind
    return by_int.get(label, "provider")


def _make_field(name: str, kind: str, length: int = 0, precision: int = 0) -> Any:
    from qgis.core import QgsField
    from qgis.PyQt.QtCore import QMetaType

    if kind not in _QT_TYPE:
        raise ToolError(f"type must be one of {', '.join(_QT_TYPE)}.", code="invalid_arguments")
    fld = QgsField(name, enum(QMetaType, "Type", _QT_TYPE[kind]))
    if length:
        fld.setLength(length)
    if precision:
        fld.setPrecision(precision)
    return fld


def _type_name(fld: Any) -> str:
    from qgis.PyQt.QtCore import QMetaType

    for kind, qt in _QT_TYPE.items():
        if fld.type() == enum(QMetaType, "Type", qt):
            return kind
    return str(fld.typeName()).lower() or "unknown"


def _storage(layer: Any) -> str:
    return str(layer.dataProvider().storageType() or "")


def _check_new_name(layer: Any, name: str) -> None:
    if not name or not name.strip():
        raise ToolError("The field name is empty.", code="invalid_arguments")
    clash = _find_field(layer, name) or next(
        (f.name() for f in layer.fields() if f.name().lower() == name.lower()), None
    )
    if clash:
        raise ToolError(f"'{layer.name()}' already has a field '{clash}'.",
                        code="already_exists", hint="Choose another name.")  # fmt: skip
    limit = NAME_LIMITS.get(_storage(layer))
    if limit and len(name.encode()) > limit:
        raise ToolError(
            f"{_storage(layer)} field names are at most {limit} characters; '{name}' would be "
            f"cut to '{name.encode()[:limit].decode(errors='ignore')}' (and the values lost).",
            code="invalid_arguments",
            hint=f"Use a name of {limit} characters or fewer, or export to GeoPackage first.",
        )


def _capability(layer: Any, cap: str, what: str) -> None:
    from qgis.core import QgsVectorDataProvider

    flag = enum(QgsVectorDataProvider, "Capability", cap)
    if not layer.dataProvider().capabilities() & flag:
        raise ToolError(
            f"'{layer.name()}' ({layer.providerType()}) cannot {what}.",
            code="not_supported",
            hint="Export it to GeoPackage (layers.export) and work on the copy, or use "
            "virtual=true in fields.calculate.",
        )


def _edit(layer: Any, change: Any, result: ToolResult[Any], what: str) -> bool:
    """Apply ``change`` in an edit session and commit it; True if saved to the data source.

    A layer the user is already editing keeps the change in its edit session (not saved).
    """
    if layer.isEditable():
        if change() is False:
            raise ToolError(f"QGIS could not {what}.", code="write_failed")
        layer.updateFields()
        result.warn(
            "in_edit_session",
            f"'{layer.name()}' was already being edited, so the change is in its edit session "
            "and not saved yet. Save or discard the edits in QGIS.",
            Severity.WARNING,
        )
        return False
    if not layer.startEditing():
        raise ToolError(f"'{layer.name()}' cannot be edited.", code="not_supported")
    ok = change()
    if ok is False:
        layer.rollBack()
        raise ToolError(f"QGIS could not {what}.", code="write_failed")
    if not layer.commitChanges():
        errors = [str(e) for e in layer.commitErrors()]
        layer.rollBack()
        raise ToolError(f"Saving failed, nothing was changed: {'; '.join(errors[-3:])}",
                        code="write_failed", details={"errors": errors})  # fmt: skip
    return True


def _add_field(layer: Any, fld: Any, result: ToolResult[Any]) -> bool:
    _capability(layer, "AddAttributes", "add fields")
    supported = [t.mTypeDesc for t in layer.dataProvider().nativeTypes()]

    def add() -> bool:
        if not layer.addAttribute(fld):
            raise ToolError(
                f"{layer.dataProvider().storageType() or layer.providerType()} does not support "
                f"a {_type_name(fld)} field.",
                code="not_supported",
                hint=f"Supported: {', '.join(supported)}." if supported else None,
            )
        return True

    try:
        saved = _edit(layer, add, result, "add the field")
    except ToolError:
        if layer.isEditable() and not layer.isModified():
            layer.rollBack()
        raise
    if saved and fld.name() not in {f.name() for f in layer.fields()}:
        actual = layer.fields().at(layer.fields().count() - 1).name()
        result.warn(
            "field_renamed",
            f"The data source stored the field as '{actual}', not '{fld.name()}'.",
            Severity.CRITICAL,
            stored_as=actual,
        )
    return saved


def _actual_name(layer: Any, name: str) -> str:
    found = _find_field(layer, name)
    return found if found else layer.fields().at(layer.fields().count() - 1).name()


def _change(layer: Any, changed: list[str], saved: bool) -> FieldChange:
    out = []
    for i, f in enumerate(layer.fields()):
        origin = _origin(layer, f.name())
        out.append(FieldSummary(
            f.name(), _type_name(f), int(f.length()), int(f.precision()), origin,
            layer.expressionField(i) if origin == "virtual" else None,
        ))  # fmt: skip
    return FieldChange(layer.name(), changed, out, saved)


def _warn_usage(layer: Any, name: str, result: ToolResult[Any], what: str) -> None:
    """Report styles, labels, filters, virtual fields and joins that use ``name``."""
    from qgis.core import QgsExpression, QgsRenderContext

    users: list[str] = []
    renderer = layer.renderer() if hasattr(layer, "renderer") else None
    if renderer is not None:
        with contextlib.suppress(Exception):  # some renderers cannot answer headless
            if name in renderer.usedAttributes(QgsRenderContext()):
                users.append("the layer style")
    if layer.labelsEnabled() and layer.labeling() is not None:
        with contextlib.suppress(Exception):  # rule-based labeling has no single settings
            settings = layer.labeling().settings()
            text = settings.fieldName
            used = (name in QgsExpression(text).referencedColumns()) if settings.isExpression \
                else text == name  # fmt: skip
            if used:
                users.append("the labels")
    subset = layer.subsetString()
    if subset and re.search(rf'(?<![\w"]){re.escape(name)}(?![\w"])|"{re.escape(name)}"', subset):
        users.append("the layer filter")
    for i, f in enumerate(layer.fields()):
        if (
            _origin(layer, f.name()) == "virtual"
            and f.name() != name
            and name in QgsExpression(layer.expressionField(i)).referencedColumns()
        ):
            users.append(f"virtual field '{f.name()}'")
    for j in layer.vectorJoins():
        if j.targetFieldName() == name:
            users.append(f"the join with '{j.joinLayer().name() if j.joinLayer() else '?'}'")
    if users:
        result.warn(
            "field_in_use",
            f"'{name}' is used by {', '.join(users)}; once it is {what} they show nothing or "
            "fail. Update them (style.vector, style.labels, layers filter).",
            Severity.WARNING,
            used_by=users,
        )


# ----------------------------------------------------------------------------------------
# Helpers: field calculator
# ----------------------------------------------------------------------------------------


def _infer_type(values: list[Any]) -> str:
    kinds = {kind_of(v) for v in values if plain(v) is not None}
    if not kinds:
        raise ToolError(
            "Every value is NULL, so there is nothing to write and no type to infer.",
            code="evaluation_failed",
            hint="Check the expression with expressions.evaluate (errors and NULLs are listed).",
        )
    if kinds == {"boolean"}:
        return "boolean"
    if kinds == {"integer"}:
        big = any(abs(int(v)) > 2**31 - 1 for v in values if is_number(plain(v)))
        return "integer64" if big else "integer"
    if kinds <= {"integer", "number"}:
        return "double"
    if kinds == {"date"}:
        return "date"
    if kinds <= {"date", "datetime"}:
        return "datetime"
    if "geometry" in kinds:
        raise ToolError(
            "The expression gives geometries, which cannot be stored in a field.",
            code="invalid_arguments",
            hint="Use geom_to_wkt(...) for text, or processing (geometry by expression).",
        )
    return "string"


def _compute(
    layer: Any, prep: Any, filter_expr: str | None, result: ToolResult[Any]
) -> tuple[dict[int, Any], int, str | None]:
    from mcp_for_qgis_host.attributes import prepared_request

    request = prepared_request(layer, filter_expr, result)
    needs_geom = prep.needs_geometry or bool(filter_expr and _expr_needs_geometry(filter_expr))
    if not needs_geom:
        request.setFlags(no_geometry_flag())
    values: dict[int, Any] = {}
    errors = 0
    first: str | None = None
    for feat in layer.getFeatures(request):
        value, error = prep.evaluate(feat)
        if error:
            errors += 1
            first = first or f"feature {feat.id()}: {error}"
            value = None
        values[int(feat.id())] = value
    return values, errors, first


def _expr_needs_geometry(text: str) -> bool:
    from qgis.core import QgsExpression

    return bool(QgsExpression(text).needsGeometry())


def _convert(fld: Any, values: dict[int, Any], result: ToolResult[Any]) -> dict[int, Any]:
    """Values converted to the field's type; refuses values that cannot be stored."""
    out: dict[int, Any] = {}
    failed: list[str] = []
    rounded: list[str] = []
    for fid, value in values.items():
        if plain(value) is None:
            out[fid] = None
            continue
        try:
            conv = fld.convertCompatible(value)
        except ValueError as exc:
            failed.append(f"feature {fid}: {str(exc).split(': ', 1)[-1]}")
            continue
        if is_number(value) and is_number(plain(conv)) and float(conv) != float(value):
            rounded.append(f"{value!r} -> {conv!r}")
        problem = text_conversion_problem(value, plain(conv)) if isinstance(value, str) else None
        if problem:
            failed.append(f"feature {fid}: {problem}")
            continue
        out[fid] = conv
    if failed:
        raise ToolError(
            f"{len(failed)} value(s) cannot be stored in the {_type_name(fld)} field "
            f"'{fld.name()}' (nothing was written): {'; '.join(failed[:3])}.",
            code="invalid_arguments",
            hint="Use a new field (its type follows the values), a longer text field, or "
            "convert in the expression (to_int, to_real, left(...)).",
            details={"failed": failed[:50]},
        )
    if rounded:
        result.warn(
            "rounded",
            f"{len(rounded)} value(s) were rounded to fit the {_type_name(fld)} field "
            f"'{fld.name()}', e.g. {', '.join(rounded[:EXAMPLES])}.",
            Severity.WARNING,
            examples=rounded[:EXAMPLES],
        )
    return out


def _calculate_stored(
    layer: Any,
    name: str,
    *,
    existing: str | None,
    prep: Any,
    kind: str | None,
    filter_expr: str | None,
    result: ToolResult[Calculation],
) -> ToolResult[Calculation]:
    _capability(layer, "ChangeAttributeValues", "change values")
    values, errors, first_error = _compute(layer, prep, filter_expr, result)
    if not values:
        raise ToolError("No feature matched, so nothing was written.", code="no_features")
    if errors == len(values):
        raise ToolError(
            f"The expression failed on every feature ({first_error}); nothing was written.",
            code="evaluation_failed",
        )
    created = existing is None
    if created:
        _check_new_name(layer, name)
        kind = kind or _infer_type(list(values.values()))
        length = 0
        if kind == "string" and _storage(layer) == "ESRI Shapefile":
            longest = max((len(str(plain(v))) for v in values.values() if plain(v)), default=1)
            if longest > 254:
                raise ToolError(
                    "Shapefile text fields hold at most 254 characters; the "
                    f"longest value has {longest}.",
                    code="invalid_arguments",
                )
            length = max(longest, 1)
        fld = _make_field(name, kind, length)
    else:
        fld = layer.fields().field(existing)
    converted = _convert(fld, values, result)
    editing = layer.isEditable()
    if created:
        _add_field(layer, fld, result)
        if result.warnings and any(w.code == "field_renamed" for w in result.warnings):
            name = layer.fields().at(layer.fields().count() - 1).name()
    stored = existing or _actual_name(layer, name)
    idx = layer.fields().indexFromName(stored)

    def write() -> bool:
        return all(layer.changeAttributeValue(fid, idx, v) for fid, v in converted.items())

    try:
        saved = _edit(layer, write, result, "write the values")
    except ToolError as exc:
        if created and not editing:
            _drop_field(layer, stored)
            exc.details = {**(exc.details or {}), "field_removed": stored}
        raise
    sample = _verify(layer, stored, converted, result, saved)
    nulls = sum(1 for v in converted.values() if plain(v) is None)
    if errors:
        result.warn(
            "evaluation_errors",
            f"The expression failed on {errors} of {len(values)} features ({first_error}); "
            "NULL was written there.",
            Severity.WARNING,
            first_error=first_error,
        )
    if nulls > errors:
        result.warn("nulls", f"{nulls} of {len(values)} values are NULL.", Severity.INFO)
    result.data = Calculation(
        layer=layer.name(), field=stored, type=_type_name(layer.fields().field(stored)),
        created=created, virtual=False, features=len(values), written=len(converted),
        nulls=nulls, errors=errors, measures=prep.measures, sample=sample, saved=saved,
    )  # fmt: skip
    return result


def _drop_field(layer: Any, name: str) -> None:
    idx = layer.fields().indexFromName(name)
    if idx >= 0 and layer.startEditing():
        layer.deleteAttribute(idx)
        if not layer.commitChanges():
            layer.rollBack()


def _verify(
    layer: Any, name: str, intended: dict[int, Any], result: ToolResult[Any], saved: bool
) -> list[dict[str, Any]]:
    """Read the values back (from the data source when saved) and report any that changed."""
    from qgis.core import QgsFeatureRequest

    source = layer.dataProvider() if saved else layer
    fields = source.fields()
    idx = fields.indexFromName(name)
    if idx < 0:
        raise ToolError(f"The field '{name}' is not in the data source after saving.",
                        code="write_failed")  # fmt: skip
    request = QgsFeatureRequest().setFilterFids(list(intended))
    request.setFlags(no_geometry_flag())
    request.setSubsetOfAttributes([idx])
    changed: list[str] = []
    lost = 0
    sample: list[dict[str, Any]] = []
    for feat in source.getFeatures(request):
        got = to_json(feat.attributes()[idx])
        want = plain(intended.get(int(feat.id())))
        if len(sample) < 10:
            sample.append({"fid": int(feat.id()), "value": got})
        if not _same(got, want):
            if got is None:
                lost += 1
            changed.append(f"feature {feat.id()}: {want!r} -> {got!r}")
    if changed:
        result.warn(
            "changed_on_write",
            f"{len(changed)} value(s) read back differ from what was written"
            f"{f' ({lost} became NULL)' if lost else ''}: {'; '.join(changed[:EXAMPLES])}.",
            Severity.CRITICAL if lost else Severity.WARNING,
            examples=changed[:EXAMPLES],
        )
        if lost:
            result.complete = False
    return sample


def _same(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if is_number(a) and is_number(b):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-9)
    if isinstance(a, str) and isinstance(b, str) and "T" in a and "T" in b:
        return a.rstrip("Z")[:19] == b.rstrip("Z")[:19]
    return bool(a == b) or str(a) == str(b)


def _calculate_virtual(
    layer: Any,
    name: str,
    *,
    existing: str | None,
    expression: str,
    prep: Any,
    kind: str | None,
    filter_expr: str | None,
    result: ToolResult[Calculation],
) -> ToolResult[Calculation]:
    from qgis.core import QgsProject

    if filter_expr:
        raise ToolError("A virtual field covers every feature; filter cannot be used.",
                        code="invalid_arguments",
                        hint="Use if(condition, value, NULL) in the expression.")  # fmt: skip
    project = QgsProject.instance()
    if prep.measures and project.ellipsoid() in ("", "NONE"):
        # QgsProject.ellipsoid() is NONE while the project has no CRS, whatever was set.
        ellipsoid = layer.crs().ellipsoidAcronym() or "EPSG:7030"
        crs_set = not project.crs().isValid()
        if crs_set:
            project.setCrs(layer.crs(), True)
        project.setEllipsoid(ellipsoid)
        also = ", which is now also the project CRS" if crs_set else ""
        result.warn(
            "ellipsoid_set",
            "The project had no ellipsoid, so QGIS would compute this virtual field in degrees "
            f"scaled at the equator; the project now uses {project.ellipsoid()} (from the "
            f"layer CRS{also}), as QGIS desktop does.",
            Severity.INFO,
        )
    from qgis.core import QgsUnitTypes

    units = (prep.expression.areaUnits(), prep.expression.distanceUnits())
    if units != (project.areaUnits(), project.distanceUnits()) and prep.measures:
        raise ToolError(
            "A virtual field measures in the project's units "
            f"({QgsUnitTypes.toAbbreviatedString(project.areaUnits())}, "
            f"{QgsUnitTypes.toAbbreviatedString(project.distanceUnits())}), not "
            "area_units/distance_units.",
            code="invalid_arguments",
            hint="Convert in the expression ($area / 1e6 for km2), or use a stored field.",
        )
    sample_values, errors, first = _compute(layer, prep, None, result)
    if existing is not None:
        idx = layer.fields().indexFromName(existing)
        layer.updateExpressionField(idx, expression)
        stored = existing
    else:
        _check_new_name(layer, name)
        kind = kind or _infer_type(list(sample_values.values()))
        if not layer.addExpressionField(expression, _make_field(name, kind)):
            raise ToolError("QGIS refused the virtual field.", code="write_failed")
        stored = name
    sample = _verify(layer, stored, sample_values, result, False)
    nulls = sum(1 for v in sample_values.values() if plain(v) is None)
    if errors:
        result.warn("evaluation_errors", f"The expression fails on {errors} features "
                    f"({first}); they show NULL.", Severity.WARNING)  # fmt: skip
    QgsProject.instance().setDirty(True)
    result.data = Calculation(
        layer=layer.name(), field=stored, type=_type_name(layer.fields().field(stored)),
        created=existing is None, virtual=True, features=len(sample_values), written=0,
        nulls=nulls, errors=errors, measures=prep.measures, sample=sample, saved=False,
    )  # fmt: skip
    return result


# ----------------------------------------------------------------------------------------
# Helpers: joins
# ----------------------------------------------------------------------------------------


def _key(value: Any) -> str | None:
    """A join key as QGIS compares it (QVariant::toString)."""
    value = to_json(value)
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value)


def _normal(key: str) -> str:
    k = key.strip().lower()
    stripped = k.lstrip("0")
    return stripped if stripped else ("0" if k else k)


def _key_values(layer: Any, name: str) -> list[str | None]:
    from qgis.core import QgsFeatureRequest

    request = QgsFeatureRequest().setFlags(no_geometry_flag())
    request.setSubsetOfAttributes([name], layer.fields())
    return [_key(f[name]) for f in layer.getFeatures(request)]


def _key_match(layer: Any, key: str, src: Any, jkey: str) -> dict[str, Any]:
    targets = _key_values(layer, key)
    joins = [k for k in _key_values(src, jkey) if k is not None]
    counts: dict[str, int] = {}
    for k in joins:
        counts[k] = counts.get(k, 0) + 1
    normal = {_normal(k) for k in joins}
    matched = unmatched = nulls = near = 0
    examples: list[str] = []
    for t in targets:
        if t is None:
            nulls += 1
        elif t in counts:
            matched += 1
        else:
            unmatched += 1
            near += _normal(t) in normal
            if len(examples) < EXAMPLES and t not in examples:
                examples.append(t)
    return {
        "features": len(targets), "matched": matched, "unmatched": unmatched,
        "null_keys": nulls, "duplicate_keys": sum(1 for c in counts.values() if c > 1),
        "unmatched_examples": examples, "_near": near,
        "_dup_examples": [k for k, c in counts.items() if c > 1][:EXAMPLES],
        "_join_examples": list(counts)[:EXAMPLES],
    }  # fmt: skip


def _join_warnings(data: TableJoin, stats: dict[str, Any], result: ToolResult[Any]) -> None:
    near, dups, sample = stats["_near"], stats["_dup_examples"], stats["_join_examples"]
    if data.features and data.matched == 0:
        result.warn(
            "no_matches",
            f"No feature of '{data.layer}' found a row: keys like "
            f"{', '.join(repr(k) for k in data.unmatched_examples[:3])} vs "
            f"{', '.join(repr(k) for k in sample[:3])} in '{data.join_layer}'. Every joined "
            "field is NULL.",
            Severity.CRITICAL,
        )
        result.complete = False
    elif data.unmatched:
        result.warn(
            "unmatched",
            f"{data.unmatched} of {data.features} features found no row (joined fields NULL), "
            f"e.g. {', '.join(repr(k) for k in data.unmatched_examples[:3])}.",
            Severity.WARNING,
        )
    if near:
        result.warn(
            "key_format",
            f"{near} unmatched key(s) would match ignoring leading zeros, spaces or case "
            "('01' vs 1): QGIS compares keys as text. Make a matching key with "
            'fields.calculate (to_int("code"), lpad("code", 2, \'0\')) and join on it.',
            Severity.WARNING,
        )
    if data.duplicate_keys:
        result.warn(
            "duplicate_keys",
            f"{data.duplicate_keys} key(s) occur more than once in '{data.join_layer}' (e.g. "
            f"{', '.join(repr(k) for k in dups[:3])}); each feature gets only the LAST matching "
            "row. To combine them, aggregate first (expressions.aggregate with group_by).",
            Severity.WARNING,
        )
    if data.null_keys:
        result.warn("null_keys", f"{data.null_keys} features have a NULL key and match nothing.",
                    Severity.INFO)  # fmt: skip
    result.warn(
        "join_in_project",
        "The joined fields are held in the project, not written to the data source; "
        "layers.export writes them out.",
        Severity.INFO,
    )


def _spatial_join(
    result: ToolResult[SpatialJoinResult],
    lyr: Any,
    src: Any,
    *,
    predicates: list[str],
    method: str,
    fields: list[str] | None,
    summaries: list[str] | None,
    keep_unmatched: bool,
    prefix: str,
    name: str | None,
) -> ToolResult[SpatialJoinResult]:
    from qgis.core import QgsProcessingContext, QgsProcessingFeedback, QgsProject

    from mcp_for_qgis_host.runtime import ensure_processing

    if src.id() == lyr.id():
        raise ToolError("Join a layer with another layer, not itself.", code="invalid_arguments")
    bad = [p for p in predicates if p not in _PREDICATES]
    if bad or not predicates:
        raise ToolError(f"predicates must be from {', '.join(_PREDICATES)}.",
                        code="invalid_arguments")  # fmt: skip
    if summaries and method != "summary":
        raise ToolError("summaries need method='summary'.", code="invalid_arguments")
    join_fields = canonical_fields(src, fields, result) if fields else []
    out_name = name or f"{lyr.name()} + {src.name()}"
    if QgsProject.instance().mapLayersByName(out_name):
        raise ToolError(f"A layer named '{out_name}' already exists.", code="already_exists",
                        hint="Pass another name.")  # fmt: skip
    registry = ensure_processing()
    params: dict[str, Any] = {
        "INPUT": lyr, "JOIN": src, "PREDICATE": [_PREDICATES.index(p) for p in predicates],
        "JOIN_FIELDS": join_fields, "DISCARD_NONMATCHING": not keep_unmatched,
        "OUTPUT": "memory:",
    }  # fmt: skip
    wanted = list(summaries or ["count", "sum", "mean"])
    if method == "summary":
        bad = [s for s in wanted if s not in _SUMMARIES]
        if bad:
            raise ToolError(f"summaries must be from {', '.join(_SUMMARIES)}.",
                            code="invalid_arguments")  # fmt: skip
        if "count" not in wanted:
            wanted.insert(0, "count")
        alg_id = "native:joinbylocationsummary"
        params["SUMMARIES"] = [_SUMMARIES.index(s) for s in wanted]
    else:
        alg_id = "native:joinattributesbylocation"
        params["METHOD"] = {"all": 0, "first": 1, "largest_overlap": 2}[method]
        params["PREFIX"] = prefix
        params["NON_MATCHING"] = "memory:"
    alg = registry.algorithmById(alg_id)
    context = QgsProcessingContext()
    context.setProject(QgsProject.instance())
    feedback = QgsProcessingFeedback()
    ok, message = alg.checkParameterValues(params, context)
    if not ok:
        raise ToolError(f"The spatial join was rejected: {message}", code="invalid_arguments")
    from mcp_for_qgis_host.toolsets.processing import run_algorithm

    outputs, ok = run_algorithm(alg, params, context, feedback)
    if not ok or not outputs:
        raise ToolError("The spatial join failed.", code="processing_failed")
    out = context.takeResultLayer(outputs["OUTPUT"])
    if out is None:
        raise ToolError("The spatial join produced no layer.", code="processing_failed")
    n_in = int(lyr.featureCount())
    before = {f.name() for f in lyr.fields()}
    added = [f.name() for f in out.fields() if f.name() not in before]
    n_out = int(out.featureCount())
    if method == "summary":
        count_field = next((f for f in added if f.endswith("_count")), None)
        empty = sum(1 for f in out.getFeatures() if not f[count_field]) if count_field else 0
        joined, unmatched, extra = n_out - empty, empty, 0
    else:
        joined = int(outputs.get("JOINED_COUNT", 0))
        unmatched = n_in - joined
        extra = max(0, n_out - (joined + (unmatched if keep_unmatched else 0)))
    out.setName(out_name)
    QgsProject.instance().addMapLayer(out)
    _spatial_warnings(result, lyr, src, predicates=predicates, joined=joined,
                      unmatched=unmatched, extra=extra, n_in=n_in, n_out=n_out,
                      keep_unmatched=keep_unmatched)  # fmt: skip
    result.data = SpatialJoinResult(
        layer=out.name(), layer_id=out.id(), features=n_out, input_features=n_in,
        joined=joined, unmatched=unmatched, extra_rows=extra, fields_added=added,
        predicates=predicates, method=method,
    )  # fmt: skip
    return result


def _spatial_warnings(
    result: ToolResult[Any],
    lyr: Any,
    src: Any,
    *,
    predicates: list[str],
    joined: int,
    unmatched: int,
    extra: int,
    n_in: int,
    n_out: int,
    keep_unmatched: bool,
) -> None:
    if lyr.crs() != src.crs():
        result.warn(
            "reprojected",
            f"'{src.name()}' ({src.crs().authid()}) was reprojected on the fly to "
            f"'{lyr.name()}' ({lyr.crs().authid()}) for the test.",
            Severity.INFO,
        )
    if joined == 0:
        result.warn(
            "no_matches",
            f"No feature of '{lyr.name()}' {', '.join(predicates)} a feature of "
            f"'{src.name()}': every joined field is NULL. Check the layers overlap "
            "(layers.info extents) and the predicate direction.",
            Severity.CRITICAL,
        )
        result.complete = False
    elif unmatched:
        result.warn(
            "unmatched",
            f"{unmatched} of {n_in} features matched nothing"
            f"{' and were dropped' if not keep_unmatched else ' (joined fields NULL)'}.",
            Severity.INFO,
        )
    if extra:
        result.warn(
            "extra_rows",
            f"The one-to-many join repeated features: {n_out} rows from {n_in} features "
            f"({extra} extra). Sums and counts over this layer count those features twice; "
            "use method='summary' to aggregate instead.",
            Severity.WARNING,
        )
