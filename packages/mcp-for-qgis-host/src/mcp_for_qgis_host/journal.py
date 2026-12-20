# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The change journal: one undo step per tool call, rollback on failure, the AI changes log.

Every tool call that is not read-only runs inside :func:`middleware` (ADR-0026):

1. Before the call the project's state is captured: settings (CRS, ellipsoid, title), every
   layer (name, source, CRS, filter, full style, visibility, place in the layer tree, fields),
   and each layout, bookmark and map theme (with the layer styles pinned for the theme).
   Style export costs about 0.2 ms a layer (measured).
2. During the call, every vector-layer commit is watched. At ``beforeCommitChanges`` the edit
   buffer holds the new values and the data source still holds the old ones, so both are kept
   (attributes, geometries, deleted features, dropped fields with their values, renamed
   fields); the final ids of added features arrive with ``committedFeaturesAdded``. Layers
   removed during the call are copied first when they are memory layers (their data exists
   nowhere else). Files the call writes are noted by :func:`note_file` (called from every
   writer).
3. After the call the state is captured again and compared. The differences become one
   **change entry**, which :func:`revert` undoes: data edits are inverted through an edit
   buffer (after checking nobody changed the same features since), removed layers come back
   with their ids, added layers go. Styles, layer settings, layouts, bookmarks and themes are
   restored piece by piece: only what the call changed, and only if it is still as the call
   left it (a later change by hand is a conflict, not something to overwrite).

A call that fails is rolled back at once; a call that touched a protected layer is rolled
back and fails. ``project.new`` / ``project.open`` replace the project, so nothing before them
can be reverted.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import os
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from mcp_for_qgis_host import policy, waiting
from mcp_for_qgis_host.compat import geometry_equals, no_geometry_flag
from mcp_for_qgis_host.paths import real_key
from mcp_for_qgis_protocol import ToolError, ToolSpec

log = logging.getLogger(__name__)

#: Change entries kept (oldest dropped first).
MAX_ENTRIES = 100
#: Old features kept per commit; a bigger commit is logged but cannot be reverted.
MAX_FEATURES = 100_000
#: Features copied from a removed memory layer; bigger ones cannot be restored.
MAX_CLONE_FEATURES = 200_000
#: Tools that replace the whole project.
PROJECT_REPLACERS = frozenset({"project.new", "project.open"})
#: Saved layer styles named "theme: <name>" belong to that map theme (see toolsets.views).
THEME_PIN_PREFIX = "theme: "
#: Folders a background Processing job writes its outputs to (mcp_for_qgis.jobs: ``_output_dir``).
_JOB_FOLDER = re.compile(
    r"(^|/)(processing_mcp_for_qgis_[0-9a-f]{32}/j[0-9a-f]{10}|mcp_for_qgis_j[0-9a-f]{10})/"
)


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
    #: Which of the layer's saved styles is in use (themes.apply switches it).
    current_style: str = ""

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
    #: One entry per layout (by name), bookmark (by id) and map theme (by name), so that a
    #: revert can put back the ones a call changed and leave the others alone.
    layouts: dict[str, Any]
    bookmarks: dict[str, Any]
    themes: dict[str, Any]


def capture(project: Any) -> ProjectState:
    """Capture what the journal can restore."""
    from qgis.core import QgsReadWriteContext, QgsVectorLayerJoinInfo
    from qgis.PyQt.QtXml import QDomDocument

    positions = _tree_positions(project.layerTreeRoot())
    layers: dict[str, LayerState] = {}
    pins: dict[str, list[tuple[str, str]]] = {}
    display, field_settings = _style_categories()
    for layer_id, layer in project.mapLayers().items():
        manager = layer.styleManager()
        for style in manager.styles() if manager is not None else []:
            if style.startswith(THEME_PIN_PREFIX):
                pinned = (layer_id, manager.style(style).xmlData())
                pins.setdefault(style[len(THEME_PIN_PREFIX) :], []).append(pinned)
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
            current_style=manager.currentStyle() if manager is not None else "",
        )
    return ProjectState(
        settings=(project.crs().toWkt(), project.ellipsoid(), project.title()),
        layers=layers,
        layouts=_manager_items(project.layoutManager(), "name"),
        bookmarks=_manager_items(project.bookmarkManager(), "id"),
        themes=_theme_items(project.mapThemeCollection(), pins),
    )


def _style_categories() -> tuple[Any, Any]:
    """Style categories split into display (symbols, labels...) and field settings."""
    from qgis.core import QgsMapLayer

    from mcp_for_qgis_host.compat import enum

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


def _manager_items(manager: Any, key: str) -> dict[str, Any]:
    """Each layout or bookmark of a manager as its own XML document, by name or id."""
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument()
    root = manager.writeXml(doc)
    out: dict[str, Any] = {}
    child = root.firstChildElement()
    while not child.isNull():
        item = QDomDocument()
        item.appendChild(item.importNode(child, True))
        out[child.attribute(key)] = str(item.toString())
        child = child.nextSiblingElement()
    return out


