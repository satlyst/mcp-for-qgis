# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Feature editing: add, update and delete features and geometries; manage edit sessions.

Every write is checked before it is made and read back after (ADR-0026). Each check exists
because QGIS would otherwise change data without a word (measured on QGIS 3.44):

- ``QgsField.convertCompatible`` rounds 2.7 to 3 for an integer field; text too long for the
  field, a non-number for a number field and an integer too large are refused.
- ``QgsVectorLayerUtils.makeFeatureCompatible`` splits a multipart geometry into several
  features for a single-part layer; here that is refused, not done quietly.
- GeoJSON coordinates are WGS 84 longitude/latitude (RFC 7946); WKT is in the layer's CRS
  unless ``crs`` (or an EWKT ``SRID=``) says otherwise. Geographic coordinates out of range
  are refused, which catches projected coordinates given without their CRS.
- Invalid geometries (self-intersections) are refused unless ``allow_invalid``.
- Values stored differently from what was sent (a Shapefile's precision, a date format) are
  reported after the save (``value_changed``).

A change runs as one undo step (``beginEditCommand``) in the layer's edit buffer. It is saved
at once unless the layer was already being edited (then it stays in that session, as the user
would expect) or ``commit=false``. A failed save is undone. Saved changes are in the changes
log (``changes_list``) and can be reverted there.
"""

from __future__ import annotations

import contextlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, TypedDict

from orogen_protocol import Severity, ToolError, ToolResult, Toolset, tool
from orogen_qgis import policy
from orogen_qgis.attributes import (
    canonical_fields,
    prepared_request,
    text_conversion_problem,
    to_json,
    vector_layer,
)
from orogen_qgis.compat import enum, no_geometry_flag
from orogen_qgis.toolsets.layers import resolve_layer

#: Most features one call may add, change or delete (unless max_features is raised).
DEFAULT_MAX = 1000
#: Hard limit per call.
MAX_FEATURES = 100_000
#: Examples listed in warnings and dry runs.
EXAMPLES = 5

_EWKT = re.compile(r"^\s*SRID\s*=\s*(\d+)\s*;\s*(.*)$", re.IGNORECASE | re.DOTALL)


class NewFeature(TypedDict, total=False):
    """A feature to add.

    Args:
        attributes: Field values by field name; fields left out get their default (or NULL).
        geometry: WKT (``POINT (10 20)``), EWKT (``SRID=4326;POINT (10 20)``) or a GeoJSON
            geometry object. Omit for a table without geometry.
    """

    attributes: dict[str, Any]
    geometry: str | dict[str, Any] | None


class FeatureUpdate(TypedDict, total=False):
    """A change to one feature.

    Args:
        fid: Feature id (as returned by layers_features).
        attributes: New field values by field name (others are kept).
        geometry: New geometry: WKT, EWKT or a GeoJSON geometry object. Omitted or null keeps
            the current geometry.
        remove_geometry: True leaves the feature without a geometry (not together with
            ``geometry``).
    """

    fid: int
    attributes: dict[str, Any]
    geometry: str | dict[str, Any] | None
    remove_geometry: bool


@dataclass
class EditResult:
    """What a feature edit did.

    Args:
        layer: Layer name.
        layer_id: Layer id.
        operation: add, update or delete.
        count: Features added, changed or deleted.
        fids: Their feature ids (for added features: the ids the data source gave them;
            negative ids are temporary, for edits not saved yet).
        saved: True if written to the data source; False if left in the layer's edit session.
        dry_run: True if nothing was changed (a preview).
        crs: The layer's CRS (geometries are stored in it).
        changes: For updates and dry runs: examples of old and new values.
        pending: Unsaved edits now in the layer's edit session (when not saved).
    """

    layer: str
    layer_id: str
    operation: str
    count: int
    fids: list[int]
    saved: bool
    dry_run: bool = False
    crs: str = ""
    changes: list[dict[str, Any]] = field(default_factory=list)
    pending: dict[str, int] | None = None


@dataclass
class SessionState:
    """A layer's edit session.

    Args:
        layer: Layer name.
        layer_id: Layer id.
        editing: True if the layer is in an edit session.
        modified: True if it has unsaved edits.
        added: Features added and not saved.
        changed_attributes: Features with unsaved attribute changes.
        changed_geometries: Features with unsaved geometry changes.
        deleted: Features deleted and not saved.
        fields_added: Fields added and not saved.
        fields_deleted: Fields deleted and not saved.
        undo: Descriptions of the steps that can be undone (newest first).
        redo: Descriptions of the steps that can be redone (next first).
        read_only: True if the layer cannot be edited (by its data source or the policy).
    """

    layer: str
    layer_id: str
    editing: bool
    modified: bool
    added: int = 0
    changed_attributes: int = 0
    changed_geometries: int = 0
    deleted: int = 0
    fields_added: int = 0
    fields_deleted: int = 0
    undo: list[str] = field(default_factory=list)
    redo: list[str] = field(default_factory=list)
    read_only: bool = False


@dataclass
class Sessions:
    """Edit sessions (``edits.status``)."""

    sessions: list[SessionState]


@dataclass
class SessionChange:
    """What an edit-session command did.

    Args:
        layer: Layer name.
        action: start, commit, rollback, undo or redo.
        steps: Undo steps undone or redone (their descriptions).
        saved: For commit: what was written (added, changed_attributes, changed_geometries,
            deleted, fields_added, fields_deleted).
        discarded: For rollback: what was thrown away (same keys).
        state: The session afterwards.
    """

    layer: str
    action: str
    steps: list[str] = field(default_factory=list)
    saved: dict[str, int] | None = None
    discarded: dict[str, int] | None = None
    state: SessionState | None = None


# --------------------------------------------------------------------------- toolsets


class FeaturesToolset(Toolset):
    """Add, change and delete features, with values and geometries checked before writing."""

    name = "features"
    description = (
        "Add, update and delete vector features and geometries (WKT or GeoJSON, CRS-aware), "
        "each call one undo step; values are checked against field types and constraints, "
        "geometries for validity, and the stored result is read back."
    )

    @tool(destructive=True)
    def add(
        self,
        layer: str,
        features: list[NewFeature],
        *,
        crs: str | None = None,
        commit: bool | None = None,
        allow_invalid: bool = False,
        max_features: int = DEFAULT_MAX,
    ) -> ToolResult[EditResult]:
        """Add features to a vector layer.

        All features are checked first; if any is wrong nothing is added. Geometries are
        converted to the layer's type when nothing is lost (single to multi, one-part multi to
        single) and transformed to the layer's CRS.

        Args:
            layer: Layer name or id.
            features: The features: ``[{"attributes": {...}, "geometry": "POINT (1 2)"}]``.
            crs: CRS of WKT geometries, e.g. EPSG:4326. Default: the layer's CRS (GeoJSON
                is always read as EPSG:4326 unless this is given).
            commit: Save to the data source. Default: save, unless the layer is already being
                edited (then the features stay in that edit session). False keeps them in an
                edit session (edits_commit saves, edits_undo takes them back).
            allow_invalid: Store invalid geometries (self-intersections) instead of refusing.
            max_features: Most features this call may add.
        """
        lyr = _editable_layer(layer)
        result: ToolResult[EditResult] = ToolResult(data=None)
        _check_count(len(features), max_features, "add")
        if not features:
            raise ToolError("No features given.", code="invalid_arguments")
        _capability(lyr, "AddFeatures", "add features")
        geoms = _GeometryReader(lyr, crs, allow_invalid, result)
        from qgis.core import QgsFieldConstraints, QgsVectorLayerUtils

        prepared = []
        for n, item in enumerate(features):
            where = f"feature {n}"
            if not isinstance(item, dict):
                raise ToolError(f"{where} is not an object.", code="invalid_arguments")
            unknown = set(item) - {"attributes", "geometry"}
            if unknown:
                raise ToolError(f"{where} has unknown key(s) {sorted(unknown)}.",
                                code="invalid_arguments",
                                hint='Use {"attributes": {...}, "geometry": ...}.')  # fmt: skip
            values = _values(lyr, item.get("attributes") or {}, result, where, adding=True)
            geom = geoms.read(item.get("geometry"), where)
            feat = QgsVectorLayerUtils.createFeature(lyr, geom, values)
            _check_constraints(lyr, feat, where, result, QgsFieldConstraints)
            prepared.append((feat, values, geom))
        geoms.finish()
        temps: list[int] = []
        final: list[int] = []
        with _collect_added(lyr, final), _session(lyr, commit, f"add {len(prepared)} features",
                                                  result) as session:  # fmt: skip
            for feat, _, _ in prepared:
                if not lyr.addFeature(feat):
                    raise ToolError(f"QGIS refused to add feature {len(temps)}.",
                                    code="write_failed")  # fmt: skip
                temps.append(feat.id())
        fids = final if session.saved and len(final) == len(temps) else temps
        if session.saved:
            _read_back(lyr, dict(zip(fids, prepared, strict=True)), result)
        result.data = EditResult(
            lyr.name(), lyr.id(), "add", len(fids), fids, session.saved,
            crs=lyr.crs().authid(), pending=None if session.saved else _pending(lyr),
        )  # fmt: skip
        return result

    @tool(destructive=True)
    def update(
        self,
        layer: str,
        updates: list[FeatureUpdate] | None = None,
        *,
        filter: str | None = None,
        set: dict[str, Any] | None = None,
        crs: str | None = None,
        commit: bool | None = None,
        allow_invalid: bool = False,
        dry_run: bool = False,
        max_features: int = DEFAULT_MAX,
    ) -> ToolResult[EditResult]:
        """Change attribute values and geometries of existing features.

        Either list the changes per feature (``updates``) or give one set of values for every
        feature matching ``filter`` (``filter`` + ``set``). For values computed by an
        expression use fields_calculate. Everything is checked first; if anything is wrong
        nothing changes.

        Args:
            layer: Layer name or id.
            updates: ``[{"fid": 3, "attributes": {"name": "x"}, "geometry": "POINT (1 2)"}]``.
            filter: QGIS expression selecting the features to change (with ``set``).
            set: Values to write into every feature matching ``filter``.
            crs: CRS of WKT geometries. Default: the layer's CRS.
            commit: Save to the data source (default: save unless already being edited).
            allow_invalid: Store invalid geometries instead of refusing.
            dry_run: Only report what would change.
            max_features: Most features this call may change; more matching is an error.
        """
        lyr = _editable_layer(layer)
        result: ToolResult[EditResult] = ToolResult(data=None)
        plan = _update_plan(lyr, updates, filter, set, crs, allow_invalid, max_features, result)
        changes = _describe_updates(lyr, plan)
        fids = sorted(plan)
        if dry_run:
            result.data = EditResult(lyr.name(), lyr.id(), "update", len(fids), fids, False,
                                     dry_run=True, crs=lyr.crs().authid(),
                                     changes=changes[:EXAMPLES * 4])  # fmt: skip
            return result
        if any(values for values, _ in plan.values()):
            _capability(lyr, "ChangeAttributeValues", "change attribute values")
        if any(geom is not None for _, geom in plan.values()):
            _capability(lyr, "ChangeGeometries", "change geometries")
        with _session(lyr, commit, f"update {len(fids)} features", result) as session:
            for fid, (values, geom) in plan.items():
                if values:
                    old = {i: v for i, (v, _new) in values.items()}
                    new = {i: n for i, (_old, n) in values.items()}
                    if not lyr.changeAttributeValues(fid, new, old):
                        raise ToolError(f"QGIS refused to change feature {fid}.",
                                        code="write_failed")  # fmt: skip
                if geom is not None and not lyr.changeGeometry(fid, geom):
                    raise ToolError(f"QGIS refused the geometry of feature {fid}.",
                                    code="write_failed")  # fmt: skip
        if session.saved:
            expected = {fid: (None, {i: n for i, (_o, n) in v.items()}, g)
                        for fid, (v, g) in plan.items()}  # fmt: skip
            _read_back(lyr, expected, result)
        result.data = EditResult(
            lyr.name(), lyr.id(), "update", len(fids), fids, session.saved,
            crs=lyr.crs().authid(), changes=changes[:EXAMPLES * 4],
            pending=None if session.saved else _pending(lyr),
        )  # fmt: skip
        return result

    @tool(destructive=True)
    def delete(
        self,
        layer: str,
        fids: list[int] | None = None,
        *,
        filter: str | None = None,
        commit: bool | None = None,
        dry_run: bool = False,
        max_features: int = DEFAULT_MAX,
    ) -> ToolResult[EditResult]:
        """Delete features by id or by filter.

        Args:
            layer: Layer name or id.
            fids: Feature ids to delete.
            filter: QGIS expression selecting the features to delete.
            commit: Save to the data source (default: save unless already being edited).
            dry_run: Only report which features would be deleted.
            max_features: Most features this call may delete; more matching is an error
                (protects against a filter that matches everything).
        """
        lyr = _editable_layer(layer)
        result: ToolResult[EditResult] = ToolResult(data=None)
        targets = _targets(lyr, fids, filter, max_features, "delete", result)
        examples = _examples(lyr, targets[:EXAMPLES])
        if dry_run:
            result.data = EditResult(lyr.name(), lyr.id(), "delete", len(targets), targets,
                                     False, dry_run=True, crs=lyr.crs().authid(),
                                     changes=examples)  # fmt: skip
            return result
        _capability(lyr, "DeleteFeatures", "delete features")
        with _session(lyr, commit, f"delete {len(targets)} features", result) as session:
            if not lyr.deleteFeatures(targets):
                raise ToolError("QGIS refused to delete the features.", code="write_failed")
        if session.saved:
            from qgis.core import QgsFeatureRequest

            request = QgsFeatureRequest().setFilterFids(targets)
            request.setFlags(no_geometry_flag())
            left = [f.id() for f in lyr.getFeatures(request)]
            if left:
                raise ToolError(f"{len(left)} feature(s) were still there after saving.",
                                code="write_failed", details={"fids": left[:50]})  # fmt: skip
        result.data = EditResult(
            lyr.name(), lyr.id(), "delete", len(targets), targets, session.saved,
            crs=lyr.crs().authid(), changes=examples,
            pending=None if session.saved else _pending(lyr),
        )  # fmt: skip
        return result


class EditsToolset(Toolset):
    """Edit sessions: see, save, discard, undo and redo unsaved edits."""

    name = "edits"
    description = (
        "Edit sessions of vector layers: status of unsaved edits, start, save (commit), "
        "discard (rollback), undo and redo; each feature or field tool call is one undo step."
    )

    @tool(read_only=True)
    def status(self, layer: str | None = None) -> Sessions:
        """Edit sessions: every layer being edited (or one layer), with its unsaved edits.

        Args:
            layer: One layer (name or id). Default: all layers in an edit session.
        """
        from qgis.core import QgsProject, QgsVectorLayer

        if layer is not None:
            return Sessions([_state(vector_layer(resolve_layer(layer)))])
        return Sessions([
            _state(lyr)
            for lyr in QgsProject.instance().mapLayers().values()
            if isinstance(lyr, QgsVectorLayer) and lyr.isEditable()
        ])  # fmt: skip

    @tool(destructive=False, idempotent=True)
    def start(self, layer: str) -> SessionChange:
        """Start an edit session: feature edits then stay unsaved until edits_commit.

        Args:
            layer: Layer name or id.
        """
        lyr = _editable_layer(layer)
        if not lyr.isEditable() and not lyr.startEditing():
            raise ToolError(f"'{lyr.name()}' cannot be edited.", code="not_supported")
        return SessionChange(lyr.name(), "start", state=_state(lyr))

    @tool(destructive=True)
    def commit(self, layer: str, *, stop: bool = True) -> SessionChange:
        """Save a layer's unsaved edits to its data source.

        Args:
            layer: Layer name or id.
            stop: End the edit session after saving.
        """
        lyr = vector_layer(resolve_layer(layer))
        _refuse_protected(lyr, "saved")
        if not lyr.isEditable():
            raise ToolError(f"'{lyr.name()}' is not being edited.", code="not_editing",
                            hint="Nothing to save.")  # fmt: skip
        counts = _counts(lyr)
        if not lyr.commitChanges(stop):
            errors = [str(e) for e in lyr.commitErrors()]
            raise ToolError(
                f"Saving '{lyr.name()}' failed: {'; '.join(errors[-3:])}",
                code="write_failed",
                hint="The edits are still in the session: fix them, or discard with "
                "edits_rollback. Some parts may have been saved (see details).",
                details={"errors": errors},
            )
        return SessionChange(lyr.name(), "commit", saved=counts, state=_state(lyr))

    @tool(destructive=True)
    def rollback(self, layer: str, *, stop: bool = True) -> SessionChange:
        """Discard a layer's unsaved edits (they cannot be recovered).

        Args:
            layer: Layer name or id.
            stop: End the edit session.
        """
        lyr = vector_layer(resolve_layer(layer))
        _refuse_protected(lyr, "discarded")
        if not lyr.isEditable():
            raise ToolError(f"'{lyr.name()}' is not being edited.", code="not_editing")
        counts = _counts(lyr)
        if not lyr.rollBack(stop):
            raise ToolError(f"Could not discard the edits of '{lyr.name()}'.",
                            code="write_failed")  # fmt: skip
        return SessionChange(lyr.name(), "rollback", discarded=counts, state=_state(lyr))

    @tool(destructive=False)
    def undo(self, layer: str, *, steps: int = 1) -> SessionChange:
        """Undo the last unsaved edit steps of a layer (saved edits: use changes_revert).

        Args:
            layer: Layer name or id.
            steps: How many steps.
        """
        return _step(layer, steps, undo=True)

    @tool(destructive=False)
    def redo(self, layer: str, *, steps: int = 1) -> SessionChange:
        """Redo edit steps undone with edits_undo.

        Args:
            layer: Layer name or id.
            steps: How many steps.
        """
        return _step(layer, steps, undo=False)


# --------------------------------------------------------------------------- sessions


@dataclass
class _Session:
    saved: bool = False


@contextlib.contextmanager
def _session(
    layer: Any, commit: bool | None, what: str, result: ToolResult[Any]
) -> Iterator[_Session]:
    """Run edits as one undo step; save them as asked; undo them if anything fails."""
    session = _Session()
    was_editing = layer.isEditable()
    had_edits = was_editing and layer.isModified()
    save = (not was_editing) if commit is None else commit
    if not was_editing and not layer.startEditing():
        raise ToolError(f"'{layer.name()}' cannot be edited.", code="not_supported")
    layer.beginEditCommand(what)
    try:
        yield session
    except BaseException:
        layer.destroyEditCommand()
        if not was_editing:
            layer.rollBack()
        raise
    layer.endEditCommand()
    if not save:
        if was_editing and commit is None:
            result.warn(
                "in_edit_session",
                f"'{layer.name()}' was already being edited, so the change is in its edit session "
                "and not saved yet: edits_commit saves it, edits_undo takes it back.",
                Severity.WARNING,
            )
        return
    if had_edits:
        result.warn(
            "saved_other_edits",
            f"'{layer.name()}' had unsaved edits from before this call; they were saved too.",
            Severity.WARNING,
        )
    if not layer.commitChanges(not was_editing):
        errors = [str(e) for e in layer.commitErrors()]
        if was_editing:
            layer.undoStack().undo()
        else:
            layer.rollBack()
        raise ToolError(
            f"Saving to '{layer.name()}' failed, so the change was undone: "
            f"{'; '.join(e.strip() for e in errors[-3:])}",
            code="write_failed",
            details={"errors": errors},
        )
    session.saved = True


@contextlib.contextmanager
def _collect_added(layer: Any, out: list[int]) -> Iterator[None]:
    def added(_layer_id: str, features: Any) -> None:
        out.extend(f.id() for f in features)

    layer.committedFeaturesAdded.connect(added)
    try:
        yield
    finally:
        layer.committedFeaturesAdded.disconnect(added)


def _refuse_protected(lyr: Any, verb: str) -> None:
    """Ending an edit session on a protected layer touches the user's own unsaved edits.

    In QGIS Desktop the user may be editing a protected layer themselves (it is not locked
    there). Audit 2026-12-12: a commit was saved, then rolled back as protected, and the
    user's edits were in neither the session nor the file.
    """
    if policy.current().is_protected(lyr):
        raise ToolError(
            f"'{lyr.name()}' is a protected layer; its edits cannot be {verb} by a tool.",
            code="protected_layer",
            hint="Protected layers are set in the Orogen policy. Ask the user to save or "
            "discard the edits in QGIS.",
        )


def _editable_layer(ref: str) -> Any:
    lyr = vector_layer(resolve_layer(ref))
    if policy.current().is_protected(lyr):
        raise ToolError(f"'{lyr.name()}' is a protected layer; it cannot be edited.",
                        code="protected_layer",
                        hint="Protected layers are set in the Orogen policy. Edit a copy "
                        "(layers_export) instead.")  # fmt: skip
    if lyr.readOnly():
        raise ToolError(f"'{lyr.name()}' is read-only.", code="not_supported")
    return lyr


def _capability(layer: Any, name: str, what: str) -> None:
    from qgis.core import QgsVectorDataProvider

    flag = enum(QgsVectorDataProvider, "Capability", name)
    if not layer.dataProvider().capabilities() & flag:
        raise ToolError(
            f"The data source of '{layer.name()}' ({layer.providerType()}) cannot {what}.",
            code="not_supported",
            hint="Export the layer to a GeoPackage (layers_export) and edit that.",
        )


def _check_count(count: int, max_features: int, verb: str) -> None:
    if max_features < 1 or max_features > MAX_FEATURES:
        raise ToolError(f"max_features must be 1-{MAX_FEATURES:,}.", code="invalid_arguments")
    if count > max_features:
        raise ToolError(
            f"This would {verb} {count:,} features, more than max_features={max_features:,}.",
            code="too_many_features",
            hint=f"If that is intended pass max_features={count}; dry_run=true previews it.",
            details={"count": count},
        )


def _counts(layer: Any) -> dict[str, int]:
    buffer = layer.editBuffer()
    if buffer is None:
        return {}
    return {
        "added": len(buffer.addedFeatures()),
        "changed_attributes": len(buffer.changedAttributeValues()),
        "changed_geometries": len(buffer.changedGeometries()),
        "deleted": len(buffer.deletedFeatureIds()),
        "fields_added": len(buffer.addedAttributes()),
        "fields_deleted": len(buffer.deletedAttributeIds()),
    }


def _pending(layer: Any) -> dict[str, int]:
    return {k: v for k, v in _counts(layer).items() if v}


def _state(layer: Any) -> SessionState:
    stack = layer.undoStack()
    undo: list[str] = []
    redo: list[str] = []
    if stack is not None:
        undo = [stack.text(i) for i in range(stack.index() - 1, -1, -1)][:20]
        redo = [stack.text(i) for i in range(stack.index(), stack.count())][:20]
    counts = _counts(layer)
    read_only = layer.readOnly() or policy.current().is_protected(layer)
    return SessionState(layer.name(), layer.id(), layer.isEditable(), layer.isModified(),
                        undo=undo, redo=redo, read_only=read_only, **counts)  # fmt: skip


def _step(ref: str, steps: int, *, undo: bool) -> SessionChange:
    lyr = vector_layer(resolve_layer(ref))
    stack = lyr.undoStack()
    if not lyr.isEditable() or stack is None:
        raise ToolError(f"'{lyr.name()}' is not being edited.", code="not_editing",
                        hint="Saved edits are reverted with changes_revert.")  # fmt: skip
    if steps < 1:
        raise ToolError("steps must be at least 1.", code="invalid_arguments")
    available = stack.index() if undo else stack.count() - stack.index()
    if steps > available:
        raise ToolError(
            f"Only {available} step(s) can be {'undone' if undo else 'redone'}.",
            code="invalid_arguments",
            hint="Saved edits are reverted with changes_revert." if undo else None,
        )
    done = []
    for _ in range(steps):
        if undo:
            done.append(stack.undoText())
            stack.undo()
        else:
            done.append(stack.redoText())
            stack.redo()
    return SessionChange(lyr.name(), "undo" if undo else "redo", steps=done, state=_state(lyr))


# --------------------------------------------------------------------------- values


def _values(layer: Any, attributes: dict[str, Any], result: ToolResult[Any], where: str,
            *, adding: bool) -> dict[int, Any]:  # fmt: skip
    """Field index -> value converted to the field's type; anything lossy is an error."""
    from qgis.core import QgsFields

    if not isinstance(attributes, dict):
        raise ToolError(f"{where}: attributes must be an object of field: value.",
                        code="invalid_arguments")  # fmt: skip
    fields = layer.fields()
    names = canonical_fields(layer, list(attributes), result)
    keys = set(layer.dataProvider().pkAttributeIndexes())
    out: dict[int, Any] = {}
    for given, name in zip(attributes, names, strict=True):
        index = fields.indexFromName(name)
        origin = fields.fieldOrigin(index)
        if origin in (enum(QgsFields, "FieldOrigin", "OriginJoin"),
                      enum(QgsFields, "FieldOrigin", "OriginExpression")):  # fmt: skip
            raise ToolError(f"{where}: '{name}' is a joined or virtual field; it cannot be "
                            "written.", code="invalid_arguments")  # fmt: skip
        if index in keys:
            raise ToolError(
                f"{where}: '{name}' is the layer's key; the data source "
                + ("assigns it." if adding else "does not allow changing it."),
                code="invalid_arguments",
                hint=f"Leave '{name}' out.",
            )
        out[index] = convert(fields.at(index), attributes[given], f"{where}, field '{name}'")
    return out


