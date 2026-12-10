# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The change journal: one undo step per tool call, rollback on failure, the AI changes log.

Every tool call that is not read-only runs inside :func:`middleware` (ADR-0026):

1. Before the call the project's state is captured: settings (CRS, ellipsoid, title), every
   layer (name, source, CRS, filter, full style, visibility, place in the layer tree, fields),
   layouts, bookmarks and map themes. Style export costs about 0.2 ms a layer (measured).
2. During the call, every vector-layer commit is watched. At ``beforeCommitChanges`` the edit
   buffer holds the new values and the data source still holds the old ones, so both are kept
   (attributes, geometries, deleted features, dropped fields with their values); the final ids
   of added features arrive with ``committedFeaturesAdded``. Layers removed during the call are
   copied first when they are memory layers (their data exists nowhere else). Files the call
   writes are noted by :func:`note_file` (called from every writer).
3. After the call the state is captured again and compared. The differences become one
   **change entry**, which :func:`revert` undoes: data edits are inverted through an edit
   buffer (after checking nobody changed the same features since), styles and layer settings
   are restored, removed layers come back with their ids, added layers go.

A call that fails is rolled back at once; a call that touched a protected layer is rolled
back and fails. ``project.new`` / ``project.open`` replace the project, so nothing before them
can be reverted.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from orogen_protocol import ToolError, ToolSpec
from orogen_qgis import policy
from orogen_qgis.compat import no_geometry_flag

log = logging.getLogger(__name__)

#: Change entries kept (oldest dropped first).
MAX_ENTRIES = 100
#: Old features kept per commit; a bigger commit is logged but cannot be reverted.
MAX_FEATURES = 100_000
#: Features copied from a removed memory layer; bigger ones cannot be restored.
MAX_CLONE_FEATURES = 200_000
#: Tools that replace the whole project.
PROJECT_REPLACERS = frozenset({"project.new", "project.open"})


# --------------------------------------------------------------------------- state capture


@dataclass(frozen=True)
class LayerState:
    """What can be restored about one layer."""

    id: str
    name: str
    layer_type: int
    provider: str
    source: str
    style: str
    field_style: str
    crs: str
    subset: str | None
    visible: bool
    parent: tuple[str, ...]
    index: int
    joins: tuple[tuple[Any, ...], ...] = ()
    join_infos: tuple[Any, ...] = field(default=(), compare=False, repr=False)

    #: Labels of :meth:`meta`, for the changes log.
    META = ("name", "CRS", "filter", "visibility", "group", "joins")

    def meta(self) -> tuple[Any, ...]:
        """Settings other than the style and the order (compared separately: see diff)."""
        return (self.name, self.crs, self.subset, self.visible, self.parent, self.joins)


@dataclass(frozen=True)
class ProjectState:
    """A project at one moment."""

    settings: tuple[str, str, str]
    layers: dict[str, LayerState]
    layouts: str
    bookmarks: str
    themes: str


def capture(project: Any) -> ProjectState:
    """Capture what the journal can restore."""
    from qgis.core import QgsReadWriteContext, QgsVectorLayerJoinInfo
    from qgis.PyQt.QtXml import QDomDocument

    positions = _tree_positions(project.layerTreeRoot())
    layers: dict[str, LayerState] = {}
    display, field_settings = _style_categories()
    for layer_id, layer in project.mapLayers().items():
        doc = QDomDocument()
        layer.exportNamedStyle(doc, QgsReadWriteContext(), display)
        fields_doc = QDomDocument()
        layer.exportNamedStyle(fields_doc, QgsReadWriteContext(), field_settings)
        parent, index, visible = positions.get(layer_id, ((), -1, True))
        infos = tuple(QgsVectorLayerJoinInfo(j) for j in getattr(layer, "vectorJoins", list)())
        layers[layer_id] = LayerState(
            id=layer_id,
            name=layer.name(),
            layer_type=_enum_int(layer.type()),
            provider=layer.providerType(),
            source=layer.source(),
            style=doc.toString(),
            field_style=fields_doc.toString(),
            crs=layer.crs().toWkt(),
            subset=layer.subsetString() if hasattr(layer, "subsetString") else None,
            visible=visible,
            parent=parent,
            index=index,
            joins=tuple(_join_key(j) for j in infos),
            join_infos=infos,
        )
    return ProjectState(
        settings=(project.crs().toWkt(), project.ellipsoid(), project.title()),
        layers=layers,
        layouts=_manager_xml(project.layoutManager()),
        bookmarks=_manager_xml(project.bookmarkManager()),
        themes=_themes_xml(project.mapThemeCollection()),
    )


def _style_categories() -> tuple[Any, Any]:
    """Style categories split into display (symbols, labels...) and field settings."""
    from qgis.core import QgsMapLayer

    from orogen_qgis.compat import enum

    def combine(names: tuple[str, ...]) -> Any:
        # OR named members: on PyQt6 (QGIS 4) "All & ~fields" decays to a plain int, which
        # exportNamedStyle refuses. Members missing from older QGIS versions are skipped.
        flags = None
        for name in names:
            try:
                member = enum(QgsMapLayer, "StyleCategory", name)
            except AttributeError:
                continue
            flags = member if flags is None else flags | member
        return flags

    return combine(_DISPLAY_CATEGORIES), combine(_FIELD_CATEGORIES)


#: Style categories restored as "display" and as "field settings" (QgsMapLayer.StyleCategory).
_FIELD_CATEGORIES = ("Fields", "Forms", "AttributeTable")
_DISPLAY_CATEGORIES = (
    "LayerConfiguration", "Symbology", "Symbology3D", "Labeling", "Actions", "MapTips",
    "Diagrams", "Rendering", "CustomProperties", "GeometryOptions", "Relations", "Temporal",
    "Legend", "Elevation", "Notes",
)  # fmt: skip