def _theme_items(themes: Any, pins: dict[str, list[tuple[str, str]]]) -> dict[str, Any]:
    """Each map theme as (its XML or None, its pinned styles as (layer id, style XML))."""
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument("qgis")
    doc.appendChild(doc.createElement("qgis"))
    themes.writeXml(doc)
    presets: dict[str, str] = {}
    child = doc.documentElement().firstChildElement("visibility-presets").firstChildElement()
    while not child.isNull():
        item = QDomDocument("qgis")  # a document QgsMapThemeCollection.readXml reads
        holder = item.createElement("visibility-presets")
        item.appendChild(item.createElement("qgis")).appendChild(holder)
        holder.appendChild(item.importNode(child, True))
        presets[child.attribute("name")] = str(item.toString())
        child = child.nextSiblingElement()
    return {name: (presets.get(name), tuple(sorted(pins.get(name, ()))))
            for name in {*presets, *pins}}  # fmt: skip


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
    #: (old name, new name); ``attrs`` uses the new names.
    fields_renamed: list[tuple[str, str]] = field(default_factory=list)
    #: Where the layer's feature ids stood (:meth:`FidMap.epoch`) when this was saved.
    epoch: int = 0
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
        if self.fields_renamed:
            names = ", ".join(f"{old} to {new}" for old, new in self.fields_renamed)
            parts.append(f"field(s) renamed: {names}")
        return f"{self.layer_name}: " + ("; ".join(parts) or "saved without changes")


@dataclass
class Change:
    """One restorable difference between two project states."""

    #: settings, layer_added, layer_removed, style, layer, layouts, bookmarks, themes, data or
    #: file_deleted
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
    #: What the call left (same shape as ``before``): a revert first checks that it is still
    #: there, so that it does not undo what somebody changed afterwards.
    after: Any = None
    #: The parts that changed (style categories, layer settings); only these are restored.
    what: tuple[str, ...] = ()
    #: Feature ids of the removed memory layer -> ids in ``clone`` (None: not known), and
    #: where the layer's ids stood then (:meth:`FidMap.epoch`).
    clone_fids: dict[int, int] | None = None
    epoch: int = 0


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
        files = {f"file:{real_key(f.path)}" for f in self.files}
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

    def __init__(self, project: Any, fids: FidMap | None = None) -> None:
        self.project = project
        self.fids = fids
        self.data: list[DataChange] = []
        self.files: list[FileWrite] = []
        #: Files a revert deleted (``delete_files``).
        self.deleted: list[str] = []
        self.clones: dict[str, Any] = {}
        #: Per removed memory layer: its feature ids -> the ids in its copy.
        self.clone_fids: dict[str, dict[int, int] | None] = {}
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
        if self.fids is not None:
            change.epoch = self.fids.epoch(layer.id())
        provider_fields = provider.fields()
        # The edit buffer shows the new names; the data source still has the old ones.
        for index in range(fields.count()):
            origin = fields.fieldOriginIndex(index)
            if _from_provider(fields.fieldOrigin(index)) and 0 <= origin < provider_fields.count():
                old_name, new_name = provider_fields.at(origin).name(), fields.at(index).name()
                if old_name != new_name:
                    change.fields_renamed.append((old_name, new_name))
        old_names = {new: old for old, new in change.fields_renamed}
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
                        source = old_names.get(name, name)
                        before = (
                            old[fid][source]
                            if fid in old and source in old[fid].fields().names()
                            else None
                        )
                        row[name] = (before, value)
                if row:
                    change.attrs[fid] = row
            for fid, geom in new_geoms.items():
                previous = QgsGeometry(old[fid].geometry()) if fid in old else QgsGeometry()
                change.geoms[fid] = (previous, geom)
            change.deleted = {fid: old[fid] for fid in deleted if fid in old}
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
            clone = layer.materialize(QgsFeatureRequest())
            self.clones[layer_id] = clone
            # The copy numbers its features from 1: keep which is which for older entries.
            self.clone_fids[layer_id] = _copied_fids(layer, clone)


def _from_provider(origin: Any) -> bool:
    """True for a field of the data source (not joined, virtual or added in the buffer)."""
    # Qgis.FieldOrigin.Provider (3.38+) or the older QgsFields.OriginProvider (1).
    return str(getattr(origin, "name", origin)) in ("Provider", "OriginProvider", "1")


def _copied_fids(source: Any, copy: Any) -> dict[int, int] | None:
    """Feature ids of ``source`` -> ids in its ``materialize`` copy, or None if unclear.

    A memory layer numbers features in the order they arrive, so the n-th feature read from
    the source is the n-th id of the copy.
    """
    from qgis.core import QgsFeatureRequest

    request = QgsFeatureRequest().setSubsetOfAttributes([])
    request.setFlags(no_geometry_flag())
    old = [f.id() for f in source.getFeatures(request)]
    new = sorted(f.id() for f in copy.getFeatures(request))
    if len(old) != len(new) or len(set(old)) != len(old):
        return None
    return dict(zip(old, new, strict=True))


# --------------------------------------------------------------------------- the journal


