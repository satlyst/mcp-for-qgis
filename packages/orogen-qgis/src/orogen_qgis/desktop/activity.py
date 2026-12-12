# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""What the user does in QGIS between agent calls.

An agent that works beside a person must notice when the person changes things: a new layer, a
different selection, edits, another map view. :class:`UserActivity` listens to QGIS signals
while no agent call runs, and coalesces them into short notes, one per subject, keeping the
latest state ("selected 12 features in 'parcels'", not twelve selection events). The server
attaches the notes to the agent's next result and clears them.

Edits are only marked when they happen and counted when the notes are read: QGIS reports every
changed value, and counting the edit buffer each time made a field calculation over thousands
of features take minutes.
"""

from __future__ import annotations

import contextlib
import time
from collections import OrderedDict, deque
from typing import Any

#: Most distinct notes kept between two agent calls.
MAX_NOTES = 25


class UserActivity:
    """Follows the user's changes to the project, selection, edits and map view.

    Args:
        iface: The QGIS interface.
    """

    def __init__(self, iface: Any) -> None:
        self.iface = iface
        #: Set by the server while an agent call runs: the agent's own changes are not notes.
        self.agent_running = False
        self._notes: OrderedDict[str, str] = OrderedDict()
        self.history: deque[tuple[float, str]] = deque(maxlen=50)
        self._last_key = ""
        self._connections: list[tuple[Any, Any, Any]] = []
        self._layer_connections: dict[str, list[tuple[Any, Any]]] = {}
        #: Layers the user edited since the notes were last read: id -> (layer, time).
        self._edited: dict[str, tuple[Any, float]] = {}

    # ------------------------------------------------------------------ notes

    def note(self, key: str, text: str) -> None:
        """Record (or replace) the note for ``key`` unless the agent is running."""
        if self.agent_running:
            return
        self._record(key, text, time.time())

    def _record(self, key: str, text: str, when: float) -> None:
        self._notes.pop(key, None)
        self._notes[key] = text
        while len(self._notes) > MAX_NOTES:
            self._notes.popitem(last=False)
        if self.history and key == self._last_key:
            self.history.pop()  # the same subject again (panning): keep only the latest
        self.history.append((when, text))
        self._last_key = key

    def take(self) -> list[str]:
        """The notes since the last call (oldest first); clears them."""
        self._count_edits()
        notes = list(self._notes.values())
        self._notes.clear()
        return notes

    def pending(self) -> list[str]:
        """The notes since the last call, without clearing them."""
        self._count_edits()
        return list(self._notes.values())

    def _count_edits(self, only: str | None = None) -> None:
        """Turn the layers marked as edited into notes (all of them, or the layer ``only``)."""
        for layer_id in [only] if only is not None else list(self._edited):
            entry = self._edited.pop(layer_id, None)
            if entry is None:
                continue
            layer, when = entry
            with contextlib.suppress(RuntimeError):  # the layer was deleted meanwhile
                buffer = layer.editBuffer()
                if buffer is None:
                    continue
                added = len(buffer.addedFeatures())
                changed = len(buffer.changedAttributeValues()) + len(buffer.changedGeometries())
                deleted = len(buffer.deletedFeatureIds())
                self._record(f"edit:{layer_id}", f"has unsaved edits in '{layer.name()}' "
                             f"({added} added, {changed} changed, {deleted} deleted)",
                             when)  # fmt: skip

    # ------------------------------------------------------------------ signals

    def start(self) -> None:
        """Connect to the project, canvas and every layer."""
        from qgis.core import QgsProject

        project = QgsProject.instance()
        canvas = self.iface.mapCanvas()
        self._connect(project.layersAdded, self._layers_added)
        self._connect(project.layersWillBeRemoved, self._layers_removed)
        self._connect(
            project.readProject,
            lambda *_: self.note(
                "project", f"opened the project '{project.fileName() or project.title()}'"
            ),
        )
        self._connect(project.cleared, lambda: self.note("project", "started a new project"))
        self._connect(canvas.extentsChanged, self._view_changed)
        self._connect(self.iface.currentLayerChanged, self._active_changed)
        for layer in project.mapLayers().values():
            self._watch(layer)

    def stop(self) -> None:
        """Disconnect everything (plugin unload)."""
        for signal, slot, _owner in self._connections:
            with contextlib.suppress(TypeError, RuntimeError):
                signal.disconnect(slot)
        self._connections.clear()
        for layer_id in list(self._layer_connections):
            self._unwatch(layer_id)

    def _connect(self, signal: Any, slot: Any, owner: Any = None) -> None:
        signal.connect(slot)
        self._connections.append((signal, slot, owner))

    def _watch(self, layer: Any) -> None:
        from qgis.core import QgsVectorLayer

        if not isinstance(layer, QgsVectorLayer) or layer.id() in self._layer_connections:
            return
        layer_id, name = layer.id(), layer.name

        def selected(*_: Any) -> None:
            count = layer.selectedFeatureCount()
            self.note(f"selection:{layer_id}", f"selected {count} feature(s) in '{name()}'"
                      if count else f"cleared the selection in '{name()}'")  # fmt: skip

        def editing(*_: Any) -> None:
            self.note(f"edit:{layer_id}", f"started editing '{name()}'")

        def edited(*_: Any) -> None:
            # Runs for every changed value: only mark the layer (see the module docstring).
            if not self.agent_running:
                self._edited[layer_id] = (layer, time.time())

        def saved(*_: Any) -> None:
            self._edited.pop(layer_id, None)  # nothing unsaved is left to count
            self.note(f"edit:{layer_id}", f"saved edits to '{name()}'")

        def rolled(*_: Any) -> None:
            self._edited.pop(layer_id, None)
            self.note(f"edit:{layer_id}", f"discarded edits in '{name()}'")

        def styled(*_: Any) -> None:
            self.note(f"style:{layer_id}", f"changed the style of '{name()}'")

        def renamed(*_: Any) -> None:
            self.note(f"name:{layer_id}", f"renamed a layer to '{name()}'")

        pairs = [
            (layer.selectionChanged, selected), (layer.editingStarted, editing),
            (layer.layerModified, edited), (layer.afterCommitChanges, saved),
            (layer.afterRollBack, rolled), (layer.rendererChanged, styled),
            (layer.nameChanged, renamed),
        ]  # fmt: skip
        for signal, slot in pairs:
            signal.connect(slot)
        self._layer_connections[layer_id] = pairs

    def _unwatch(self, layer_id: str) -> None:
        self._count_edits(layer_id)  # while the layer can still be asked
        for signal, slot in self._layer_connections.pop(layer_id, []):
            with contextlib.suppress(TypeError, RuntimeError):
                signal.disconnect(slot)

    def _layers_added(self, layers: list[Any]) -> None:
        for layer in layers:
            self._watch(layer)
        names = ", ".join(f"'{lyr.name()}'" for lyr in layers[:5])
        more = f" and {len(layers) - 5} more" if len(layers) > 5 else ""
        self.note(f"added:{','.join(lyr.id() for lyr in layers)}", f"added {names}{more}")

    def _layers_removed(self, layer_ids: list[str]) -> None:
        from qgis.core import QgsProject

        project = QgsProject.instance()
        names = [project.mapLayer(i).name() for i in layer_ids if project.mapLayer(i)]
        for layer_id in layer_ids:
            self._unwatch(layer_id)
        if names:
            self.note(f"removed:{','.join(layer_ids)}",
                      "removed " + ", ".join(f"'{n}'" for n in names[:5]))  # fmt: skip

    def _view_changed(self) -> None:
        canvas = self.iface.mapCanvas()
        extent = canvas.extent()
        if extent.isNull() or extent.isEmpty():
            return  # QGIS resetting the view while a project loads
        crs = canvas.mapSettings().destinationCrs().authid()
        self.note("view", f"moved the map to {extent.toString(2)} ({crs}, 1:{canvas.scale():,.0f})")

    def _active_changed(self, layer: Any) -> None:
        if layer is not None:
            self.note("active", f"made '{layer.name()}' the active layer")


__all__ = ["MAX_NOTES", "UserActivity"]