def convert(fld: Any, value: Any, where: str) -> Any:
    """``value`` as stored in ``fld``; refuses rounding, overflow and unconvertible values."""
    if value is None:
        return None
    if isinstance(value, (dict, list)) and fld.type() not in _container_types():
        raise ToolError(f"{where}: a {type(value).__name__} cannot be stored in a "
                        f"{fld.typeName()} field.", code="invalid_value")  # fmt: skip
    if isinstance(value, float) and not math.isfinite(value):
        raise ToolError(f"{where}: {value} is not a finite number.", code="invalid_value",
                        hint="Use null for a missing value.")  # fmt: skip
    try:
        converted = fld.convertCompatible(value)
    except ValueError as exc:
        raise ToolError(f"{where}: {exc}", code="invalid_value") from exc
    if isinstance(value, str):
        problem = text_conversion_problem(value, converted)
        if problem:
            raise ToolError(
                f"{where}: {problem} (field type {fld.typeName()}).",
                code="invalid_value",
                hint="Send a number or true/false, not text, or change the field type.",
            )
    if isinstance(value, bool) != isinstance(converted, bool) and isinstance(value, bool):
        raise ToolError(f"{where}: true/false cannot be stored in a {fld.typeName()} field.",
                        code="invalid_value")  # fmt: skip
    if (
        isinstance(value, (int, float))
        and isinstance(converted, (int, float))
        and not isinstance(value, bool)
        and converted != value
    ):
        raise ToolError(
            f"{where}: {value!r} would be stored as {converted!r} (field type {fld.typeName()}).",
            code="invalid_value",
            hint="Round the value yourself if that is intended, or change the field type.",
        )
    return converted