class FidMap:
    """Feature ids that changed after an entry was recorded.

    A data source may give a re-added feature a new id (a memory layer always does; a
    GeoPackage does when the old id was taken meanwhile), and a memory layer that was removed
    and restored numbers all its features again. Older entries name the old ids; every revert
    and conflict check looks ids up here.

    The changes are kept in order, and an entry is translated through those made after it was
    recorded only (its :attr:`DataChange.epoch`): a restored layer reuses ids, so the same
    number means different features at different times. A feature that was deleted before
    such a renumbering has no number afterwards; it is followed as ``(event, old id)`` until
    a revert adds it back.
    """

    #: Returned for a feature that is not in the layer (no feature has this id).
    NO_FEATURE = -(2**62)

    def __init__(self) -> None:
        # Per layer: (old -> new, True if it lists every feature of the layer), or None for
        # a renumbering that is not known.
        self._events: dict[str, list[tuple[dict[Any, int], bool] | None]] = {}

    def epoch(self, layer_id: str) -> int:
        """How many id changes a layer has had so far (stored with each data change)."""
        return len(self._events.get(layer_id, ()))

    def record(self, layer_id: str, mapping: dict[Any, int], *, total: bool = False) -> None:
        """Note that features ``old`` (from :meth:`track`) of a layer are now ``new``.

        ``total`` says the mapping lists every feature the layer now has (it was restored
        from a copy): any other id is of a feature that is gone.
        """
        if mapping or total:
            self._events.setdefault(layer_id, []).append((dict(mapping), total))

    def lose(self, layer_id: str) -> None:
        """Note that a layer's features were renumbered in a way that is not known."""
        self._events.setdefault(layer_id, []).append(None)

    def known(self, layer_id: str, since: int = 0) -> bool:
        """False if ids recorded at epoch ``since`` can no longer be translated."""
        return None not in self._events.get(layer_id, [])[since:]

    def track(self, layer_id: str, fid: int, since: int = 0) -> Any:
        """Where the feature that was ``fid`` at epoch ``since`` is now.

        Its current id, or ``(event, old id)`` if it was not in the layer when the layer was
        renumbered (the key under which a later re-add is recorded).
        """
        value: Any = fid
        for index, event in enumerate(self._events.get(layer_id, [])[since:], since):
            if event is None:
                continue
            mapping, total = event
            if value in mapping:
                value = mapping[value]
            elif total and isinstance(value, int):
                value = (index, value)
        return value

    def __call__(self, layer_id: str, fid: int, since: int = 0) -> int:
        """The current id of the feature that was ``fid`` at epoch ``since``."""
        value = self.track(layer_id, fid, since)
        return value if isinstance(value, int) else self.NO_FEATURE


#: Why a data change whose feature ids were lost cannot be reverted.
_IDS_LOST = (
    "the layer was removed and restored since, and its features could not be matched to "
    "their new ids"
)


@dataclass
class _Running:
    """The call being recorded: where it started from."""

    project: Any
    before: ProjectState
    buffers: dict[str, int]
    recorder: Recorder
    #: Waits in progress during which recording is stopped.
    waits: int = 0