def _join_key(join: Any) -> tuple[Any, ...]:
    subset = join.joinFieldNamesSubset()
    return (join.joinLayerId(), join.joinFieldName(), join.targetFieldName(), join.prefix(),
            join.isUsingMemoryCache(), tuple(subset) if subset is not None else None)  # fmt: skip


def _enum_int(value: Any) -> int:
    return int(getattr(value, "value", value))


def _tree_positions(root: Any) -> dict[str, tuple[tuple[str, ...], int, bool]]:
    out: dict[str, tuple[tuple[str, ...], int, bool]] = {}

    def walk(group: Any, path: tuple[str, ...]) -> None:
        for index, child in enumerate(group.children()):
            if hasattr(child, "layerId"):
                out[child.layerId()] = (path, index, bool(child.itemVisibilityChecked()))
            else:
                walk(child, (*path, child.name()))

    walk(root, ())
    return out


def _manager_xml(manager: Any) -> str:
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument()
    doc.appendChild(manager.writeXml(doc))
    return str(doc.toString())


def _themes_xml(themes: Any) -> str:
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument("qgis")
    doc.appendChild(doc.createElement("qgis"))
    themes.writeXml(doc)
    return str(doc.toString())


# --------------------------------------------------------------------------- recorded changes


@dataclass
class DataChange:
    """One commit to a vector layer: old and new values."""

    layer_id: str
    layer_name: str
    attrs: dict[int, dict[str, tuple[Any, Any]]] = field(default_factory=dict)
    geoms: dict[int, tuple[Any, Any]] = field(default_factory=dict)
    deleted: dict[int, Any] = field(default_factory=dict)
    added: list[int] = field(default_factory=list)
    fields_added: list[str] = field(default_factory=list)
    fields_deleted: list[tuple[Any, dict[int, Any] | None]] = field(default_factory=list)
    problem: str | None = None

    def describe(self) -> str:
        """One line for the changes log."""
        parts = []
        if self.added:
            parts.append(f"{len(self.added)} feature(s) added")
        if self.attrs:
            parts.append(f"attributes of {len(self.attrs)} feature(s) changed")
        if self.geoms:
            parts.append(f"geometry of {len(self.geoms)} feature(s) changed")
        if self.deleted:
            parts.append(f"{len(self.deleted)} feature(s) deleted")
        if self.fields_added:
            parts.append(f"field(s) added: {', '.join(self.fields_added)}")
        if self.fields_deleted:
            names = ", ".join(f.name() for f, _ in self.fields_deleted)
            parts.append(f"field(s) deleted: {names}")
        return f"{self.layer_name}: " + ("; ".join(parts) or "saved without changes")


@dataclass
class Change:
    """One restorable difference between two project states."""

    #: settings, layer_added, layer_removed, style, layer, layouts, bookmarks, themes or data
    kind: str
    text: str
    touches: frozenset[str]
    before: Any = None
    layer_id: str | None = None
    problem: str | None = None
    #: Restored on revert but not listed (field settings that follow a field change).
    quiet: bool = False
    #: A copy of a removed memory layer (its data exists nowhere else).
    clone: Any = None


@dataclass
class FileWrite:
    """A file the call wrote."""

    path: str
    created: bool


@dataclass
class Entry:
    """One tool call's changes."""

    id: str
    time: str
    tool: str
    arguments: dict[str, Any]
    changes: list[Change]
    files: list[FileWrite]
    status: str = "applied"
    reverts: list[str] = field(default_factory=list)
    reverted_by: str | None = None
    blocked: list[str] = field(default_factory=list)

    @property
    def touches(self) -> frozenset[str]:
        """Everything this entry changed (layers, project parts, files)."""
        files = {f"file:{os.path.realpath(f.path)}" for f in self.files}
        return frozenset(files).union(*(c.touches for c in self.changes))

    @property
    def revertable(self) -> bool:
        """True if :meth:`Journal.revert` can undo this entry."""
        created = any(f.created for f in self.files)
        return (
            self.status == "applied"
            and (bool(self.changes) or created)
            and not any(c.problem for c in self.changes)
            and not self.blocked
        )

    def problems(self) -> list[str]:
        """Why (parts of) this entry cannot be reverted."""
        out = [c.problem for c in self.changes if c.problem] + self.blocked
        out += [f"{f.path} was overwritten; its old content was not kept" for f in self.files
                if not f.created]  # fmt: skip
        return out

    def summary(self) -> dict[str, Any]:
        """The changes-log row."""
        problems = self.problems()
        revertable = self.revertable
        layers = sorted({c.text.split(":", 1)[0] for c in self.changes if c.layer_id})
        return {
            "id": self.id,
            "time": self.time,
            "tool": self.tool,
            "arguments": self.arguments,
            "status": self.status,
            "revertable": revertable,
            "changes": [c.text for c in self.changes if not c.quiet]
            + [f"{'created' if f.created else 'overwrote'} {f.path}" for f in self.files],
            "layers": layers,
            "files": [{"path": f.path, "created": f.created} for f in self.files],
            "problems": problems,
            "reverts": self.reverts,
            "reverted_by": self.reverted_by,
        }


# --------------------------------------------------------------------------- recording