def _container_types() -> set[Any]:
    from qgis.PyQt.QtCore import QVariant

    return {enum(QVariant, "Type", "Map"), enum(QVariant, "Type", "List"),
            enum(QVariant, "Type", "StringList")}  # fmt: skip


def _check_constraints(layer: Any, feat: Any, where: str, result: ToolResult[Any],
                       constraints: Any) -> None:  # fmt: skip
    from qgis.core import QgsVectorLayerUtils

    hard = enum(constraints, "ConstraintStrength", "ConstraintStrengthHard")
    soft = enum(constraints, "ConstraintStrength", "ConstraintStrengthSoft")
    keys = set(layer.dataProvider().pkAttributeIndexes())
    for index in range(layer.fields().count()):
        if index in keys:
            continue
        ok, errors = QgsVectorLayerUtils.validateAttribute(layer, feat, index, hard)
        if not ok:
            name = layer.fields().at(index).name()
            raise ToolError(f"{where}: field '{name}': {'; '.join(errors)}",
                            code="constraint_failed")  # fmt: skip
        ok, errors = QgsVectorLayerUtils.validateAttribute(layer, feat, index, soft)
        if not ok:
            name = layer.fields().at(index).name()
            result.warn("soft_constraint", f"{where}: field '{name}': {'; '.join(errors)}",
                        Severity.WARNING)  # fmt: skip