class Journal:
    """Keeps the change entries of this host process."""

    def __init__(self) -> None:
        self.fids = FidMap()
        self.entries: list[Entry] = []
        self._seq = 0
        self._recorder: Recorder | None = None
        self._running: _Running | None = None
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
        recorder = Recorder(project, self.fids)
        running = _Running(project, capture(project), _buffers(project), recorder)
        self._recorder = recorder
        self._running = running
        recorder.start()
        try:
            result = call()
        finally:
            recorder.stop()
            self._recorder = None
            self._running = None
        reverting, self._reverting = self._reverting, []
        try:
            return self._finish(spec, arguments, result, project, running.before,
                                running.buffers, recorder, reverting)  # fmt: skip
        except Exception as exc:  # the call itself happened; never lose its result
            log.exception("change journal failed after %s", spec.qualified_name)
            result.setdefault("warnings", []).append({
                "code": "change_log_failed", "severity": "warning",
                "message": f"This call's changes could not be logged ({type(exc).__name__}: "
                f"{exc}), so changes_revert cannot undo them.",
            })  # fmt: skip
            return result

    # While a call waits in an event loop (mcp_for_qgis_host.waiting) the user keeps working in
    # QGIS. What they change meanwhile is theirs: it must not be logged as the agent's change,
    # reverted with it, or rolled back when the call fails.

    def wait_started(self, _wait: Any) -> None:
        """A call starts waiting: stop recording, if the call has changed nothing so far."""
        running = self._running
        if running is None or running.waits:
            if running is not None:
                running.waits += 1
            return
        try:
            untouched = (
                not running.recorder.data
                and _buffers(running.project) == running.buffers
                and not diff(running.before, capture(running.project), running.recorder)
            )
        except Exception:  # cannot tell: keep recording, as before
            log.exception("could not compare the project before a wait")
            untouched = False
        if untouched:
            # (A call that did change something first keeps recording through its wait:
            # the user's changes during it are then logged with the call's.)
            running.recorder.stop()
            running.waits = 1

    def wait_finished(self, _wait: Any) -> None:
        """The wait is over: the project as the user left it is the call's starting point."""
        running = self._running
        if running is None or not running.waits:
            return
        running.waits -= 1
        if running.waits:
            return
        running.before = capture(running.project)
        running.buffers = _buffers(running.project)
        running.recorder.start()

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
        if spec.qualified_name == "layers.add":
            recorder.files += _job_outputs(changes, project, recorder.files)
        if not changes and not recorder.files and not reverting:
            return result  # (a revert that only deleted files, or found them gone, is logged)
        protected = _protected(changes, before, project)
        if protected:
            return self._rolled_back(
                _error(
                    f"This call changed protected layer(s) {', '.join(protected)}.",
                    "protected_layer",
                    "Protected layers are set in the MCP for QGIS policy. Work on a copy instead "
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
        self._block_lost_ids()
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

    def _block_lost_ids(self) -> None:
        """Mark data changes whose feature ids a layer restore lost as not revertable."""
        for entry in self.entries:
            for change in entry.changes:
                if change.kind != "data" or change.problem:
                    continue
                if not self.fids.known(change.before.layer_id, change.before.epoch):
                    change.problem = _IDS_LOST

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
                what it changed (features, a style, a bookmark...) was changed again since
                (``conflict``; ``force`` overrides that last check).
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
            conflicts = state_conflicts([step.changes for step in steps])
            if conflicts:
                raise ToolError(
                    f"Changed again since {entry.id}: {'; '.join(conflicts[:3])}.",
                    code="conflict",
                    hint="Somebody (the user, or code) changed these after the call. Leave them, "
                    "or pass force=true to put back what was there before the call anyway.",
                    details={"conflicts": conflicts},
                )
        if not any(step.changes for step in steps) and not delete_files:
            raise ToolError(f"{entry.id} only wrote files.", code="invalid_arguments",
                            hint="Pass delete_files=true to delete those it created.")  # fmt: skip
        self._reverting = [step.id for step in steps]
        problems: list[str] = []
        for step in steps:
            problems += apply_revert(step.changes, fids=self.fids)
        self._block_lost_ids()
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
        if self._recorder is not None:  # logged, so that the reverted entries are marked
            self._recorder.deleted += removed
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
                          frozenset({"project:settings"}), before=before.settings,
                          after=after.settings))  # fmt: skip
    for layer_id, state in before.layers.items():
        if layer_id not in after.layers:
            clone = recorder.clones.get(layer_id)
            problem = None
            if state.provider == "memory" and clone is None:
                problem = f"memory layer '{state.name}' was too large to keep a copy"
            epoch = recorder.fids.epoch(layer_id) if recorder.fids is not None else 0
            copied = recorder.clone_fids.get(layer_id)
            out.append(Change("layer_removed", f"{state.name}: layer removed",
                              frozenset({f"layer:{layer_id}"}), before=state,
                              layer_id=layer_id, problem=problem, clone=clone,
                              clone_fids=copied, epoch=epoch))  # fmt: skip
    common = set(before.layers) & set(after.layers)
    ranks_before, ranks_after = _ranks(before, common), _ranks(after, common)
    refielded = _refielded(recorder.data)
    for layer_id, state in after.layers.items():
        if layer_id not in before.layers:
            out.append(Change("layer_added", f"{state.name}: layer added",
                              frozenset({f"layer:{layer_id}"}), layer_id=layer_id))  # fmt: skip
            continue
        old = before.layers[layer_id]
        key = frozenset({f"layer:{layer_id}"})
        styled = tuple(k for k in _STYLE_PARTS if _layer_part(old, k) != _layer_part(state, k))
        if "style" in styled:
            out.append(Change("style", f"{old.name}: style changed", key, old, layer_id,
                              after=state, what=styled))  # fmt: skip
        elif styled:
            out.append(Change("style", f"{old.name}: field settings (aliases, forms, virtual "
                              "fields) changed", key, old, layer_id, quiet=layer_id in refielded,
                              after=state, what=styled))  # fmt: skip
        pairs = zip(LayerState.META, old.meta(), state.meta(), strict=True)
        what = [k for k, a, b in pairs if a != b]
        if old.parent == state.parent and ranks_before.get(layer_id) != ranks_after.get(layer_id):
            what.append("order")
        if what:
            out.append(Change("layer", f"{old.name}: {', '.join(what)} changed", key, old,
                              layer_id, after=state, what=tuple(what)))  # fmt: skip
    for kind in _ITEM_KINDS:
        was, now = getattr(before, kind), getattr(after, kind)
        keys = sorted(k for k in {*was, *now} if was.get(k) != now.get(k))
        if keys:  # only the layouts, bookmarks or themes that differ: the others are not ours
            out.append(Change(kind, f"{kind} changed",
                              frozenset(f"project:{kind}:{k}" for k in keys),
                              before={k: was.get(k) for k in keys},
                              after={k: now.get(k) for k in keys}))  # fmt: skip
    for data in recorder.data:
        out.append(Change("data", data.describe(), frozenset({f"layer:{data.layer_id}"}),
                          before=data, layer_id=data.layer_id, problem=data.problem))  # fmt: skip
    for path in recorder.deleted:
        out.append(Change("file_deleted", f"deleted {path}",
                          frozenset({f"file:{real_key(path)}"}),
                          problem="deleted files cannot be restored"))  # fmt: skip
    return out


#: Project parts kept item by item (see ProjectState).
_ITEM_KINDS = ("layouts", "bookmarks", "themes")
#: The two halves of a layer's style (LayerState attributes), restored separately.
_STYLE_PARTS = ("style", "field_style")


def _refielded(data: list[DataChange]) -> set[str]:
    """Layers whose fields a save added, deleted or renamed (their field settings follow)."""
    return {d.layer_id for d in data if d.fields_added or d.fields_deleted or d.fields_renamed}