class Recorder:
    """Watches commits, removals and file writes during one call."""

    def __init__(self, project: Any) -> None:
        self.project = project
        self.data: list[DataChange] = []
        self.files: list[FileWrite] = []
        self.clones: dict[str, Any] = {}
        self._pending: dict[str, DataChange] = {}
        self._connections: list[tuple[Any, Any, Callable[..., None]]] = []

    def start(self) -> None:
        """Connect to the project and its vector layers."""
        assert self.project is not None
        for layer in self.project.mapLayers().values():
            self._watch(layer)
        self._connect(self.project, "layersAdded", self._watch_all)
        self._connect(self.project, "layerWillBeRemoved", self._removing)

    def stop(self) -> None:
        """Disconnect everything; a save that never finished is kept as not revertable."""
        from qgis.PyQt import sip

        for owner, signal, slot in self._connections:
            if sip.isdeleted(owner):  # a removed layer: its signals went with it
                continue
            with contextlib.suppress(TypeError, RuntimeError):
                signal.disconnect(slot)
        self._connections.clear()
        for change in self._pending.values():
            change.problem = (
                "the save failed part-way, so it is unknown which of these edits reached the "
                "data source; check the features"
            )
            self.data.append(change)
        self._pending.clear()

    def _connect(self, owner: Any, signal: str, slot: Callable[..., None]) -> None:
        bound = getattr(owner, signal)
        bound.connect(slot)
        self._connections.append((owner, bound, slot))

    def _watch_all(self, layers: list[Any]) -> None:
        for layer in layers:
            self._watch(layer)

    def _watch(self, layer: Any) -> None:
        if not hasattr(layer, "editBuffer"):
            return
        self._connect(layer, "beforeCommitChanges", lambda _stop, lyr=layer: self._before(lyr))
        self._connect(
            layer,
            "committedFeaturesAdded",
            lambda lid, feats: self._added(lid, [f.id() for f in feats]),
        )
        self._connect(
            layer,
            "committedAttributesAdded",
            lambda lid, flds: self._fields_added(lid, [f.name() for f in flds]),
        )
        self._connect(layer, "afterCommitChanges", lambda lyr=layer: self._after(lyr))

    def _before(self, layer: Any) -> None:
        from qgis.core import QgsFeatureRequest, QgsField, QgsGeometry

        buffer = layer.editBuffer()
        if buffer is None:
            return
        fields = layer.fields()
        provider = layer.dataProvider()
        new_attrs = {k: dict(v) for k, v in buffer.changedAttributeValues().items() if k >= 0}
        new_geoms = {k: QgsGeometry(v) for k, v in buffer.changedGeometries().items() if k >= 0}
        deleted = sorted(f for f in buffer.deletedFeatureIds() if f >= 0)
        change = DataChange(layer.id(), layer.name())
        wanted = set(new_attrs) | set(new_geoms) | set(deleted)
        if len(wanted) > MAX_FEATURES:
            change.problem = (
                f"{len(wanted):,} features changed in one save; the journal keeps at most "
                f"{MAX_FEATURES:,}"
            )
        else:
            old = {
                f.id(): f
                for f in provider.getFeatures(QgsFeatureRequest().setFilterFids(sorted(wanted)))
            }
            for fid, values in new_attrs.items():
                row = {}
                for index, value in values.items():
                    if 0 <= index < fields.count():
                        name = fields.at(index).name()
                        before = (
                            old[fid][name]
                            if fid in old and name in old[fid].fields().names()
                            else None
                        )
                        row[name] = (before, value)
                if row:
                    change.attrs[fid] = row
            for fid, geom in new_geoms.items():
                previous = QgsGeometry(old[fid].geometry()) if fid in old else QgsGeometry()
                change.geoms[fid] = (previous, geom)
            change.deleted = {fid: old[fid] for fid in deleted if fid in old}
        provider_fields = provider.fields()
        for index in buffer.deletedAttributeIds():
            if not 0 <= index < provider_fields.count():
                continue
            definition = QgsField(provider_fields.at(index))
            kept: dict[int, Any] | None = None
            if provider.featureCount() <= MAX_FEATURES:
                request = QgsFeatureRequest().setSubsetOfAttributes([index])
                request.setFlags(no_geometry_flag())
                kept = {f.id(): f.attribute(index) for f in provider.getFeatures(request)}
            change.fields_deleted.append((definition, kept))
        self._pending[layer.id()] = change

    def _added(self, layer_id: str, fids: list[int]) -> None:
        if layer_id in self._pending:
            self._pending[layer_id].added.extend(fids)

    def _fields_added(self, layer_id: str, names: list[str]) -> None:
        if layer_id in self._pending:
            self._pending[layer_id].fields_added.extend(names)

    def _after(self, layer: Any) -> None:
        change = self._pending.pop(layer.id(), None)
        if change is not None:
            self.data.append(change)

    def _removing(self, layer_id: str) -> None:
        from qgis.core import QgsFeatureRequest

        layer = self.project.mapLayer(layer_id)
        if layer is None or layer.providerType() != "memory":
            return
        if layer.featureCount() <= MAX_CLONE_FEATURES:
            self.clones[layer_id] = layer.materialize(QgsFeatureRequest())


# --------------------------------------------------------------------------- the journal


class FidMap:
    """Feature ids that changed when a revert re-added deleted features.

    A data source may give a re-added feature a new id (a memory layer always does; a
    GeoPackage does when the old id was taken meanwhile). Older entries name the old id;
    every revert and conflict check looks ids up here.
    """

    def __init__(self) -> None:
        self._maps: dict[str, dict[int, int]] = {}

    def record(self, layer_id: str, mapping: dict[int, int]) -> None:
        """Note that features ``old`` of a layer are now ``new``."""
        if mapping:
            self._maps.setdefault(layer_id, {}).update(mapping)

    def __call__(self, layer_id: str, fid: int) -> int:
        """The current id of feature ``fid``."""
        table = self._maps.get(layer_id, {})
        for _ in range(100):  # follow chains (a feature re-added more than once)
            if fid not in table or table[fid] == fid:
                break
            fid = table[fid]
        return fid