# --------------------------------------------------------------------------- geometries


class _GeometryReader:
    """Parses, converts, transforms and checks input geometries for one layer."""

    def __init__(self, layer: Any, crs: str | None, allow_invalid: bool,
                 result: ToolResult[Any]) -> None:  # fmt: skip
        from qgis.core import QgsCoordinateReferenceSystem, QgsWkbTypes

        self.layer = layer
        self.result = result
        self.allow_invalid = allow_invalid
        self.crs = _crs(crs) if crs else None
        self.wkb = layer.wkbType()
        self.kind = QgsWkbTypes.geometryType(self.wkb)
        self.spatial = self.kind != enum(QgsWkbTypes, "GeometryType", "NullGeometry") and (
            self.kind != enum(QgsWkbTypes, "GeometryType", "UnknownGeometry")
        )
        self.wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        self.notes: dict[str, list[str]] = {}

    def read(self, value: Any, where: str) -> Any:
        from qgis.core import QgsGeometry

        if value is None or value == "":
            if self.spatial:
                self._note("null_geometry", where)
            return QgsGeometry()
        if not self.spatial:
            raise ToolError(f"{where}: '{self.layer.name()}' has no geometry column.",
                            code="invalid_arguments", hint="Leave geometry out.")  # fmt: skip
        geom, source = self._parse(value, where)
        geom = self._convert(geom, where)
        if source is not None and source != self.layer.crs():
            geom = self._transform(geom, source, where)
        self._validate(geom, where)
        return geom

    def removed(self, where: str) -> Any:
        """The geometry of a feature that is to have none."""
        from qgis.core import QgsGeometry

        if not self.spatial:
            raise ToolError(f"{where}: '{self.layer.name()}' has no geometry column.",
                            code="invalid_arguments",
                            hint="Leave remove_geometry out.")  # fmt: skip
        return QgsGeometry()

    def finish(self) -> None:
        messages = {
            "null_geometry": "Added without a geometry",
            "z_added": "No Z (height) given, so Z was set to 0",
            "z_dropped": "Z values dropped (the layer has no Z)",
            "m_added": "No M value given, so M was set to 0",
            "m_dropped": "M values dropped (the layer has no M)",
            "made_multi": "Converted to multipart (the layer is multipart)",
            "made_single": "One-part multipart geometries stored as single-part",
            "geojson_wgs84": "GeoJSON read as WGS 84 longitude/latitude (RFC 7946)",
        }
        info = {"made_multi", "made_single", "geojson_wgs84"}
        for code, wheres in self.notes.items():
            shown = ", ".join(wheres[:EXAMPLES]) + (" ..." if len(wheres) > EXAMPLES else "")
            severity = Severity.INFO if code in info else Severity.WARNING
            self.result.warn(code, f"{messages[code]}: {shown}.", severity, count=len(wheres))

    def _note(self, code: str, where: str) -> None:
        self.notes.setdefault(code, []).append(where)

    def _parse(self, value: Any, where: str) -> tuple[Any, Any]:
        from qgis.core import QgsGeometry, QgsJsonUtils

        source = self.crs
        if isinstance(value, str) and value.lstrip().startswith("{"):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise ToolError(f"{where}: geometry is not valid JSON: {exc}",
                                code="invalid_geometry") from exc  # fmt: skip
        if isinstance(value, dict):
            if value.get("type") == "Feature":
                value = value.get("geometry")
            if not isinstance(value, dict) or "type" not in value:
                raise ToolError(f"{where}: not a GeoJSON geometry.", code="invalid_geometry")
            geom = QgsJsonUtils.geometryFromGeoJson(json.dumps(value))
            if self.crs is None:
                source = self.wgs84
                self._note("geojson_wgs84", where)
        elif isinstance(value, str):
            text = value
            match = _EWKT.match(text)
            if match:
                source = _crs(f"EPSG:{match.group(1)}")
                text = match.group(2)
            geom = QgsGeometry.fromWkt(text)
        else:
            raise ToolError(f"{where}: geometry must be WKT text or a GeoJSON object.",
                            code="invalid_geometry")  # fmt: skip
        if geom is None or geom.isNull():
            shown = str(value)[:80]
            raise ToolError(
                f"{where}: could not read the geometry {shown!r}.",
                code="invalid_geometry",
                hint="WKT: POINT (10 20) or POLYGON ((0 0, 1 0, 1 1, 0 0)).",
            )
        if geom.isEmpty():
            raise ToolError(f"{where}: the geometry is empty.", code="invalid_geometry")
        if source is None:
            source = self.layer.crs()
        if source.isGeographic():
            box = geom.boundingBox()
            if (
                box.xMinimum() < -180.0001
                or box.xMaximum() > 360.0001
                or (box.yMinimum() < -90.0001 or box.yMaximum() > 90.0001)
            ):
                raise ToolError(
                    f"{where}: coordinates ({box.xMinimum():g} {box.yMinimum():g} ...) are "
                    f"outside longitude/latitude range, but are read as {source.authid()}.",
                    code="crs_mismatch",
                    hint="Pass crs= with the CRS these coordinates are in (e.g. EPSG:32633).",
                )
        return geom, source

    def _convert(self, geom: Any, where: str) -> Any:
        from qgis.core import QgsWkbTypes

        given = QgsWkbTypes.geometryType(geom.wkbType())
        if given != self.kind:
            raise ToolError(
                f"{where}: a {QgsWkbTypes.geometryDisplayString(given)} geometry cannot be "
                f"stored in '{self.layer.name()}' ({QgsWkbTypes.displayString(self.wkb)}).",
                code="geometry_type_mismatch",
            )
        layer_multi = QgsWkbTypes.isMultiType(self.wkb)
        if layer_multi and not geom.isMultipart():
            geom.convertToMultiType()
            self._note("made_multi", where)
        elif not layer_multi and geom.isMultipart():
            parts = geom.constGet().numGeometries()
            if parts != 1:
                raise ToolError(
                    f"{where}: a multipart geometry with {parts} parts cannot be stored in the "
                    f"single-part layer '{self.layer.name()}'.",
                    code="geometry_type_mismatch",
                    hint="Add each part as its own feature, or use a multipart layer.",
                )
            geom.convertToSingleType()
            self._note("made_single", where)
        has_z, has_m = QgsWkbTypes.hasZ(self.wkb), QgsWkbTypes.hasM(self.wkb)
        given_z, given_m = QgsWkbTypes.hasZ(geom.wkbType()), QgsWkbTypes.hasM(geom.wkbType())
        if has_z and not given_z:
            geom.get().addZValue(0)
            self._note("z_added", where)
        elif given_z and not has_z:
            geom.get().dropZValue()
            self._note("z_dropped", where)
        if has_m and not given_m:
            geom.get().addMValue(0)
            self._note("m_added", where)
        elif given_m and not has_m:
            geom.get().dropMValue()
            self._note("m_dropped", where)
        return geom

    def _transform(self, geom: Any, source: Any, where: str) -> Any:
        from qgis.core import QgsCoordinateTransform, QgsCsException, QgsProject

        transform = QgsCoordinateTransform(source, self.layer.crs(), QgsProject.instance())
        try:
            geom.transform(transform)
        except QgsCsException as exc:
            target = self.layer.crs().authid()
            raise ToolError(f"{where}: cannot transform from {source.authid()} to {target}: "
                            f"{exc}", code="crs_error") from exc  # fmt: skip
        return geom

    def _validate(self, geom: Any, where: str) -> None:
        if geom.isGeosValid():
            return
        errors = "; ".join(e.what() for e in geom.validateGeometry()[:3]) or "invalid"
        if self.allow_invalid:
            self.result.warn("invalid_geometry", f"{where}: stored an invalid geometry: {errors}",
                             Severity.WARNING)  # fmt: skip
            return
        raise ToolError(
            f"{where}: the geometry is not valid: {errors}.",
            code="invalid_geometry",
            hint="Fix it (for example native:fixgeometries, or reorder the vertices), or pass "
            "allow_invalid=true to store it as is.",
        )