def _job_outputs(changes: list[Change], project: Any, noted: list[FileWrite]) -> list[FileWrite]:
    """Files of added layers that a background Processing job wrote.

    The job ran in a worker QGIS, whose own journal is not this one; its outputs reach the
    project through ``layers.add``. A file in a job's output folder, or one a plan of this
    session named as its output, was made by that job, so it is logged as written by the
    call that added it (``delete_files`` can then remove one it created).
    """
    from qgis.core import QgsProviderRegistry

    known = {real_key(f.path) for f in noted}
    out: list[FileWrite] = []
    for change in changes:
        layer = project.mapLayer(change.layer_id) if change.kind == "layer_added" else None
        if layer is None:
            continue
        parts = QgsProviderRegistry.instance().decodeUri(layer.providerType(), layer.source())
        path = str(parts.get("path") or layer.source().split("|")[0])
        real = real_key(path)
        if not os.path.isfile(path) or real in known:
            continue
        existed = _take_planned_file(real)
        if existed is not None or _JOB_FOLDER.search(path.replace(os.sep, "/")):
            known.add(real)
            out.append(FileWrite(path, created=not existed))
    return out


#: Output files of recent Processing plans, by plan token: (path, existed when planned). A
#: background run writes them in a worker QGIS; they are logged here when the output is added
#: as a layer, or by ``processing.finish`` when it is not.
_PLANNED: dict[str, list[tuple[str, bool]]] = {}
PLANS_KEPT = 500


def remember_plan(files: list[tuple[str, bool]]) -> str:
    """Keep the output files of a plan; returns the token that names them."""
    token = uuid.uuid4().hex
    _PLANNED[token] = list(files)
    for old in list(_PLANNED)[:-PLANS_KEPT]:
        del _PLANNED[old]
    return token


def take_plan(token: str) -> list[tuple[str, bool]] | None:
    """The files of a plan that are not logged yet (once); None for an unknown token."""
    return _PLANNED.pop(token, None)


def _take_planned_file(real: str) -> bool | None:
    """Whether a planned output file existed before its run; None if no plan names it."""
    for files in _PLANNED.values():
        for item in files:
            if real_key(item[0]) == real:
                files.remove(item)
                return item[1]
    return None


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

        if not fids.known(data.layer_id, data.epoch):
            out.append(f"{data.layer_name}: {_IDS_LOST}")
            continue
        for _old, new in data.fields_renamed:
            if layer.fields().indexFromName(new) < 0:
                out.append(f"{data.layer_name}: field {new} was renamed or removed since")

        def now_id(fid: int, layer_id: str = data.layer_id, since: int = data.epoch) -> int:
            return fids(layer_id, fid, since)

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
            if feat is not None and not _same_geometry(feat.geometry(), new):
                out.append(f"{data.layer_name}: geometry of feature {fid} changed since")
    return out


def _same(a: Any, b: Any) -> bool:
    def norm(v: Any) -> Any:
        if v is None or (hasattr(v, "isNull") and v.isNull()):
            return None
        return v

    return bool(norm(a) == norm(b))


#: A layer that a change names but the project no longer has.
_GONE = object()
#: Per restored piece (a ``_slots`` key): what QGIS made of a restore -> what was restored.
#: A layout or style read back from XML is not always written out the same again (measured:
#: a legend's defaults, the last digits of a map extent), and that is not somebody's change.
_ECHOES: dict[tuple[Any, ...], dict[Any, Any]] = {}
#: Echoes kept per piece (oldest dropped first).
_MAX_ECHOES = 16


def _canon(key: tuple[Any, ...], value: Any) -> Any:
    """``value``, or what it is an echo of."""
    echoes = _ECHOES.get(key)
    return echoes.get(value, value) if echoes else value


def _note_echoes(changes: list[Change], project: Any) -> None:
    """After a revert: remember how the restored pieces read now, if not as they were."""
    now = capture(project)
    for change in changes:
        if change.problem or change.kind == "layer_removed":
            continue
        for key, _label, before, _after in _slots(change):
            actual = _slot_now(now, key)
            if actual is _GONE or actual is None or _canon(key, actual) == _canon(key, before):
                continue
            echoes = _ECHOES.setdefault(key, {})
            echoes[actual] = _canon(key, before)
            for stale in list(echoes)[:-_MAX_ECHOES]:
                del echoes[stale]


def state_conflicts(steps: list[list[Change]]) -> list[str]:
    """Styles, layer settings, layouts, bookmarks... that are not as the changes left them.

    A revert puts back what was there before a call. If somebody changed the same thing again
    afterwards (the user in QGIS, for one), that would silently discard their work, so it is a
    conflict, like a feature edited since. ``steps`` are the entries' changes in revert order
    (newest entry first): an older entry is compared with what the newer ones will put back.
    """
    from qgis.core import QgsProject

    now = capture(QgsProject.instance())
    expected: dict[tuple[Any, ...], Any] = {}
    out: list[str] = []
    for changes in steps:
        refielded = _refielded([c.before for c in changes if c.kind == "data"])
        for change in changes[::-1]:
            if change.problem:
                continue
            if change.kind == "layer_removed":  # it will be back as it was, for older entries
                state = change.before
                for part in (*_STYLE_PARTS, *LayerState.META):
                    expected["layer", state.id, part] = _layer_part(state, part)
                continue
            for key, label, before, after in _slots(change):
                current = expected[key] if key in expected else _slot_now(now, key)
                expected[key] = before
                if key[-1] == "field_style" and change.layer_id in refielded:
                    continue  # follows the fields: the data check covers those
                if current is _GONE:
                    out.append(f"{label}: the layer is no longer in the project")
                elif _canon(key, current) not in (_canon(key, after), _canon(key, before)):
                    out.append(f"{label} was changed after this call")
    return out