class Journal:
    """Keeps the change entries of this host process."""

    def __init__(self) -> None:
        self.fids = FidMap()
        self.entries: list[Entry] = []
        self._seq = 0
        self._recorder: Recorder | None = None
        self._reverting: list[str] = []
        #: Toolsets that only change what the user sees (map view, highlights, selection),
        #: not data: they pass through without a project snapshot (QGIS Desktop).
        self.skip_toolsets: set[str] = set()

    def recorder(self) -> Recorder | None:
        """The recorder of the call in progress, if any."""
        return self._recorder

    # ------------------------------------------------------------------ recording a call

    def run(
        self, spec: ToolSpec, arguments: dict[str, Any], call: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """Run one tool call inside the journal (the registry middleware)."""
        if spec.read_only or self._recorder is not None or spec.toolset in self.skip_toolsets:
            return call()
        from qgis.core import QgsProject

        if spec.qualified_name in PROJECT_REPLACERS:
            return self._replace_project(spec, arguments, call)
        project = QgsProject.instance()
        before = capture(project)
        buffers = _buffers(project)
        recorder = Recorder(project)
        self._recorder = recorder
        recorder.start()
        try:
            result = call()
        finally:
            recorder.stop()
            self._recorder = None
        reverting, self._reverting = self._reverting, []
        try:
            return self._finish(spec, arguments, result, project, before, buffers, recorder,
                                reverting)  # fmt: skip
        except Exception as exc:  # the call itself happened; never lose its result
            log.exception("change journal failed after %s", spec.qualified_name)
            result.setdefault("warnings", []).append({
                "code": "change_log_failed", "severity": "warning",
                "message": f"This call's changes could not be logged ({type(exc).__name__}: "
                f"{exc}), so changes_revert cannot undo them.",
            })  # fmt: skip
            return result

    def _finish(  # noqa: PLR0917 - internal step of run
        self,
        spec: ToolSpec,
        arguments: dict[str, Any],
        result: dict[str, Any],
        project: Any,
        before: ProjectState,
        buffers: dict[str, int],
        recorder: Recorder,
        reverting: list[str],
    ) -> dict[str, Any]:
        if result.get("is_error"):
            restored = _restore_buffers(project, buffers)
            changes = diff(before, capture(project), recorder)
            if changes or restored:
                return self._rolled_back(result, changes, recorder, "the call failed", restored)
            return result
        changes = diff(before, capture(project), recorder)
        if not changes and not recorder.files:
            return result
        protected = _protected(changes, before, project)
        if protected:
            return self._rolled_back(
                _error(
                    f"This call changed protected layer(s) {', '.join(protected)}.",
                    "protected_layer",
                    "Protected layers are set in the Orogen policy. Work on a copy instead "
                    "(layers_export, or a Processing output).",
                ),
                changes,
                recorder,
                "it changed a protected layer",
                _restore_buffers(project, buffers),
            )
        entry = self._record(spec, arguments, changes, recorder.files)
        if reverting:
            entry.reverts = list(reverting)
            for change_id in reverting:
                original = self.get(change_id)
                original.status, original.reverted_by = "reverted", entry.id
                for undone in original.reverts:  # reverting a revert re-applies its target
                    with contextlib.suppress(ToolError):
                        target = self.get(undone)
                        target.status, target.reverted_by = "applied", None
        result["change"] = {
            "id": entry.id,
            "changes": [c.text for c in entry.changes if not c.quiet]
            + [f"{'created' if f.created else 'overwrote'} {f.path}" for f in entry.files],
            "revertable": entry.revertable,
        }
        return result

    def _replace_project(
        self, spec: ToolSpec, arguments: dict[str, Any], call: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        """``project.new`` / ``project.open``: a boundary nothing before can be reverted past."""
        recorder = Recorder(None)
        self._recorder = recorder
        try:
            result = call()
        finally:
            self._recorder = None
        if result.get("is_error"):
            return result
        what = "new empty project" if spec.qualified_name == "project.new" else "project opened"
        change = Change("project", f"project replaced ({what})", frozenset({"project:all"}),
                        problem="the project was replaced")  # fmt: skip
        for older in self.entries:
            if "the project was replaced afterwards" not in older.blocked:
                older.blocked.append("the project was replaced afterwards")
        entry = self._record(spec, arguments, [change], recorder.files)
        result["change"] = {"id": entry.id, "changes": [change.text], "revertable": False}
        return result

    def _record(
        self,
        spec: ToolSpec,
        arguments: dict[str, Any],
        changes: list[Change],
        files: list[FileWrite],
    ) -> Entry:
        self._seq += 1
        entry = Entry(
            id=f"c{self._seq}",
            time=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            tool=spec.qualified_name,
            arguments=_trim(arguments),
            changes=changes,
            files=files,
        )
        self.entries.append(entry)
        del self.entries[:-MAX_ENTRIES]
        return entry

    def _rolled_back(
        self,
        result: dict[str, Any],
        changes: list[Change],
        recorder: Recorder,
        why: str,
        restored: list[str],
    ) -> dict[str, Any]:
        problems = apply_revert(changes, fids=self.fids)
        error = result.setdefault("error", {})
        details = error.setdefault("details", {}) or {}
        error["details"] = details
        details["rolled_back"] = [c.text for c in changes] + restored
        if problems:
            details["rollback_problems"] = problems
        created = [f.path for f in recorder.files if f.created and os.path.exists(f.path)]
        if created:
            details["files_left"] = created
        message = str(error.get("message", "")).rstrip()
        error["message"] = message if message.endswith(".") else message + "."
        note = f" Its changes were undone because {why}."
        if problems:
            note = f" Undoing its changes ({why}) was incomplete: {'; '.join(problems[:3])}."
        error["message"] = str(error.get("message", "")) + note
        return result

    # ------------------------------------------------------------------ files

    def note_file(self, path: str, *, existed: bool) -> None:
        """Record a file the current call is about to write."""
        if self._recorder is not None:
            self._recorder.files.append(FileWrite(str(path), created=not existed))

    # ------------------------------------------------------------------ reverting

    def get(self, change_id: str) -> Entry:
        """One entry by id.

        Raises:
            ToolError: ``not_found``.
        """
        for entry in self.entries:
            if entry.id == change_id:
                return entry
        known = ", ".join(e.id for e in self.entries[-10:]) or "none"
        raise ToolError(f"No change '{change_id}'.", code="not_found",
                        hint=f"Recent changes: {known}. changes_list shows them.")  # fmt: skip

    def revert(self, change_id: str, *, cascade: bool = False, force: bool = False,
               delete_files: bool = False) -> dict[str, Any]:  # fmt: skip
        """Undo one entry (and, with ``cascade``, the later ones that touched the same things).

        Raises:
            ToolError: The entry cannot be reverted, a later change touched the same things, or
                features changed since (``conflict``; ``force`` overrides the feature check).
        """
        entry = self.get(change_id)
        if entry.status != "applied":
            raise ToolError(f"{entry.id} was already reverted (by {entry.reverted_by}).",
                            code="already_reverted")  # fmt: skip
        blocking = [c.problem for c in entry.changes if c.problem] + entry.blocked
        if blocking:
            raise ToolError(f"{entry.id} cannot be reverted: {'; '.join(blocking)}.",
                            code="not_revertable")  # fmt: skip
        later: list[Entry] = []
        touched = set(entry.touches)
        for other in self.entries:  # transitive: a later change on what those touched counts too
            if other.status != "applied" or not _after(other.id, entry.id):
                continue
            if other.reverts and all(_after(r, entry.id) for r in other.reverts):
                continue  # a later change and its revert cancel out
            if other.touches & touched:
                later.append(other)
                touched |= other.touches
        if later and not cascade:
            ids = ", ".join(e.id for e in later)
            raise ToolError(
                f"Later change(s) {ids} touched the same layers or settings as {entry.id}.",
                code="conflict",
                hint=f"Revert {ids} first, or pass cascade=true to revert them too (newest first).",
                details={"later": [e.summary() for e in later]},
            )
        steps = [*sorted(later, key=lambda e: -int(e.id[1:])), entry]
        for step in steps[:-1]:
            blocking = [c.problem for c in step.changes if c.problem] + step.blocked
            if blocking:
                raise ToolError(f"{step.id} cannot be reverted: {'; '.join(blocking)}.",
                                code="not_revertable")  # fmt: skip
        if not force:
            conflicts = [c for step in steps for c in data_conflicts(step.changes, self.fids)]
            if conflicts:
                raise ToolError(
                    f"Features changed since {entry.id}: {'; '.join(conflicts[:3])}.",
                    code="conflict",
                    hint="Check the features; force=true reverts anyway (overwriting newer edits).",
                    details={"conflicts": conflicts},
                )
        if not any(step.changes for step in steps) and not delete_files:
            raise ToolError(f"{entry.id} only wrote files.", code="invalid_arguments",
                            hint="Pass delete_files=true to delete those it created.")  # fmt: skip
        self._reverting = [step.id for step in steps]
        problems: list[str] = []
        for step in steps:
            problems += apply_revert(step.changes, fids=self.fids)
        if problems:
            self._reverting = []
            raise ToolError(
                f"Reverting {entry.id} failed: {'; '.join(problems[:3])}",
                code="revert_failed",
                hint="What the revert had done was undone again; the project is as before.",
                details={"problems": problems},
            )
        removed = []
        if delete_files:
            for step in steps:
                for f in step.files:
                    if f.created and os.path.isfile(f.path):
                        os.remove(f.path)
                        removed.append(f.path)
        return {"reverted": [step.id for step in steps], "problems": problems,
                "files_deleted": removed}  # fmt: skip


def _buffers(project: Any) -> dict[str, int]:
    """Undo-stack position of every layer in an edit session."""
    out = {}
    for layer_id, layer in project.mapLayers().items():
        stack = layer.undoStack() if hasattr(layer, "isEditable") and layer.isEditable() else None
        if stack is not None:
            out[layer_id] = stack.index()
    return out


def _restore_buffers(project: Any, before: dict[str, int]) -> list[str]:
    """Take back unsaved edits a failed call made (in edit sessions it found or started)."""
    restored = []
    for layer_id, layer in project.mapLayers().items():
        if not (hasattr(layer, "isEditable") and layer.isEditable()):
            continue
        if layer_id in before:
            stack = layer.undoStack()
            if stack.index() > before[layer_id]:
                stack.setIndex(before[layer_id])
                restored.append(f"{layer.name()}: unsaved edits of this call undone")
        else:
            layer.rollBack()
            restored.append(f"{layer.name()}: edit session started by this call discarded")
    return restored


def _after(a: str, b: str) -> bool:
    return int(a[1:]) > int(b[1:])


def _trim(value: Any) -> Any:
    """Arguments as logged: long strings and lists cut (code up to 100 000 characters)."""
    if isinstance(value, str):
        return value if len(value) <= 100_000 else value[:100_000] + "…"
    if isinstance(value, dict):
        return {k: _trim(v) for k, v in list(value.items())[:100]}
    if isinstance(value, list):
        return [_trim(v) for v in value[:100]] + (["…"] if len(value) > 100 else [])
    return value


def _error(message: str, code: str, hint: str) -> dict[str, Any]:
    return {"is_error": True, "error": {"code": code, "message": message, "hint": hint},
            "warnings": []}  # fmt: skip


def _protected(changes: list[Change], before: ProjectState, project: Any) -> list[str]:
    rules = policy.current()
    if not rules.protected_layers:
        return []
    names = []
    for change in changes:
        guarded = change.kind in ("data", "layer_removed") or (
            change.kind == "layer" and change.before.crs != _crs_now(project, change.layer_id)
        )
        if change.layer_id is None or not guarded:
            continue
        layer = project.mapLayer(change.layer_id)
        if layer is None and change.layer_id in before.layers:
            state = before.layers[change.layer_id]
            names_to_check = _StateView(state)
            if rules.is_protected(names_to_check):
                names.append(state.name)
        elif layer is not None and rules.is_protected(layer):
            names.append(layer.name())
    return sorted(set(names))


def _crs_now(project: Any, layer_id: str | None) -> str | None:
    layer = project.mapLayer(layer_id) if layer_id else None
    return layer.crs().toWkt() if layer is not None else None


class _StateView:
    """A LayerState that answers like a QgsMapLayer for the policy's pattern match."""

    def __init__(self, state: LayerState) -> None:
        self._state = state

    def name(self) -> str:
        return self._state.name

    def id(self) -> str:
        return self._state.id

    def providerType(self) -> str:  # noqa: N802 - Qt naming
        return self._state.provider

    def source(self) -> str:
        return self._state.source


# --------------------------------------------------------------------------- diffing


def diff(before: ProjectState, after: ProjectState, recorder: Recorder) -> list[Change]:
    """The restorable differences between two states, oldest-applied first."""
    out: list[Change] = []
    if before.settings != after.settings:
        out.append(Change("settings", "project settings (CRS, ellipsoid or title) changed",
                          frozenset({"project:settings"}), before=before.settings))  # fmt: skip
    for layer_id, state in before.layers.items():
        if layer_id not in after.layers:
            clone = recorder.clones.get(layer_id)
            problem = None
            if state.provider == "memory" and clone is None:
                problem = f"memory layer '{state.name}' was too large to keep a copy"
            out.append(Change("layer_removed", f"{state.name}: layer removed",
                              frozenset({f"layer:{layer_id}"}), before=state,
                              layer_id=layer_id, problem=problem, clone=clone))  # fmt: skip
    common = set(before.layers) & set(after.layers)
    ranks_before, ranks_after = _ranks(before, common), _ranks(after, common)
    for layer_id, state in after.layers.items():
        if layer_id not in before.layers:
            out.append(Change("layer_added", f"{state.name}: layer added",
                              frozenset({f"layer:{layer_id}"}), layer_id=layer_id))  # fmt: skip
            continue
        old = before.layers[layer_id]
        key = frozenset({f"layer:{layer_id}"})
        if old.style != state.style:
            out.append(Change("style", f"{old.name}: style changed", key, old, layer_id))
        elif old.field_style != state.field_style:
            quiet = any(d.layer_id == layer_id and (d.fields_added or d.fields_deleted)
                        for d in recorder.data)  # fmt: skip
            out.append(Change("style", f"{old.name}: field settings (aliases, forms, virtual "
                              "fields) changed", key, old, layer_id, quiet=quiet))  # fmt: skip
        pairs = zip(LayerState.META, old.meta(), state.meta(), strict=True)
        what = [k for k, a, b in pairs if a != b]
        if old.parent == state.parent and ranks_before.get(layer_id) != ranks_after.get(layer_id):
            what.append("order")
        if what:
            out.append(Change("layer", f"{old.name}: {', '.join(what)} changed", key, old,
                              layer_id))  # fmt: skip
    for kind in ("layouts", "bookmarks", "themes"):
        if getattr(before, kind) != getattr(after, kind):
            out.append(Change(kind, f"{kind} changed", frozenset({f"project:{kind}"}),
                              before=getattr(before, kind)))  # fmt: skip
    for data in recorder.data:
        out.append(Change("data", data.describe(), frozenset({f"layer:{data.layer_id}"}),
                          before=data, layer_id=data.layer_id, problem=data.problem))  # fmt: skip
    return out


def _ranks(state: ProjectState, ids: set[str]) -> dict[str, int]:
    """Each layer's place among the given layers in its group (ignores others added/removed)."""
    groups: dict[tuple[str, ...], list[tuple[int, str]]] = {}
    for layer_id in ids:
        layer = state.layers[layer_id]
        groups.setdefault(layer.parent, []).append((layer.index, layer_id))
    return {lid: rank for members in groups.values()
            for rank, (_i, lid) in enumerate(sorted(members))}  # fmt: skip


# --------------------------------------------------------------------------- reverting


def data_conflicts(changes: list[Change], fids: FidMap) -> list[str]:
    """Features whose current values differ from what the change left (someone edited them)."""
    from qgis.core import QgsFeatureRequest, QgsProject

    project = QgsProject.instance()
    out: list[str] = []
    for change in changes:
        if change.kind != "data" or change.problem:
            continue
        data: DataChange = change.before
        layer = project.mapLayer(data.layer_id)
        if layer is None:
            continue

        def now_id(fid: int, layer_id: str = data.layer_id) -> int:
            return fids(layer_id, fid)

        ids = {now_id(f) for f in set(data.attrs) | set(data.geoms) | set(data.added)}
        request = QgsFeatureRequest().setFilterFids(sorted(ids))
        now = {f.id(): f for f in layer.getFeatures(request)}
        missing = [fid for fid in data.added if now_id(fid) not in now]
        if missing:
            out.append(f"{data.layer_name}: added feature(s) {missing[:5]} no longer exist")
        for fid, row in data.attrs.items():
            feat = now.get(now_id(fid))
            if feat is None:
                out.append(f"{data.layer_name}: feature {fid} no longer exists")
                continue
            for name, (_old, new) in row.items():
                if name in feat.fields().names() and not _same(feat[name], new):
                    out.append(f"{data.layer_name}: feature {fid} field {name} is now "
                               f"{feat[name]!r}, not {new!r}")  # fmt: skip
        for fid, (_old, new) in data.geoms.items():
            feat = now.get(now_id(fid))
            if feat is not None and not feat.geometry().equals(new):
                out.append(f"{data.layer_name}: geometry of feature {fid} changed since")
    return out


def _same(a: Any, b: Any) -> bool:
    def norm(v: Any) -> Any:
        if v is None or (hasattr(v, "isNull") and v.isNull()):
            return None
        return v

    return bool(norm(a) == norm(b))


def apply_revert(changes: list[Change], *, fids: FidMap) -> list[str]:
    """Undo ``changes`` (newest first). Returns what could not be undone."""
    from qgis.core import QgsProject

    project = QgsProject.instance()
    problems: list[str] = []
    removed_now = {c.layer_id for c in changes if c.kind == "layer_added"}
    order = {"data": 0, "layouts": 1, "bookmarks": 1, "themes": 1, "style": 2, "layer": 2,
             "layer_removed": 3, "layer_added": 4, "settings": 5, "project": 6}  # fmt: skip
    newest_first = changes[::-1]  # within each kind, undo the newest first (sort is stable)
    for change in sorted(newest_first, key=lambda c: order[c.kind]):
        if change.problem:
            problems.append(f"{change.text}: {change.problem}")
            continue
        try:
            if change.kind == "data" and change.layer_id not in removed_now:
                _revert_data(project, change.before, fids)
            elif change.kind == "style":
                _restore_style(project.mapLayer(change.layer_id), change.before)
            elif change.kind == "layer":
                _restore_meta(project, change.before)
            elif change.kind == "layer_removed":
                _restore_layer(project, change.before, change.clone)
            elif change.kind == "layer_added":
                _remove_layer(project, change.layer_id)
            elif change.kind == "layouts":
                _restore_manager(project.layoutManager(), change.before)
            elif change.kind == "bookmarks":
                _restore_manager(project.bookmarkManager(), change.before)
            elif change.kind == "themes":
                _restore_themes(project.mapThemeCollection(), change.before)
            elif change.kind == "settings":
                _restore_settings(project, change.before)
        except _RevertError as exc:
            problems.append(f"{change.text}: {exc}")
        except Exception as exc:  # keep undoing the rest
            log.exception("revert of %s failed", change.text)
            problems.append(f"{change.text}: {type(exc).__name__}: {exc}")
    return problems


class _RevertError(RuntimeError):
    pass


@contextlib.contextmanager
def _editing(layer: Any) -> Iterator[None]:
    if layer is None:
        raise _RevertError("the layer is no longer in the project")
    if layer.isEditable() and layer.isModified():
        raise _RevertError("the layer has unsaved edits; save or discard them first")
    started = not layer.isEditable()
    if started and not layer.startEditing():
        raise _RevertError("the layer cannot be edited")
    try:
        yield
    except BaseException:
        layer.rollBack(started)
        raise
    if not layer.commitChanges(started):
        errors = "; ".join(str(e) for e in layer.commitErrors()[-3:])
        layer.rollBack(started)
        raise _RevertError(f"saving failed: {errors}")


def _revert_data(project: Any, data: DataChange, fids: FidMap) -> None:
    from qgis.core import QgsFeature, QgsFeatureRequest

    layer = project.mapLayer(data.layer_id)

    def now(fid: int) -> int:
        return fids(data.layer_id, fid)

    old_ids: list[int] = []
    new_ids: list[int] = []

    def added(_layer_id: str, features: Any) -> None:
        new_ids.extend(f.id() for f in features)

    if layer is not None:
        layer.committedFeaturesAdded.connect(added)
    try:
        with _editing(layer):
            for name in data.fields_added:
                index = layer.fields().indexFromName(name)
                if index >= 0:
                    layer.deleteAttribute(index)
            for definition, _values in data.fields_deleted:
                if layer.fields().indexFromName(definition.name()) < 0:
                    layer.addAttribute(definition)
            layer.updateFields()
            for definition, values in data.fields_deleted:
                index = layer.fields().indexFromName(definition.name())
                for fid, value in (values or {}).items():
                    layer.changeAttributeValue(now(fid), index, value)
            if data.added:
                layer.deleteFeatures([now(f) for f in data.added])
            for fid, row in data.attrs.items():
                for name, (old, _new) in row.items():
                    index = layer.fields().indexFromName(name)
                    if index >= 0:
                        layer.changeAttributeValue(now(fid), index, old)
            for fid, (old, _new) in data.geoms.items():
                layer.changeGeometry(now(fid), old)
            keys = {layer.fields().at(i).name() for i in layer.dataProvider().pkAttributeIndexes()}
            for fid, feature in data.deleted.items():
                restored = QgsFeature(layer.fields())
                taken = any(layer.getFeatures(QgsFeatureRequest().setFilterFid(fid)))
                for name in feature.fields().names():
                    if layer.fields().indexFromName(name) < 0 or (taken and name in keys):
                        continue  # a key now used by another feature: the source assigns one
                    restored.setAttribute(name, feature[name])
                restored.setGeometry(feature.geometry())
                if not layer.addFeature(restored):
                    raise _RevertError("a deleted feature could not be added back")
                old_ids.append(fid)
    finally:
        if layer is not None:
            with contextlib.suppress(TypeError, RuntimeError):
                layer.committedFeaturesAdded.disconnect(added)
    if len(new_ids) == len(old_ids):
        fids.record(data.layer_id, {o: n for o, n in zip(old_ids, new_ids, strict=True) if o != n})


def _restore_style(layer: Any, state: LayerState) -> None:
    from qgis.PyQt.QtXml import QDomDocument

    if layer is None:
        raise _RevertError("the layer is no longer in the project")
    for xml, categories in zip((state.style, state.field_style), _style_categories(), strict=True):
        doc = QDomDocument()
        doc.setContent(xml)
        ok, message = layer.importNamedStyle(doc, categories)
        if not ok:
            raise _RevertError(f"the old style could not be applied: {message}")
    layer.triggerRepaint()
    layer.emitStyleChanged()


def _restore_meta(project: Any, state: LayerState) -> None:
    from qgis.core import QgsCoordinateReferenceSystem

    layer = project.mapLayer(state.id)
    if layer is None:
        raise _RevertError("the layer is no longer in the project")
    layer.setName(state.name)
    if layer.crs().toWkt() != state.crs:
        layer.setCrs(QgsCoordinateReferenceSystem.fromWkt(state.crs))
    can_filter = state.subset is not None and hasattr(layer, "setSubsetString")
    changed = can_filter and layer.subsetString() != state.subset
    if changed and not layer.setSubsetString(state.subset):
        raise _RevertError("the old filter could not be set")
    if hasattr(layer, "vectorJoins"):
        current = tuple(_join_key(j) for j in layer.vectorJoins())
        if current != state.joins:
            for join in list(layer.vectorJoins()):
                layer.removeJoin(join.joinLayerId())
            for join in state.join_infos:
                if project.mapLayer(join.joinLayerId()) is None:
                    raise _RevertError("a joined layer is no longer in the project")
                layer.addJoin(join)
    _place(project, state)


def _place(project: Any, state: LayerState) -> None:
    root = project.layerTreeRoot()
    node = root.findLayer(state.id)
    if node is None:
        return
    parent = root
    for name in state.parent:
        group = parent.findGroup(name)
        parent = group if group is not None else parent.addGroup(name)
    current = node.parent()
    if current is not parent or current.children().index(node) != state.index:
        clone = node.clone()
        index = min(max(state.index, 0), len(parent.children()))
        parent.insertChildNode(index, clone)
        current.removeChildNode(node)
        node = clone
    node.setItemVisibilityChecked(state.visible)


def _restore_layer(project: Any, state: LayerState, clone: Any) -> None:
    from qgis.core import QgsMapLayerFactory

    if state.provider == "memory":
        if clone is None:
            raise _RevertError("no copy of the memory layer was kept")
        from qgis.core import QgsFeatureRequest

        layer = clone.materialize(QgsFeatureRequest())  # the kept copy stays for later reverts
    else:
        options = QgsMapLayerFactory.LayerOptions(project.transformContext())
        layer_type = _layer_type(state.layer_type)
        layer = QgsMapLayerFactory.createLayer(state.source, state.name, layer_type, options,
                                               state.provider)  # fmt: skip
        if layer is None or not layer.isValid():
            raise _RevertError(f"its source can no longer be opened ({state.source})")
    if project.mapLayer(state.id) is None:
        layer.setId(state.id)
    layer.setName(state.name)
    project.addMapLayer(layer, False)
    root = project.layerTreeRoot()
    parent = root
    for name in state.parent:
        group = parent.findGroup(name)
        parent = group if group is not None else parent.addGroup(name)
    parent.insertLayer(min(max(state.index, 0), len(parent.children())), layer)
    _restore_style(layer, state)
    _restore_meta(project, LayerState(**{**state.__dict__, "id": layer.id()}))


def _layer_type(value: int) -> Any:
    from qgis.core import Qgis

    enum = getattr(Qgis, "LayerType", None)
    if enum is not None:
        for member in enum.__members__.values() if hasattr(enum, "__members__") else []:
            if _enum_int(member) == value:
                return member
        with contextlib.suppress(Exception):
            return enum(value)
    from qgis.core import QgsMapLayerType  # pragma: no cover - very old bindings

    return QgsMapLayerType(value)


def _remove_layer(project: Any, layer_id: str | None) -> None:
    layer = project.mapLayer(layer_id) if layer_id else None
    if layer is None:
        return
    if getattr(layer, "isModified", lambda: False)():
        raise _RevertError("the layer has unsaved edits; it was left in the project")
    project.removeMapLayer(layer_id)


def _restore_manager(manager: Any, xml: str) -> None:
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument()
    doc.setContent(xml)
    manager.clear()
    if not manager.readXml(doc.documentElement(), doc):
        raise _RevertError("the saved state could not be read back")


def _restore_themes(themes: Any, xml: str) -> None:
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument()
    doc.setContent(xml)
    themes.clear()
    themes.readXml(doc)


def _restore_settings(project: Any, settings: tuple[str, str, str]) -> None:
    from qgis.core import QgsCoordinateReferenceSystem

    crs, ellipsoid, title = settings
    if project.crs().toWkt() != crs:
        project.setCrs(QgsCoordinateReferenceSystem.fromWkt(crs))
    project.setEllipsoid(ellipsoid)
    project.setTitle(title)


# --------------------------------------------------------------------------- module state

JOURNAL = Journal()


def middleware(
    spec: ToolSpec, arguments: dict[str, Any], call: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Registry middleware: run every non-read-only call inside the journal."""
    return JOURNAL.run(spec, arguments, call)


def note_file(path: Any, *, existed: bool) -> None:
    """Record a file the current call writes (called by every writer)."""
    JOURNAL.note_file(str(path), existed=existed)


__all__ = ["JOURNAL", "Journal", "capture", "diff", "middleware", "note_file"]