def _crs(text: str) -> Any:
    from qgis.core import QgsCoordinateReferenceSystem

    crs = QgsCoordinateReferenceSystem(text)
    if not crs.isValid():
        raise ToolError(f"'{text}' is not a CRS QGIS knows.", code="invalid_crs",
                        hint="Use an authority id such as EPSG:4326.")  # fmt: skip
    return crs


# --------------------------------------------------------------------------- updates


def _update_plan(  # noqa: PLR0917 - internal helper of features.update
    layer: Any,
    updates: list[FeatureUpdate] | None,
    filter_expr: str | None,
    values: dict[str, Any] | None,
    crs: str | None,
    allow_invalid: bool,
    max_features: int,
    result: ToolResult[Any],
) -> dict[int, tuple[dict[int, tuple[Any, Any]], Any]]:
    """Map each feature id to ({field index: (old, new)}, new geometry or None)."""
    from qgis.core import QgsFeatureRequest

    if (updates is None) == (filter_expr is None):
        raise ToolError("Give either updates, or filter with set.", code="invalid_arguments")
    if filter_expr is not None and not values:
        raise ToolError("filter needs set: the values to write.", code="invalid_arguments")
    if updates is not None and values:
        raise ToolError("set goes with filter; put values in each update.",
                        code="invalid_arguments")  # fmt: skip
    geoms = _GeometryReader(layer, crs, allow_invalid, result)
    wanted: dict[int, tuple[dict[int, Any], Any]] = {}
    if updates is not None:
        if not updates:
            raise ToolError("No updates given.", code="invalid_arguments")
        _check_count(len(updates), max_features, "change")
        for n, item in enumerate(updates):
            where = f"update {n}"
            if not isinstance(item, dict) or not isinstance(item.get("fid"), int):
                raise ToolError(f"{where} needs an integer fid.", code="invalid_arguments")
            unknown = set(item) - {"fid", "attributes", "geometry", "remove_geometry"}
            if unknown:
                raise ToolError(f"{where} has unknown key(s) {sorted(unknown)}.",
                                code="invalid_arguments")  # fmt: skip
            remove = item.get("remove_geometry", False)
            if not isinstance(remove, bool):
                raise ToolError(f"{where}: remove_geometry must be true or false.",
                                code="invalid_arguments")  # fmt: skip
            if remove and item.get("geometry"):
                raise ToolError(f"{where} gives a geometry and remove_geometry.",
                                code="invalid_arguments", hint="Give one of them.")  # fmt: skip
            fid = item["fid"]
            if fid in wanted:
                raise ToolError(f"Feature {fid} is listed twice.", code="invalid_arguments")
            where = f"feature {fid}"
            new_values = _values(layer, item.get("attributes") or {}, result, where, adding=False)
            geom = geoms.read(item["geometry"], where) if item.get("geometry") else None
            if remove:
                geom = geoms.removed(where)
            if not new_values and geom is None:
                raise ToolError(f"{where}: nothing to change.", code="invalid_arguments")
            wanted[fid] = (new_values, geom)
    else:
        new_values = _values(layer, values or {}, result, "set", adding=False)
        for fid in _targets(layer, None, filter_expr, max_features, "change", result):
            wanted[fid] = (new_values, None)
    geoms.finish()
    request = QgsFeatureRequest().setFilterFids(sorted(wanted))
    request.setFlags(no_geometry_flag())
    current = {f.id(): f for f in layer.getFeatures(request)}
    missing = sorted(set(wanted) - set(current))
    if missing:
        raise ToolError(f"No feature(s) with id {missing[:10]} in '{layer.name()}'.",
                        code="not_found", details={"missing": missing[:100]})  # fmt: skip
    from qgis.core import QgsFeature, QgsFieldConstraints

    plan: dict[int, tuple[dict[int, tuple[Any, Any]], Any]] = {}
    for fid, (new_values, geom) in wanted.items():
        feat = current[fid]
        changed = {i: (feat.attribute(i), v) for i, v in new_values.items()
                   if not _same(feat.attribute(i), v)}  # fmt: skip
        trial = QgsFeature(feat)
        for i, v in new_values.items():
            trial.setAttribute(i, v)
        _check_constraints(layer, trial, f"feature {fid}", result, QgsFieldConstraints)
        plan[fid] = (changed, geom)
    unchanged = [fid for fid, (v, g) in plan.items() if not v and g is None]
    if unchanged:
        result.warn("already_set", f"{len(unchanged)} feature(s) already had these values "
                    f"(e.g. {unchanged[:EXAMPLES]}).", Severity.INFO)  # fmt: skip
    return plan