def _slots(change: Change) -> list[tuple[tuple[Any, ...], str, Any, Any]]:
    """What a change set, piece by piece: (key, label, value before, value after)."""
    before, after = change.before, change.after
    if change.kind in _ITEM_KINDS:
        return [((change.kind, key), _item_label(change.kind, key, before[key] or after[key]),
                 before[key], after[key]) for key in before]  # fmt: skip
    if change.kind == "settings":
        labels = ("project CRS", "project ellipsoid", "project title")
        return [(("settings", i), label, before[i], after[i])
                for i, label in enumerate(labels) if before[i] != after[i]]  # fmt: skip
    if change.kind == "style":
        names = {"style": "style", "field_style": "field settings"}
        return [(("layer", after.id, part), f"{names[part]} of {after.name}",
                 _layer_part(before, part), _layer_part(after, part))
                for part in change.what]  # fmt: skip
    if change.kind == "layer":  # the order is relative to other layers: not compared
        return [(("layer", after.id, part), f"{part} of {after.name}",
                 _layer_part(before, part), _layer_part(after, part))
                for part in change.what if part != "order"]  # fmt: skip
    return []


def _layer_part(state: LayerState, part: str) -> Any:
    if part == "style":
        return state.style, state.current_style
    if part == "field_style":
        return state.field_style
    return dict(zip(LayerState.META, state.meta(), strict=True))[part]


def _slot_now(state: ProjectState, key: tuple[Any, ...]) -> Any:
    if key[0] == "settings":
        return state.settings[key[1]]
    if key[0] == "layer":
        layer = state.layers.get(key[1])
        return _GONE if layer is None else _layer_part(layer, key[2])
    return getattr(state, key[0]).get(key[1])


def _item_label(kind: str, key: str, value: Any) -> str:
    if kind == "bookmarks":  # kept by id; people know the name
        from qgis.PyQt.QtXml import QDomDocument

        doc = QDomDocument()
        doc.setContent(value)
        return f"bookmark '{doc.documentElement().attribute('name')}'"
    return f"{'layout' if kind == 'layouts' else 'map theme'} '{key}'"


def apply_revert(changes: list[Change], *, fids: FidMap) -> list[str]:
    """Undo ``changes`` (newest first). Returns what could not be undone."""
    from qgis.core import QgsProject

    project = QgsProject.instance()
    problems: list[str] = []
    removed_now = {c.layer_id for c in changes if c.kind == "layer_added"}
    # Removed layers come back first: data edits, joins, themes and layouts refer to them.
    order = {"layer_removed": 0, "data": 1, "layouts": 2, "bookmarks": 2, "themes": 2,
             "style": 3, "layer": 3, "layer_added": 4, "settings": 5, "project": 6,
             "file_deleted": 6}  # fmt: skip
    #: Joins of the layers restored so far, made once all removed layers are back.
    joins: list[tuple[Change, LayerState]] = []

    def rejoin() -> None:
        while joins:
            restored, state = joins.pop(0)
            try:
                _restore_joins(project, state)
            except _RevertError as exc:
                problems.append(f"{restored.text}: {exc}")

    newest_first = changes[::-1]  # within each kind, undo the newest first (sort is stable)
    for change in sorted(newest_first, key=lambda c: order[c.kind]):
        if change.kind != "layer_removed":
            rejoin()
        if change.problem:
            problems.append(f"{change.text}: {change.problem}")
            continue
        try:
            if change.kind == "data" and change.layer_id not in removed_now:
                _revert_data(project, change.before, fids)
            elif change.kind == "style":
                _restore_style(project.mapLayer(change.layer_id), change.before, change.what)
            elif change.kind == "layer":
                _restore_meta(project, change.before, change.what)
            elif change.kind == "layer_removed":
                joins.append((change, _restore_layer(project, change, fids)))
            elif change.kind == "layer_added":
                _remove_layer(project, change.layer_id)
            elif change.kind in _ITEM_KINDS:
                _restore_items(project, change.kind, change.before)
            elif change.kind == "settings":
                _restore_settings(project, change.before, change.after)
        except _RevertError as exc:
            problems.append(f"{change.text}: {exc}")
        except Exception as exc:  # keep undoing the rest
            log.exception("revert of %s failed", change.text)
            problems.append(f"{change.text}: {type(exc).__name__}: {exc}")
    rejoin()
    _note_echoes(changes, project)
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
        return fids(data.layer_id, fid, data.epoch)

    if not fids.known(data.layer_id, data.epoch):
        raise _RevertError(_IDS_LOST)
    #: Field names as this save left them -> as they are once the renames are undone.
    renamed = {new: old for old, new in data.fields_renamed}
    old_ids: list[int] = []
    new_ids: list[int] = []

    def added(_layer_id: str, features: Any) -> None:
        new_ids.extend(f.id() for f in features)

    if layer is not None:
        layer.committedFeaturesAdded.connect(added)
    try:
        with _editing(layer):
            _revert_fields(layer, data)
            for definition, values in data.fields_deleted:
                index = layer.fields().indexFromName(definition.name())
                for fid, value in (values or {}).items():
                    layer.changeAttributeValue(now(fid), index, value)
            if data.added:
                layer.deleteFeatures([now(f) for f in data.added])
            for fid, row in data.attrs.items():
                for name, (old, _new) in row.items():
                    index = layer.fields().indexFromName(renamed.get(name, name))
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
        moved = {fids.track(data.layer_id, o, data.epoch): n
                 for o, n in zip(old_ids, new_ids, strict=True)}  # fmt: skip
        fids.record(data.layer_id, {o: n for o, n in moved.items() if o != n})


