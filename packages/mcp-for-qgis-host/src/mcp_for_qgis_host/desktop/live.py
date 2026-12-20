# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Tools that work on the QGIS window the user is looking at (QGIS Desktop only).

Headless tools work on the project. These work on the *workspace*: what the map shows, what
is selected, which layer is active, what QGIS printed, and the message bar. They let an agent
work beside a person: look at the same map, point at features, move the view, and say what it
is doing where the person is looking.

Design notes (see ADR-0027):

- ``workspace.context`` is the one call that tells the agent where the user is: project, layer
  tree with visibility, selection and edit state, the active layer and the map view.
- ``canvas.view`` returns a real image block with the true extent, scale and a coordinate grid,
  so the agent can relate what it sees to map coordinates. QGIS widens a requested extent to the
  canvas shape; every tool reports the extent actually shown.
- Presentation tools (view, highlight, notify, opening windows) change no data and are marked
  read-only, so they work in read-only mode. Selecting features is not read-only: Processing
  can run on "selected features only".
"""

from __future__ import annotations

import contextlib
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_host.describe import CrsInfo, Extent, crs_info, extent_of, layer_kind
from mcp_for_qgis_host.toolsets.layers import resolve_layer
from mcp_for_qgis_host.toolsets.project import parse_crs
from mcp_for_qgis_protocol import Image, Severity, ToolError, ToolResult, Toolset, tool

#: Longest side of an image sent to the model.
MODEL_SIDE = 1568
#: Most messages kept from the QGIS message log.
LOG_SIZE = 2000
#: Most features one highlight or selection listing returns.
MAX_LIST = 500

_LEVELS = ("info", "warning", "critical", "success", "none")


def _level_name(level: Any) -> str:
    try:
        index = int(level)
    except TypeError:
        index = int(getattr(level, "value", 0))
    return _LEVELS[index] if 0 <= index < len(_LEVELS) else str(level)


class MessageLog:
    """The QGIS message log since the plugin started (a ring buffer)."""

    def __init__(self) -> None:
        self.entries: deque[tuple[float, str, str, str]] = deque(maxlen=LOG_SIZE)
        self._connected = False

    def start(self) -> None:
        """Start collecting messages."""
        from qgis.core import QgsApplication

        if not self._connected:
            QgsApplication.messageLog().messageReceived.connect(self._received)
            self._connected = True

    def stop(self) -> None:
        """Stop collecting messages."""
        from qgis.core import QgsApplication

        if self._connected:
            with contextlib.suppress(TypeError, RuntimeError):
                QgsApplication.messageLog().messageReceived.disconnect(self._received)
            self._connected = False

    def _received(self, message: str, tag: str, level: Any) -> None:
        self.entries.append((time.time(), tag or "", _level_name(level), str(message)))


class LiveState:
    """What the live toolsets share: the interface, the message log and the highlights."""

    def __init__(self, iface: Any, activity: Any = None) -> None:
        self.iface = iface
        self.activity = activity
        self.log = MessageLog()
        self.highlights: list[Any] = []
        self._watching_layers = False
        self.instance = ""
        #: True once the client that made the running call has disconnected: a tool waiting
        #: for the user (ask.on_map) then gives up instead of keeping the request on screen.
        self.abandoned: Callable[[], bool] = lambda: False

    def canvas(self) -> Any:
        """The main map canvas."""
        return self.iface.mapCanvas()

    def clear_highlights(self) -> int:
        """Remove every highlight; returns how many there were."""
        count = 0
        for item in self.highlights:
            count += _remove_item(item)
        self.highlights.clear()
        self.canvas().refresh()
        return count

    def add_highlights(self, items: list[Any], layer: Any = None) -> None:
        """Keep ``items`` as active highlights; those of a ``layer`` go when the layer does."""
        from qgis.core import QgsProject

        if layer is not None:
            for item in items:
                item.mcp_for_qgis_layer = layer.id()
            if not self._watching_layers:
                QgsProject.instance().layersWillBeRemoved.connect(self._layers_removed)
                self._watching_layers = True
        self.highlights.extend(items)

    def _layers_removed(self, layer_ids: list[str]) -> None:
        """Drop the highlights of removed layers: they would point at nothing, for good."""
        gone = [i for i in self.highlights if getattr(i, "mcp_for_qgis_layer", None) in layer_ids]
        for item in gone:
            self.highlights.remove(item)
            _remove_item(item)

    def stop(self) -> None:
        """Stop the log and remove highlights (plugin unload)."""
        from qgis.core import QgsProject

        self.log.stop()
        if self._watching_layers:
            with contextlib.suppress(TypeError, RuntimeError):
                QgsProject.instance().layersWillBeRemoved.disconnect(self._layers_removed)
            self._watching_layers = False
        self.clear_highlights()


def _remove_item(item: Any) -> int:
    """Take a highlight off the canvas; 1 if it was still there."""
    try:
        item.hide()
        scene = item.scene()
        if scene is not None:
            scene.removeItem(item)
    except RuntimeError:  # already deleted with the canvas
        return 0
    return 1


# =========================================================================== data


@dataclass
class LayerState:
    """A layer as the user sees it in the layer tree."""

    id: str
    name: str
    kind: str
    visible: bool
    group: str | None
    crs: str
    valid: bool
    features: int | None = None
    selected: int | None = None
    editing: bool = False
    unsaved_edits: bool = False


@dataclass
class CanvasState:
    """The main map view.

    Args:
        extent: Area shown (QGIS fits it to the canvas shape).
        crs: Map CRS.
        scale: Scale denominator (1:scale).
        rotation: Map rotation in degrees.
        size: Canvas size in pixels.
        shown: False while QGIS shows its welcome page or the map is hidden.
        map_tool: The tool the user has active (pan, identify, ...).
    """

    extent: Extent | None
    crs: str
    scale: float
    rotation: float
    size: list[int]
    shown: bool
    map_tool: str | None


@dataclass
class WorkspaceContext:
    """Where the user is in QGIS.

    Args:
        instance: Name of this QGIS instance (several can run).
        qgis_version: QGIS version.
        project_file: Project file ("" for a new, unsaved project).
        project_title: Project title.
        project_modified: True if the project has unsaved changes.
        project_crs: Project CRS.
        active_layer: Layer selected in the layer panel (the one QGIS tools act on).
        layers: Every layer, top of the layer tree first.
        canvas: The map view.
        selection: Selected feature counts by layer name.
        layouts: Print layouts in the project.
        recent_user_activity: What the user did lately (newest last).
        recent_problems: Recent warnings and errors in the QGIS message log.
    """

    instance: str
    qgis_version: str
    project_file: str
    project_title: str
    project_modified: bool
    project_crs: str
    active_layer: str | None
    layers: list[LayerState]
    canvas: CanvasState
    selection: dict[str, int]
    layouts: list[str]
    recent_user_activity: list[str] = field(default_factory=list)
    recent_problems: list[str] = field(default_factory=list)


@dataclass
class LogEntry:
    """A message from the QGIS message log."""

    seconds_ago: float
    tag: str
    level: str
    message: str


@dataclass
class LogEntries:
    """Messages from the QGIS message log (oldest first)."""

    entries: list[LogEntry]
    total: int
    since_plugin_start: bool = True


@dataclass
class Shown:
    """A window opened or a message shown in QGIS."""

    shown: str
    detail: str = ""


@dataclass
class Screenshot:
    """A picture of a QGIS window."""

    window: str
    title: str
    size: list[int]
    image_sent: list[int]


@dataclass
class PixelGeometry:
    """How pixels of the sent image relate to map coordinates (no rotation).

    ``map_x = top_left_x + px * map_units_per_pixel``,
    ``map_y = top_left_y - py * map_units_per_pixel``.
    """

    top_left_x: float
    top_left_y: float
    map_units_per_pixel: float


@dataclass
class CanvasView:
    """The map as the user sees it.

    Args:
        source: ``screen`` (a capture of the canvas, with highlights and decorations) or
            ``render`` (drawn from the canvas settings, when the canvas is hidden or small).
        extent: Area shown.
        crs: Map CRS.
        scale: Scale denominator.
        rotation: Map rotation in degrees.
        layers: Visible layers, top first.
        canvas_shown: False while QGIS shows its welcome page.
        grid_interval: Spacing of the labelled coordinate grid drawn on the image (map units).
        pixels: Pixel to map conversion for the sent image (absent when rotated).
        image_sent: Size of the image sent.
        highlights: Number of active highlights.
    """

    source: str
    extent: Extent | None
    crs: CrsInfo
    scale: float
    rotation: float
    layers: list[str]
    canvas_shown: bool
    grid_interval: float | None
    pixels: PixelGeometry | None
    image_sent: list[int]
    highlights: int


@dataclass
class ViewChange:
    """The map view after a change.

    Args:
        extent: Area now shown (wider than asked when the shapes differ).
        crs: Map CRS.
        scale: Scale denominator.
        rotation: Map rotation.
        canvas_shown: False while QGIS shows its welcome page.
    """

    extent: Extent | None
    crs: str
    scale: float
    rotation: float
    canvas_shown: bool


@dataclass
class Highlighted:
    """Features or geometries highlighted on the map."""

    count: int
    extent: Extent | None
    seconds: float
    total_highlights: int


@dataclass
class LayerSelection:
    """The selection in one layer."""

    layer: str
    layer_id: str
    count: int
    fids: list[int] = field(default_factory=list)
    extent: Extent | None = None
    attributes: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False


@dataclass
class Selections:
    """Selected features by layer."""

    layers: list[LayerSelection]
    total: int


# =========================================================================== workspace


class WorkspaceToolset(Toolset):
    """The QGIS window: context, message bar, message log, windows, screenshots."""

    name = "workspace"
    description = (
        "QGIS Desktop live: where the user is (project, layer tree, selection, map view), the "
        "message bar, the QGIS message log, opening attribute tables and layouts, screenshots."
    )

    def __init__(self, state: LiveState) -> None:
        self.state = state

    @tool(read_only=True)
    def context(self) -> WorkspaceContext:
        """Where the user is in QGIS: start here, and call again when the user mentions a change.

        Returns the project, every layer in layer-tree order with visibility, selection and
        unsaved edits, the active layer (the one the user means by "this layer"), the map view
        (extent, scale, CRS), print layouts, what the user did lately and recent QGIS errors.
        """
        from qgis.core import Qgis, QgsProject, QgsVectorLayer

        project = QgsProject.instance()
        iface = self.state.iface
        active = iface.activeLayer()
        layers: list[LayerState] = []
        selection: dict[str, int] = {}
        for node in project.layerTreeRoot().findLayers():
            layer = node.layer()
            if layer is None:
                continue
            parent = node.parent()
            group = parent.name() if parent is not None and parent.parent() is not None else None
            item = LayerState(
                id=layer.id(), name=layer.name(), kind=layer_kind(layer),
                visible=bool(node.isVisible()), group=group or None,
                crs=layer.crs().authid(), valid=layer.isValid(),
            )  # fmt: skip
            if isinstance(layer, QgsVectorLayer):
                count = layer.featureCount()
                item.features = int(count) if count >= 0 else None
                item.selected = layer.selectedFeatureCount()
                item.editing = layer.isEditable()
                item.unsaved_edits = layer.isModified()
                if item.selected:
                    selection[layer.name()] = item.selected
            layers.append(item)
        activity = self.state.activity
        history = list(activity.history)[-10:] if activity is not None else []
        now = time.time()
        problems = [f"[{tag or 'QGIS'}] {msg[:300]}" for t, tag, level, msg in
                    list(self.state.log.entries)[-200:]
                    if level in ("warning", "critical") and now - t < 900][-8:]  # fmt: skip
        return WorkspaceContext(
            instance=self.state.instance,
            qgis_version=Qgis.version(),
            project_file=project.fileName(),
            project_title=project.title(),
            project_modified=bool(project.isDirty()),
            project_crs=project.crs().authid(),
            active_layer=active.name() if active is not None else None,
            layers=layers,
            canvas=_canvas_state(self.state.canvas()),
            selection=selection,
            layouts=[lay.name() for lay in project.layoutManager().layouts()],
            recent_user_activity=[f"{_ago(now - t)}: {text}" for t, text in history],
            recent_problems=problems,
        )

    @tool(read_only=True, idempotent=True)
    def set_active_layer(self, layer: str) -> Shown:
        """Make a layer the active one in the layer panel (QGIS tools act on it).

        Args:
            layer: Layer name or id.
        """
        target = resolve_layer(layer)
        self.state.iface.setActiveLayer(target)
        return Shown("active_layer", target.name())

    @tool(read_only=True)
    def notify(
        self,
        message: str,
        *,
        level: Literal["info", "success", "warning", "critical"] = "info",
        title: str = "AI",
        seconds: int = 6,
    ) -> Shown:
        """Show a message in the QGIS message bar, where the user is looking.

        Use it to say what you are about to do or what you found, briefly ("Highlighted 12
        parcels larger than 5 ha"). Not for questions: ask in the chat, or use ask_on_map.

        Args:
            message: The text (one or two sentences).
            level: Colour and icon of the message.
            title: Bold text before the message.
            seconds: How long it stays (0 = until the user closes it).
        """
        from qgis.core import Qgis

        if not message.strip():
            raise ToolError("message is empty.", code="invalid_arguments")
        levels = {"info": "Info", "success": "Success", "warning": "Warning",
                  "critical": "Critical"}  # fmt: skip
        qlevel = enum(Qgis, "MessageLevel", levels[level])
        self.state.iface.messageBar().pushMessage(
            title, message[:1000], qlevel, max(0, min(seconds, 600))
        )
        return Shown("message", message[:200])

    @tool(read_only=True)
    def message_log(
        self,
        *,
        tag: str | None = None,
        level: Literal["info", "warning", "critical"] = "info",
        seconds: float | None = None,
        limit: int = 50,
    ) -> LogEntries:
        """Read the QGIS message log (what QGIS, providers and plugins reported).

        Look here when a layer fails to load, a render is empty, or the user says "QGIS shows
        an error". Holds messages since the MCP for QGIS plugin started.

        Args:
            tag: Only this tab of the log (e.g. "Processing", "GDAL", "Python warning").
            level: Least severe level to include.
            seconds: Only messages from the last this many seconds.
            limit: Most messages returned (the newest).
        """
        order = {"info": 0, "success": 0, "none": 0, "warning": 1, "critical": 2}
        floor = order[level]
        now = time.time()
        found = [
            e for e in self.state.log.entries
            if order.get(e[2], 0) >= floor
            and (tag is None or e[1].lower() == tag.lower())
            and (seconds is None or now - e[0] <= seconds)
        ]  # fmt: skip
        shown = found[-max(1, min(limit, 500)) :]
        return LogEntries(
            [LogEntry(round(now - t, 1), tg, lv, msg[:2000]) for t, tg, lv, msg in shown],
            total=len(found),
        )

    @tool(read_only=True)
    def open_attribute_table(self, layer: str, *, filter: str | None = None) -> Shown:
        """Open a layer's attribute table for the user, optionally filtered.

        Args:
            layer: Layer name or id.
            filter: QGIS expression: show only matching features.
        """
        from mcp_for_qgis_host.exprs import prepare

        target = _vector(layer)
        if filter:
            prepare(filter, target, ToolResult(), what="filter")
        self.state.iface.showAttributeTable(target, filter or "")
        return Shown("attribute_table", target.name() + (f" where {filter}" if filter else ""))

    @tool(read_only=True)
    def open_layout(self, name: str) -> Shown:
        """Open a print layout in the layout designer for the user.

        Args:
            name: Layout name (see workspace_context).
        """
        from qgis.core import QgsProject

        layout = QgsProject.instance().layoutManager().layoutByName(name)
        if layout is None:
            names = [lay.name() for lay in QgsProject.instance().layoutManager().layouts()]
            raise ToolError(f"No layout named '{name}'.", code="not_found",
                            details={"layouts": names})  # fmt: skip
        self.state.iface.openLayoutDesigner(layout)
        return Shown("layout_designer", name)

    @tool(read_only=True)
    def screenshot(
        self, *, window: Literal["main", "active", "map"] = "main", max_side: int = MODEL_SIDE
    ) -> ToolResult[Screenshot]:
        """Take a picture of a QGIS window (only QGIS, never the rest of the screen).

        For the map itself use canvas_view (it reports coordinates). Use this to see a dialog
        the user is looking at, the layout designer, or the whole QGIS window.

        Args:
            window: ``main`` (the QGIS window), ``active`` (the window or dialog in front, such
                as a layout designer or a properties dialog), ``map`` (the map canvas widget).
            max_side: Longest side of the image sent (pixels, 256 to 1568).
        """
        from qgis.PyQt.QtWidgets import QApplication

        iface = self.state.iface
        if window == "map":
            widget = iface.mapCanvas()
        elif window == "active":
            widget = QApplication.activeModalWidget() or QApplication.activeWindow()
            if widget is None:
                widget = iface.mainWindow()
        else:
            widget = iface.mainWindow()
        if widget is None or not widget.isVisible():
            raise ToolError(f"The {window} window is not shown.", code="not_found")
        image = widget.grab().toImage()
        side = max(256, min(max_side, MODEL_SIDE))
        sent = _scaled(image, side)
        result: ToolResult[Screenshot] = ToolResult()
        result.images.append(Image(_png(sent), "image/png"))
        result.data = Screenshot(window, str(widget.windowTitle()),
                                 [image.width(), image.height()],
                                 [sent.width(), sent.height()])  # fmt: skip
        return result


# =========================================================================== canvas


class CanvasToolset(Toolset):
    """The main map view: look at it, move it, point at things on it."""

    name = "canvas"
    description = (
        "QGIS Desktop live: see the map the user sees (with a coordinate grid), move the view, "
        "and highlight features or geometries to point at them."
    )

    def __init__(self, state: LiveState) -> None:
        self.state = state

    @tool(read_only=True)
    def view(
        self,
        *,
        width: int = 1024,
        grid: bool = True,
        source: Literal["auto", "screen", "render"] = "auto",
        image_format: Literal["png", "jpeg"] = "png",
    ) -> ToolResult[CanvasView]:
        """See the map exactly as the user sees it now, with its true extent and scale.

        Use it to check what the user is looking at, or a result on the map. The image has a
        labelled coordinate grid (map CRS) so positions in it can be turned into coordinates;
        ``pixels`` gives the exact pixel-to-map conversion. To draw other layers or another
        area without moving the user's view, use map_render.

        Args:
            width: Width of a rendered image (render source) in pixels, 256 to 2048.
            grid: Draw a labelled coordinate grid on the image.
            source: ``screen`` captures the canvas (shows highlights, measurements and
                decorations); ``render`` draws it from the view settings; ``auto`` captures
                when the canvas is shown and large enough.
            image_format: png (sharp) or jpeg (smaller, for imagery).
        """
        from qgis.core import QgsMapSettings

        canvas = self.state.canvas()
        shown = _canvas_shown(canvas)
        result: ToolResult[CanvasView] = ToolResult()
        if source == "screen" and not shown:
            raise ToolError("The map canvas is not shown (QGIS shows its welcome page or the "
                            "map is hidden), so it cannot be captured.", code="canvas_hidden",
                            hint="Use source='render', or open a project first.")  # fmt: skip
        settings = QgsMapSettings(canvas.mapSettings())
        if not settings.layers():
            result.warn("no_visible_layers", "No layer is visible on the map.", Severity.INFO)
        big = canvas.width() >= 200 and canvas.height() >= 150
        use_screen = source == "screen" or (source == "auto" and shown and big)
        if use_screen:
            if not _wait_drawn(canvas, 30.0):
                result.warn("still_drawing", "The map was still drawing after 30 s; the image "
                            "may be incomplete.", Severity.WARNING)  # fmt: skip
            image = canvas.grab().toImage()
            if image.width() != canvas.width():  # HiDPI: back to logical pixels
                image = _resize(image, canvas.width(), canvas.height())
            # A capture keeps the screen's pixel ratio, and a painter multiplies by it: on a
            # 2x screen the grid would be drawn at twice its pixel positions.
            image.setDevicePixelRatio(1.0)
        else:
            if not shown:
                result.warn("canvas_hidden", "The map canvas is not shown in QGIS (welcome page "
                            "or hidden panel): this is a render of the current view settings.",
                            Severity.INFO)  # fmt: skip
            image = _render_view(settings, max(256, min(width, 2048)), self.state.highlights)
        geometry = _pixel_geometry(settings, image.width(), image.height())
        interval = _draw_grid(image, settings, geometry) if grid else None
        sent = _scaled(image, MODEL_SIDE)
        factor = sent.width() / image.width() if image.width() else 1.0
        pixels = None
        if geometry is not None:
            pixels = PixelGeometry(geometry.top_left_x, geometry.top_left_y,
                                   geometry.map_units_per_pixel / factor)  # fmt: skip
        data = _png(sent) if image_format == "png" else _jpeg(sent)
        result.images.append(Image(data, "image/png" if image_format == "png" else "image/jpeg"))
        result.data = CanvasView(
            source="screen" if use_screen else "render",
            extent=extent_of(settings.visibleExtent(), settings.destinationCrs()),
            crs=crs_info(settings.destinationCrs()),
            scale=round(canvas.scale(), 1),  # the user's scale, whatever size was rendered
            rotation=settings.rotation(),
            layers=[lyr.name() for lyr in settings.layers()],
            canvas_shown=shown,
            grid_interval=interval,
            pixels=pixels,
            image_sent=[sent.width(), sent.height()],
            highlights=len(self.state.highlights),
        )
        return result

    @tool(read_only=True, idempotent=True)
    def set_view(
        self,
        *,
        extent: dict[str, Any] | str | None = None,
        center: dict[str, Any] | None = None,
        scale: float | None = None,
        selection: str | None = None,
        rotation: float | None = None,
    ) -> ToolResult[ViewChange]:
        """Move the user's map view: to an extent, a layer, a bookmark, a point or a selection.

        QGIS fits the area to the canvas shape, so the extent shown is usually wider than
        asked; the result reports the real one.

        Args:
            extent: ``{"xmin","ymin","xmax","ymax","crs"?}``, or a layer or bookmark name.
            center: ``{"x", "y", "crs"?}``: centre the map here (keeps the scale unless
                ``scale`` is given).
            scale: Scale denominator (5000 for 1:5000), alone or with ``center``.
            selection: Zoom to the selected features of this layer.
            rotation: Map rotation in degrees (clockwise).
        """
        from qgis.core import QgsCoordinateTransform, QgsPointXY, QgsProject

        canvas = self.state.canvas()
        dest = canvas.mapSettings().destinationCrs()
        project = QgsProject.instance()
        targets = [n for n in (extent is not None, center is not None, selection is not None) if n]
        if len(targets) > 1:
            raise ToolError("Give one of extent, center or selection.", code="invalid_arguments")
        if not targets and scale is None and rotation is None:
            raise ToolError("Nothing to change: give extent, center, scale, selection or "
                            "rotation.", code="invalid_arguments")  # fmt: skip
        result: ToolResult[ViewChange] = ToolResult()
        # Check everything before anything moves: a refused call must leave the view alone.
        if scale is not None and not (scale > 0 and math.isfinite(scale)):
            raise ToolError("scale must be positive.", code="invalid_arguments")
        if rotation is not None and not math.isfinite(rotation):
            raise ToolError("rotation must be a number of degrees.", code="invalid_arguments")
        rect = point = layer = None
        if extent is not None:
            from mcp_for_qgis_host.toolsets.maps import _extent

            rect = _extent(extent, dest, [], project)
        elif center is not None:
            try:
                point = QgsPointXY(float(center["x"]), float(center["y"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise ToolError("center needs numeric x and y.", code="invalid_arguments") from exc
            if center.get("crs"):
                src = parse_crs(str(center["crs"]))
                point = QgsCoordinateTransform(src, dest, project).transform(point)
        elif selection is not None:
            layer = _vector(selection)
            if not layer.selectedFeatureCount():
                raise ToolError(f"Nothing is selected in '{layer.name()}'.", code="empty_selection",
                                hint="Select features first (selection_set).")  # fmt: skip
        if rotation is not None:
            canvas.setRotation(float(rotation))
        if rect is not None:
            canvas.setExtent(rect)
        elif point is not None:
            canvas.setCenter(point)
        elif layer is not None:
            canvas.zoomToSelected(layer)
        if scale is not None:
            canvas.zoomScale(float(scale))
        canvas.refresh()
        if not _canvas_shown(canvas):
            result.warn(
                "canvas_hidden",
                "The map canvas is not shown in QGIS (welcome page): the view changed, but the "
                "user cannot see it yet.",
                Severity.INFO,
            )
        result.data = _view_change(canvas)
        return result

    @tool(read_only=True)
    def highlight(
        self,
        *,
        layer: str | None = None,
        fids: list[int] | None = None,
        filter: str | None = None,
        selected: bool = False,
        geometry: str | None = None,
        crs: str | None = None,
        color: str = "#ff0066",
        seconds: float = 15.0,
        zoom: bool = False,
    ) -> ToolResult[Highlighted]:
        """Point at features or a geometry on the user's map with a bright temporary outline.

        Changes no data and does not touch the selection. Use it to show the user what you
        mean ("these three parcels"), then explain in the chat or with workspace_notify.

        Args:
            layer: Layer of the features: all of them, or those chosen by ``fids``, ``filter``
                or ``selected``.
            fids: Feature ids to highlight.
            filter: QGIS expression choosing the features to highlight.
            selected: Highlight the layer's selected features.
            geometry: A WKT geometry to highlight instead of features.
            crs: CRS of ``geometry`` (default: the map CRS).
            color: Outline colour (#rrggbb).
            seconds: How long it stays (0 = until canvas_clear_highlights).
            zoom: Also move the view to show everything highlighted.
        """
        from qgis.PyQt.QtGui import QColor

        canvas = self.state.canvas()
        dest = canvas.mapSettings().destinationCrs()
        qcolor = QColor(color)
        if not qcolor.isValid():
            raise ToolError(f"color '{color}' is not a colour (#rrggbb).", code="invalid_arguments")
        result: ToolResult[Highlighted] = ToolResult()
        if geometry is not None:
            if layer or fids or filter or selected:
                raise ToolError(
                    "Give geometry, or layer with fids/filter/selected, not both.",
                    code="invalid_arguments",
                )
            items, bounds = _highlight_geometry(canvas, geometry, crs, qcolor)
            self.state.add_highlights(items)
        elif layer is None:
            raise ToolError(
                "Give layer (with fids, filter or selected) or geometry.", code="invalid_arguments"
            )
        else:
            target = _vector(layer)
            items, bounds = _highlight_features(
                canvas, target, fids=fids, filter=filter, selected=selected,
                color=qcolor, result=result,
            )  # fmt: skip
            self.state.add_highlights(items, target)
        if seconds and seconds > 0:
            _expire_later(self.state, items, seconds)
        if zoom and bounds is not None and not bounds.isNull():
            if bounds.width() == 0 and bounds.height() == 0:
                # One point has no size to fit: a box around it would be a guess (and a tiny
                # one is no view at all). Centre on it and keep the user's scale.
                canvas.setCenter(bounds.center())
            else:
                canvas.setExtent(bounds.buffered(max(bounds.width(), bounds.height()) * 0.15))
        canvas.refresh()
        result.data = Highlighted(
            count=len(items),
            extent=extent_of(bounds, dest) if bounds is not None else None,
            seconds=float(seconds),
            total_highlights=len(self.state.highlights),
        )
        return result

    @tool(read_only=True, idempotent=True)
    def clear_highlights(self) -> Highlighted:
        """Remove every highlight MCP for QGIS drew on the map."""
        removed = self.state.clear_highlights()
        return Highlighted(count=removed, extent=None, seconds=0.0, total_highlights=0)


# =========================================================================== selection


class SelectionToolset(Toolset):
    """The user's feature selection."""

    name = "selection"
    description = (
        "QGIS Desktop live: read, set and clear selected features (what the user means by "
        "'these features'; Processing can run on selected features only)."
    )

    def __init__(self, state: LiveState) -> None:
        self.state = state

    @tool(read_only=True)
    def get(
        self, layer: str | None = None, *, attributes: bool = False, limit: int = 100
    ) -> Selections:
        """What the user has selected: counts per layer, or the features in one layer.

        When the user says "these", "the selected ones" or "what I picked", read this.

        Args:
            layer: One layer (name or id); default: every layer with a selection.
            attributes: Also return attribute values (one layer only).
            limit: Most fids (and attribute rows) returned.
        """
        from qgis.core import QgsProject, QgsVectorLayer

        limit = max(1, min(limit, MAX_LIST))
        if layer is not None:
            targets = [_vector(layer)]
        else:
            layers = QgsProject.instance().mapLayers().values()
            targets = [
                lyr
                for lyr in layers
                if isinstance(lyr, QgsVectorLayer) and lyr.selectedFeatureCount()
            ]
        out = []
        for target in targets:
            count = target.selectedFeatureCount()
            ids = sorted(target.selectedFeatureIds())
            item = LayerSelection(target.name(), target.id(), count, ids[:limit],
                                  truncated=count > limit)  # fmt: skip
            if count:
                item.extent = extent_of(target.boundingBoxOfSelected(), target.crs())
            if attributes and layer is not None and count:
                from qgis.core import QgsFeatureRequest

                from mcp_for_qgis_host.exprs import plain

                names = target.fields().names()
                request = QgsFeatureRequest().setFilterFids(item.fids)
                rows = []
                for feature in target.getFeatures(request):
                    row = {"fid": feature.id()}
                    row.update({n: plain(feature[n]) for n in names})
                    rows.append(row)
                item.attributes = sorted(rows, key=lambda r: r["fid"])  # same order as fids
            out.append(item)
        return Selections(out, sum(i.count for i in out))

    @tool(destructive=False, idempotent=True)
    def set(
        self,
        layer: str,
        *,
        fids: list[int] | None = None,
        filter: str | None = None,
        extent: dict[str, Any] | None = None,
        mode: Literal["replace", "add", "remove", "intersect"] = "replace",
        zoom: bool = False,
    ) -> ToolResult[LayerSelection]:
        """Select features in a layer, as the user would with the selection tools.

        Args:
            layer: Layer name or id.
            fids: Feature ids to select.
            filter: QGIS expression: select the matching features.
            extent: ``{"xmin","ymin","xmax","ymax","crs"?}``: select features in this box.
            mode: replace the selection, add to it, remove from it, or keep only features in
                both.
            zoom: Also move the map to the selection.
        """
        from qgis.core import QgsCoordinateTransform, QgsProject, QgsRectangle

        target = _vector(layer)
        given = [x for x in (fids is not None, filter is not None, extent is not None) if x]
        if len(given) != 1:
            raise ToolError("Give exactly one of fids, filter or extent.", code="invalid_arguments")
        behaviour = _select_behaviour(mode)
        result: ToolResult[LayerSelection] = ToolResult()
        if fids is not None:
            known = {f.id() for f in target.getFeatures(_feature_request(target, fids, None,
                                                                         False))}  # fmt: skip
            missing = sorted(set(fids) - known)
            if missing:
                result.warn("not_found", f"No features with fids {missing[:20]}.",
                            Severity.WARNING)  # fmt: skip
            target.selectByIds(sorted(known), behaviour)
        elif filter is not None:
            from mcp_for_qgis_host.exprs import prepare

            prepare(filter, target, result, what="filter")
            target.selectByExpression(filter, behaviour)
        else:
            assert extent is not None
            try:
                rect = QgsRectangle(float(extent["xmin"]), float(extent["ymin"]),
                                    float(extent["xmax"]), float(extent["ymax"]))  # fmt: skip
            except (KeyError, TypeError, ValueError) as exc:
                raise ToolError("extent needs numeric xmin, ymin, xmax and ymax.",
                                code="invalid_arguments") from exc  # fmt: skip
            src = parse_crs(str(extent["crs"])) if extent.get("crs") else target.crs()
            if src != target.crs():
                rect = QgsCoordinateTransform(src, target.crs(), QgsProject.instance()
                                              ).transformBoundingBox(rect)  # fmt: skip
            target.selectByRect(rect, behaviour)
        count = target.selectedFeatureCount()
        if count == 0:
            result.warn("empty_selection", "Nothing is selected now.", Severity.INFO)
        if zoom and count:
            self.state.canvas().zoomToSelected(target)
            self.state.canvas().refresh()
        ids = sorted(target.selectedFeatureIds())
        result.data = LayerSelection(
            target.name(), target.id(), count, ids[:MAX_LIST],
            extent=extent_of(target.boundingBoxOfSelected(), target.crs()) if count else None,
            truncated=count > MAX_LIST,
        )  # fmt: skip
        return result

    @tool(destructive=False, idempotent=True)
    def clear(self, layer: str | None = None) -> Selections:
        """Clear the selection in one layer, or in every layer.

        Args:
            layer: Layer name or id; default: every layer.
        """
        from qgis.core import QgsProject, QgsVectorLayer

        if layer is not None:
            targets = [_vector(layer)]
        else:
            targets = [lyr for lyr in QgsProject.instance().mapLayers().values()
                       if isinstance(lyr, QgsVectorLayer)]  # fmt: skip
        cleared = []
        for target in targets:
            count = target.selectedFeatureCount()
            if count:
                target.removeSelection()
                cleared.append(LayerSelection(target.name(), target.id(), 0))
        return Selections(cleared, 0)


# =========================================================================== helpers


def _vector(ref: str) -> Any:
    from qgis.core import QgsVectorLayer

    layer = resolve_layer(ref)
    if not isinstance(layer, QgsVectorLayer):
        raise ToolError(f"'{layer.name()}' is not a vector layer.", code="wrong_layer_type")
    return layer


def _feature_request(
    layer: Any, fids: list[int] | None, filter: str | None, selected: bool, *, all_: bool = False
) -> Any:
    from qgis.core import QgsFeatureRequest

    chosen = [x for x in (fids is not None, filter is not None, selected) if x]
    if not chosen and all_:
        return QgsFeatureRequest()  # the whole layer
    if len(chosen) != 1:
        raise ToolError("Give exactly one of fids, filter or selected.", code="invalid_arguments")
    if fids is not None:
        return QgsFeatureRequest().setFilterFids([int(f) for f in fids])
    if filter is not None:
        from mcp_for_qgis_host.exprs import prepare

        prepare(filter, layer, ToolResult(), what="filter")
        return QgsFeatureRequest().setFilterExpression(filter)
    ids = list(layer.selectedFeatureIds())
    if not ids:
        raise ToolError(f"Nothing is selected in '{layer.name()}'.", code="empty_selection")
    return QgsFeatureRequest().setFilterFids(ids)


def _fill(color: Any) -> Any:
    from qgis.PyQt.QtGui import QColor

    fill = QColor(color)
    fill.setAlpha(60)
    return fill


def _highlight_geometry(
    canvas: Any, wkt: str, crs: str | None, color: Any
) -> tuple[list[Any], Any]:
    from qgis.core import QgsGeometry
    from qgis.gui import QgsRubberBand

    geom = QgsGeometry.fromWkt(wkt)
    if geom is None or geom.isNull():
        raise ToolError("geometry is not valid WKT.", code="invalid_arguments")
    if geom.isEmpty():  # nothing to show, and painting it into a rendered view fails
        raise ToolError("geometry is empty: there is nothing to highlight.",
                        code="invalid_arguments")  # fmt: skip
    src = parse_crs(crs) if crs else canvas.mapSettings().destinationCrs()
    band = QgsRubberBand(canvas, geom.type())
    band.setToGeometry(geom, src)
    band.setStrokeColor(color)
    band.setFillColor(_fill(color))
    band.setWidth(3)
    band.show()
    band.mcp_for_qgis_geometry = band.asGeometry()  # map CRS, for painting into renders
    return [band], band.asGeometry().boundingBox()


def _highlight_features(
    canvas: Any, layer: Any, *, fids: list[int] | None, filter: str | None, selected: bool,
    color: Any, result: ToolResult[Any],
) -> tuple[list[Any], Any]:  # fmt: skip
    from qgis.core import QgsCoordinateTransform, QgsGeometry, QgsProject
    from qgis.gui import QgsHighlight

    request = _feature_request(layer, fids, filter, selected, all_=True)
    request.setLimit(MAX_LIST + 1)
    dest = canvas.mapSettings().destinationCrs()
    transform = QgsCoordinateTransform(layer.crs(), dest, QgsProject.instance())
    features = list(layer.getFeatures(request))
    if len(features) > MAX_LIST:
        features = features[:MAX_LIST]
        result.warn("truncated", f"Only the first {MAX_LIST} features are highlighted.",
                    Severity.WARNING)  # fmt: skip
    if fids:
        missing = sorted(set(fids) - {f.id() for f in features})
        if missing:
            result.warn("not_found", f"No features with fids {missing[:20]} in "
                        f"'{layer.name()}'.", Severity.WARNING)  # fmt: skip
    if not features:
        result.warn("nothing_highlighted", "No features matched.", Severity.WARNING)
    items: list[Any] = []
    bounds = None
    for feature in features:
        if not feature.hasGeometry():
            continue
        item = QgsHighlight(canvas, feature, layer)
        item.setColor(color)
        item.setFillColor(_fill(color))
        item.setWidth(3)
        item.setBuffer(0.5)
        item.show()
        mapped = QgsGeometry(feature.geometry())
        mapped.transform(transform)
        item.mcp_for_qgis_geometry = mapped  # map CRS, for painting into renders
        items.append(item)
        box = transform.transformBoundingBox(feature.geometry().boundingBox())
        if bounds is None:
            bounds = box
        else:
            bounds.combineExtentWith(box)
    return items, bounds


def _expire_later(state: LiveState, items: list[Any], seconds: float) -> None:
    from qgis.PyQt.QtCore import QTimer

    def expire() -> None:
        for item in items:
            if item in state.highlights:
                state.highlights.remove(item)
                with contextlib.suppress(RuntimeError):
                    item.hide()
                    if item.scene() is not None:
                        item.scene().removeItem(item)

    QTimer.singleShot(int(min(seconds, 3600) * 1000), expire)


def _select_behaviour(mode: str) -> Any:
    from qgis.core import Qgis, QgsVectorLayer

    names = {"replace": "SetSelection", "add": "AddToSelection",
             "remove": "RemoveFromSelection", "intersect": "IntersectSelection"}  # fmt: skip
    owner = getattr(Qgis, "SelectBehavior", None)
    if owner is not None and hasattr(owner, names[mode]):
        return getattr(owner, names[mode])
    return enum(QgsVectorLayer, "SelectBehavior", names[mode])


def _canvas_shown(canvas: Any) -> bool:
    return bool(canvas.isVisible() and canvas.width() >= 50 and canvas.height() >= 50)


def _canvas_state(canvas: Any) -> CanvasState:
    settings = canvas.mapSettings()
    tool_ = canvas.mapTool()
    tool_name = None
    if tool_ is not None:
        tool_name = getattr(tool_, "toolName", lambda: "")() or type(tool_).__name__
    return CanvasState(
        extent=extent_of(canvas.extent(), settings.destinationCrs()),
        crs=settings.destinationCrs().authid(),
        scale=round(canvas.scale(), 1),
        rotation=canvas.rotation(),
        size=[canvas.width(), canvas.height()],
        shown=_canvas_shown(canvas),
        map_tool=tool_name,
    )


def _view_change(canvas: Any) -> ViewChange:
    settings = canvas.mapSettings()
    return ViewChange(
        extent=extent_of(canvas.extent(), settings.destinationCrs()),
        crs=settings.destinationCrs().authid(),
        scale=round(canvas.scale(), 1),
        rotation=canvas.rotation(),
        canvas_shown=_canvas_shown(canvas),
    )


def _wait_drawn(canvas: Any, timeout: float) -> bool:
    from qgis.PyQt.QtCore import QCoreApplication, QEventLoop

    deadline = time.monotonic() + timeout
    flags = enum(QEventLoop, "ProcessEventsFlag", "ExcludeUserInputEvents")
    QCoreApplication.processEvents(flags, 50)
    while canvas.isDrawing():
        if time.monotonic() > deadline:
            return False
        QCoreApplication.processEvents(flags, 50)
        time.sleep(0.02)
    return True


def _render_view(settings: Any, width: int, highlights: list[Any]) -> Any:
    from qgis.core import QgsMapRendererParallelJob
    from qgis.PyQt.QtCore import QSize

    from mcp_for_qgis_host.toolsets.maps import wait_for_render

    rect = settings.visibleExtent()
    ratio = rect.height() / rect.width() if rect.width() > 0 else 0.75
    height = max(64, min(2048, round(width * ratio)))
    # The canvas settings carry the screen's pixel ratio (2 on HiDPI): the image would come
    # out twice the size asked, and painters on it would work in half-size units.
    settings.setDevicePixelRatio(1.0)
    settings.setOutputSize(QSize(width, height))
    settings.setExtent(rect)
    job = QgsMapRendererParallelJob(settings)
    wait_for_render(job, settings)
    image = job.renderedImage()
    _paint_highlights(image, settings, highlights)
    return image


def _paint_highlights(image: Any, settings: Any, highlights: list[Any]) -> None:
    """Draw the active highlights onto a rendered image (a capture shows them already)."""
    from qgis.PyQt.QtCore import QPointF
    from qgis.PyQt.QtGui import QBrush, QColor, QPainter, QPen, QPolygonF

    shapes = [g for g in (getattr(item, "mcp_for_qgis_geometry", None) for item in highlights)
              if g is not None and not g.isNull()]  # fmt: skip
    if not shapes:
        return
    m2p = settings.mapToPixel()

    def ring(points: list[Any]) -> Any:
        return QPolygonF([QPointF(*_xy(m2p.transform(pt))) for pt in points])

    painter = QPainter(image)
    painter.setRenderHint(enum(QPainter, "RenderHint", "Antialiasing"))
    pen = QPen(QColor("#ff0066"))
    pen.setWidth(3)
    painter.setPen(pen)
    painter.setBrush(QBrush(QColor(255, 0, 102, 60)))
    for geom in shapes:
        for part in geom.asGeometryCollection() if geom.isMultipart() else [geom]:
            polygon = part.asPolygon() if part.type() == _geometry_type("Polygon") else []
            line = part.asPolyline() if part.type() == _geometry_type("Line") else []
            if polygon:
                for points in polygon:
                    painter.drawPolygon(ring(points))
            elif line:
                painter.drawPolyline(ring(line))
            else:
                p = m2p.transform(part.asPoint())
                painter.drawEllipse(QPointF(p.x(), p.y()), 7, 7)
    painter.end()


def _geometry_type(name: str) -> Any:
    from qgis.core import Qgis, QgsWkbTypes

    owner = getattr(Qgis, "GeometryType", None)
    if owner is not None:
        return getattr(owner, name)
    return getattr(QgsWkbTypes, f"{name}Geometry")


def _xy(point: Any) -> tuple[float, float]:
    return point.x(), point.y()


def _pixel_geometry(settings: Any, width: int, height: int) -> PixelGeometry | None:
    if abs(settings.rotation()) > 1e-9 or width <= 0:
        return None
    rect = settings.visibleExtent()
    return PixelGeometry(rect.xMinimum(), rect.yMaximum(), rect.width() / width)


def _nice_step(span: float, lines: int = 6) -> float:
    raw = span / max(lines, 1)
    if raw <= 0 or not math.isfinite(raw):
        return 0.0
    exp = math.floor(math.log10(raw))
    base = raw / 10**exp
    nice = 1 if base < 1.5 else 2 if base < 3.5 else 5 if base < 7.5 else 10
    return float(nice * 10**exp)


def _draw_grid(image: Any, settings: Any, geometry: PixelGeometry | None) -> float | None:
    """Draw a labelled coordinate grid (only for an unrotated map)."""
    from qgis.PyQt.QtCore import QPointF, QRectF
    from qgis.PyQt.QtGui import QColor, QFont, QPainter, QPen

    if geometry is None:
        return None
    rect = settings.visibleExtent()
    step = _nice_step(max(rect.width(), rect.height()))
    if step <= 0:
        return None
    upp = geometry.map_units_per_pixel
    w, h = image.width(), image.height()
    decimals = max(0, -math.floor(math.log10(step))) if step < 1 else 0
    painter = QPainter(image)
    font = QFont()
    font.setPixelSize(max(10, min(16, w // 80)))
    painter.setFont(font)
    line = QPen(QColor(40, 40, 40, 110))
    line.setWidth(1)
    halo = QColor(255, 255, 255, 210)

    def label(x: float, y: float, text: str) -> None:
        metrics = painter.fontMetrics()
        box = QRectF(x, y, metrics.horizontalAdvance(text) + 6, metrics.height() + 2)
        painter.fillRect(box, halo)
        painter.setPen(QColor(20, 20, 20))
        painter.drawText(box.adjusted(3, 1, 0, 0), text)
        painter.setPen(line)

    painter.setPen(line)
    x = math.ceil(rect.xMinimum() / step) * step
    while x <= rect.xMaximum():
        px = (x - geometry.top_left_x) / upp
        painter.drawLine(QPointF(px, 0), QPointF(px, h))
        label(px + 2, 2, f"{x:.{decimals}f}")
        x += step
    y = math.ceil(rect.yMinimum() / step) * step
    while y <= rect.yMaximum():
        py = (geometry.top_left_y - y) / upp
        painter.drawLine(QPointF(0, py), QPointF(w, py))
        label(2, py + 2, f"{y:.{decimals}f}")
        y += step
    painter.end()
    return step


def _resize(image: Any, width: int, height: int) -> Any:
    from qgis.PyQt.QtCore import Qt

    return image.scaled(width, height, enum(Qt, "AspectRatioMode", "IgnoreAspectRatio"),
                        enum(Qt, "TransformationMode", "SmoothTransformation"))  # fmt: skip


def _scaled(image: Any, side: int) -> Any:
    from mcp_for_qgis_host.toolsets.maps import _scaled as scaled

    return scaled(image, side)


def _png(image: Any) -> bytes:
    from mcp_for_qgis_host.toolsets.maps import _encode

    return _encode(image, "png")


def _jpeg(image: Any) -> bytes:
    from mcp_for_qgis_host.toolsets.maps import _encode

    return _encode(image, "jpeg")


def _ago(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s ago"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min ago"
    return f"{seconds / 3600:.1f} h ago"


__all__ = ["CanvasToolset", "LiveState", "MessageLog", "SelectionToolset", "WorkspaceToolset"]