def _same(a: Any, b: Any) -> bool:
    return bool(to_json(a) == to_json(b))


def _describe_updates(
    layer: Any, plan: dict[int, tuple[dict[int, tuple[Any, Any]], Any]]
) -> list[dict[str, Any]]:
    fields = layer.fields()
    out = []
    for fid, (values, geom) in list(plan.items())[: EXAMPLES * 4]:
        row: dict[str, Any] = {"fid": fid}
        if values:
            row["attributes"] = {fields.at(i).name(): {"old": to_json(o), "new": to_json(n)}
                                 for i, (o, n) in values.items()}  # fmt: skip
        if geom is not None:
            row["geometry"] = None if geom.isNull() else _short_wkt(geom)
        out.append(row)
    return out


def _targets(layer: Any, fids: list[int] | None, filter_expr: str | None, max_features: int,  # noqa: PLR0917
             verb: str, result: ToolResult[Any]) -> list[int]:  # fmt: skip
    from qgis.core import QgsFeatureRequest

    if (fids is None) == (filter_expr is None):
        raise ToolError("Give either fids or filter.", code="invalid_arguments")
    if fids is not None:
        if not fids:
            raise ToolError("No feature ids given.", code="invalid_arguments")
        _check_count(len(set(fids)), max_features, verb)
        request = QgsFeatureRequest().setFilterFids(sorted(set(fids)))
        request.setFlags(no_geometry_flag())
        request.setNoAttributes()
        found = {f.id() for f in layer.getFeatures(request)}
        missing = sorted(set(fids) - found)
        if missing:
            raise ToolError(f"No feature(s) with id {missing[:10]} in '{layer.name()}'.",
                            code="not_found", details={"missing": missing[:100]})  # fmt: skip
        return sorted(found)
    request = prepared_request(layer, filter_expr, result)
    out = []
    for feat in layer.getFeatures(request):
        out.append(feat.id())
        if len(out) > max_features:
            break
    if len(out) > max_features:
        _check_count(sum(1 for _ in layer.getFeatures(request)), max_features, verb)
    if not out:
        raise ToolError(f"No feature of '{layer.name()}' matches {filter_expr!r}.",
                        code="no_match")  # fmt: skip
    return sorted(out)