def _revert_fields(layer: Any, data: DataChange) -> None:
    """Inside an edit session: drop added fields, undo renames, add deleted fields back."""
    for name in data.fields_added:
        index = layer.fields().indexFromName(name)
        if index >= 0:
            layer.deleteAttribute(index)
    for old_name, new_name in data.fields_renamed:
        index = layer.fields().indexFromName(new_name)
        if index < 0:
            raise _RevertError(f"field {new_name} was renamed or removed since")
        if not layer.renameAttribute(index, old_name):
            raise _RevertError(f"field {new_name} could not be renamed to {old_name}")
    for definition, _values in data.fields_deleted:
        if layer.fields().indexFromName(definition.name()) < 0:
            layer.addAttribute(definition)
    layer.updateFields()


def _restore_style(layer: Any, state: LayerState, what: tuple[str, ...] = _STYLE_PARTS) -> None:
    """Put back the parts of a layer's style named in ``what`` (see ``_STYLE_PARTS``)."""
    from qgis.PyQt.QtXml import QDomDocument

    if layer is None:
        raise _RevertError("the layer is no longer in the project")
    manager = layer.styleManager()
    names = manager.styles() if manager is not None and "style" in what else []
    if state.current_style in names and manager.currentStyle() != state.current_style:
        # Back to the saved style that was in use, so that the one in use now (a theme's
        # pinned style, after themes.apply) is not overwritten below.
        manager.setCurrentStyle(state.current_style)
    for part, categories in zip(_STYLE_PARTS, _style_categories(), strict=True):
        if part not in what:
            continue
        doc = QDomDocument()
        doc.setContent(getattr(state, part))
        ok, message = layer.importNamedStyle(doc, categories)
        if not ok:
            raise _RevertError(f"the old style could not be applied: {message}")
    layer.triggerRepaint()
    layer.emitStyleChanged()


def _restore_meta(
    project: Any, state: LayerState, what: tuple[str, ...] = (*LayerState.META, "order")
) -> None:
    """Put back the layer settings named in ``what`` (LayerState.META labels, or "order")."""
    from qgis.core import QgsCoordinateReferenceSystem

    layer = project.mapLayer(state.id)
    if layer is None:
        raise _RevertError("the layer is no longer in the project")
    if "name" in what:
        layer.setName(state.name)
    if "CRS" in what and layer.crs().toWkt() != state.crs:
        layer.setCrs(QgsCoordinateReferenceSystem.fromWkt(state.crs))
    can_filter = state.subset is not None and hasattr(layer, "setSubsetString")
    changed = "filter" in what and can_filter and layer.subsetString() != state.subset
    if changed and not layer.setSubsetString(state.subset):
        raise _RevertError("the old filter could not be set")
    if "joins" in what:
        _restore_joins(project, state)
    _place(project, state, move="group" in what or "order" in what, show="visibility" in what)


def _restore_joins(project: Any, state: LayerState) -> None:
    from qgis.core import QgsVectorLayerJoinInfo

    layer = project.mapLayer(state.id)
    if layer is None or not hasattr(layer, "vectorJoins"):
        return
    current = tuple(_join_key(j) for j in layer.vectorJoins())
    if current != state.joins:
        for join in list(layer.vectorJoins()):
            layer.removeJoin(join.joinLayerId())
        for join in state.join_infos:
            joined = project.mapLayer(join.joinLayerId())
            if joined is None:
                raise _RevertError("a joined layer is no longer in the project")
            info = QgsVectorLayerJoinInfo(join)
            info.setJoinLayer(joined)  # the kept copy may point at a layer since deleted
            layer.addJoin(info)


def _place(project: Any, state: LayerState, *, move: bool = True, show: bool = True) -> None:
    root = project.layerTreeRoot()
    node = root.findLayer(state.id)
    if node is None:
        return
    parent = root
    for name in state.parent if move else ():
        group = parent.findGroup(name)
        parent = group if group is not None else parent.addGroup(name)
    current = node.parent()
    if move and (current is not parent or current.children().index(node) != state.index):
        clone = node.clone()
        index = min(max(state.index, 0), len(parent.children()))
        parent.insertChildNode(index, clone)
        current.removeChildNode(node)
        node = clone
    if show:
        node.setItemVisibilityChecked(state.visible)


def _restore_layer(project: Any, change: Change, fids: FidMap) -> LayerState:
    """Bring a removed layer back; returns its state, for the joins (made by the caller)."""
    from qgis.core import QgsMapLayerFactory

    state: LayerState = change.before
    renumbered: dict[int, int] | None = {}
    if state.provider == "memory":
        if change.clone is None:
            raise _RevertError("no copy of the memory layer was kept")
        from qgis.core import QgsFeatureRequest

        # The kept copy stays for later reverts. Each copy numbers the features again.
        layer = change.clone.materialize(QgsFeatureRequest())
        copied = _copied_fids(change.clone, layer)
        if change.clone_fids is None or copied is None:
            renumbered = None
        else:  # ids as older entries know them now -> ids in the restored layer
            renumbered = {fids(state.id, old, change.epoch): copied[kept]
                          for old, kept in change.clone_fids.items()}  # fmt: skip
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
    if renumbered is None:
        fids.lose(state.id)
    elif state.provider == "memory":  # even if no id moved: ids of deleted features are free
        fids.record(state.id, renumbered, total=True)
    _restore_style(layer, state)
    restored = LayerState(**{**state.__dict__, "id": layer.id()})
    _restore_meta(project, restored, tuple(k for k in LayerState.META if k != "joins"))
    return restored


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