def _examples(layer: Any, fids: list[int]) -> list[dict[str, Any]]:
    from qgis.core import QgsFeatureRequest

    if not fids:
        return []
    names = layer.fields().names()
    return [
        {"fid": f.id(), "attributes": {n: to_json(f[n]) for n in names[:20]},
         "geometry": _short_wkt(f.geometry())}
        for f in layer.getFeatures(QgsFeatureRequest().setFilterFids(fids))
    ]  # fmt: skip


def _short_wkt(geom: Any) -> str | None:
    if geom is None or geom.isNull():
        return None
    text = str(geom.asWkt(8))
    return text if len(text) <= 300 else text[:300] + " ..."


# --------------------------------------------------------------------------- read-back


def _read_back(layer: Any, expected: dict[int, tuple[Any, dict[int, Any], Any]],
               result: ToolResult[Any]) -> None:  # fmt: skip
    """Compare what the data source holds with what was written; report differences."""
    from qgis.core import QgsFeatureRequest

    fields = layer.fields()
    stored = {
        f.id(): f for f in layer.getFeatures(QgsFeatureRequest().setFilterFids(sorted(expected)))
    }
    missing = sorted(set(expected) - set(stored))
    if missing:
        result.warn("not_found_after_save", f"{len(missing)} feature(s) could not be read back "
                    f"after saving (e.g. {missing[:EXAMPLES]}).", Severity.WARNING)  # fmt: skip
    values_changed: list[str] = []
    geoms_changed: list[str] = []
    for fid, (_feat, values, geom) in expected.items():
        feat = stored.get(fid)
        if feat is None:
            continue
        for index, value in values.items():
            now = feat.attribute(index)
            if not _same(now, value) and not _close(now, value):
                values_changed.append(f"feature {fid} {fields.at(index).name()}: sent "
                                      f"{to_json(value)!r}, stored {to_json(now)!r}")  # fmt: skip
        if geom is not None and geom.isNull():
            if not feat.geometry().isNull():
                geoms_changed.append(f"feature {fid}: the geometry was not removed")
        elif geom is not None and not feat.geometry().equals(geom):
            distance = feat.geometry().hausdorffDistance(geom)
            if distance > 0:
                geoms_changed.append(f"feature {fid}: moved up to {distance:.3g} "
                                     f"{_units(layer)}")  # fmt: skip
    if values_changed:
        result.warn("value_changed", "The data source stored some values differently from what "
                    "was sent: " + "; ".join(values_changed[:EXAMPLES]), Severity.WARNING,
                    examples=values_changed[:20])  # fmt: skip
    if geoms_changed:
        shown = "; ".join(geoms_changed[:EXAMPLES])
        result.warn("geometry_changed", "The data source stored some geometries differently "
                    f"from what was sent: {shown}", Severity.WARNING)  # fmt: skip


def _close(a: Any, b: Any) -> bool:
    try:
        return math.isclose(float(a), float(b), rel_tol=1e-12, abs_tol=0.0)
    except (TypeError, ValueError):
        return False


def _units(layer: Any) -> str:
    from qgis.core import QgsUnitTypes

    return str(QgsUnitTypes.toString(layer.crs().mapUnits()))


__all__ = ["EditsToolset", "FeaturesToolset", "convert"]