def _restore_items(project: Any, kind: str, items: dict[str, Any]) -> None:
    """Put back the layouts, bookmarks or map themes in ``items`` (None: it did not exist)."""
    for key, value in items.items():
        if kind == "bookmarks":
            _set_bookmark(project.bookmarkManager(), key, value)
        elif kind == "layouts":
            _set_layout(project, key, value)
        else:
            _set_theme(project, key, value)


def _set_bookmark(manager: Any, bookmark_id: str, xml: str | None) -> None:
    from qgis.core import QgsBookmark
    from qgis.PyQt.QtXml import QDomDocument

    if any(b.id() == bookmark_id for b in manager.bookmarks()):
        manager.removeBookmark(bookmark_id)
    if xml is None:
        return
    doc = QDomDocument()
    doc.setContent(xml)
    added = manager.addBookmark(QgsBookmark.fromXml(doc.documentElement(), doc))
    if isinstance(added, tuple) and not added[1]:
        raise _RevertError("the bookmark could not be added back")


def _set_layout(project: Any, name: str, xml: str | None) -> None:
    from qgis.core import QgsPrintLayout, QgsReadWriteContext, QgsReport
    from qgis.PyQt.QtXml import QDomDocument

    manager = project.layoutManager()
    existing = manager.layoutByName(name)
    if existing is not None:
        manager.removeLayout(existing)
    if xml is None:
        return
    doc = QDomDocument()
    doc.setContent(xml)
    element = doc.documentElement()
    layout = QgsReport(project) if element.tagName() == "Report" else QgsPrintLayout(project)
    context = QgsReadWriteContext()
    context.setPathResolver(project.pathResolver())
    if not layout.readLayoutXml(element, doc, context) or not manager.addLayout(layout):
        raise _RevertError(f"layout '{name}' could not be read back")


def _set_theme(project: Any, name: str, value: tuple[str | None, Any] | None) -> None:
    """Put back one map theme and the layer styles pinned for it."""
    from qgis.core import QgsMapLayerStyle, QgsMapThemeCollection
    from qgis.PyQt.QtXml import QDomDocument

    themes = project.mapThemeCollection()
    xml, pins = value if value is not None else (None, ())
    if xml is None:
        if themes.hasMapTheme(name):
            themes.removeMapTheme(name)
    else:
        doc = QDomDocument()
        doc.setContent(xml)
        loaded = QgsMapThemeCollection(project)  # the only reader of a theme's XML
        loaded.readXml(doc)
        if not loaded.hasMapTheme(name):
            raise _RevertError(f"map theme '{name}' could not be read back")
        if themes.hasMapTheme(name):
            themes.update(name, loaded.mapThemeState(name))
        else:
            themes.insert(name, loaded.mapThemeState(name))
    style = THEME_PIN_PREFIX + name
    wanted = dict(pins)
    for layer_id, layer in project.mapLayers().items():
        manager = layer.styleManager()
        has = manager is not None and style in manager.styles()
        pinned = wanted.get(layer_id)
        if (not has and pinned is None) or (has and manager.style(style).xmlData() == pinned):
            continue
        current = has and manager.currentStyle() == style
        if current:  # the style in use cannot be removed: step off it, and back afterwards
            manager.setCurrentStyle(next((s for s in manager.styles() if s != style), style))
        if has:
            manager.removeStyle(style)
        if pinned is not None and manager is not None:
            manager.addStyle(style, QgsMapLayerStyle(pinned))
            if current:
                manager.setCurrentStyle(style)


def _restore_settings(
    project: Any, settings: tuple[str, str, str], after: tuple[str, str, str] | None = None
) -> None:
    """Put back the project settings that differ from ``after`` (all of them if None)."""
    from qgis.core import QgsCoordinateReferenceSystem

    crs, ellipsoid, title = (
        value if after is None or value != after[i] else None for i, value in enumerate(settings)
    )
    if crs is not None and project.crs().toWkt() != crs:
        project.setCrs(QgsCoordinateReferenceSystem.fromWkt(crs))
    if ellipsoid is not None:
        project.setEllipsoid(ellipsoid)
    if title is not None:
        project.setTitle(title)


def _same_geometry(a: Any, b: Any) -> bool:
    """Geometry equality that counts two missing geometries as equal (QGIS does not)."""
    if a.isNull() or b.isNull():
        return bool(a.isNull() and b.isNull())
    return geometry_equals(a, b)


# --------------------------------------------------------------------------- module state

JOURNAL = Journal()
waiting.observe(JOURNAL)


def middleware(
    spec: ToolSpec, arguments: dict[str, Any], call: Callable[[], dict[str, Any]]
) -> dict[str, Any]:
    """Registry middleware: run every non-read-only call inside the journal."""
    return JOURNAL.run(spec, arguments, call)


def note_file(path: Any, *, existed: bool) -> None:
    """Record a file the current call writes (called by every writer)."""
    JOURNAL.note_file(str(path), existed=existed)


__all__ = [
    "JOURNAL",
    "Journal",
    "capture",
    "diff",
    "middleware",
    "note_file",
    "remember_plan",
    "take_plan",
]
