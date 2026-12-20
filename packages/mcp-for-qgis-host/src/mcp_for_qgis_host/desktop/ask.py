# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Ask the user to show something on the map: a point, an area, a line or features.

Words are a poor way to say "here". When the agent needs a location, an area of interest or
"these features", it asks the user to click on the map. The tool installs a temporary map tool,
shows the request in the message bar with a Cancel button, and waits in a nested event loop.
QGIS stays responsive; the server queues other calls until the answer comes. The user's previous
map tool comes back afterwards, whatever happens.
"""

from __future__ import annotations

import contextlib
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from qgis.gui import QgsMapTool

from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_host.desktop.live import LiveState, _canvas_shown, _vector
from mcp_for_qgis_host.toolsets.project import parse_crs
from mcp_for_qgis_protocol import ToolError, ToolResult, Toolset, tool

Kind = Literal["point", "points", "rectangle", "line", "polygon", "features"]

_HELP = {
    "point": "Click a point on the map.",
    "points": "Click points on the map; right-click or press Enter when done "
    "(Backspace undoes the last one).",
    "rectangle": "Drag a rectangle on the map.",
    "line": "Click the vertices of a line; right-click or press Enter to finish "
    "(Backspace undoes the last one).",
    "polygon": "Click the vertices of an area; right-click or press Enter to finish "
    "(Backspace undoes the last one).",
    "features": "Click the features; click again to unpick; right-click or press Enter when done.",
}


@dataclass
class PickedFeature:
    """A feature the user picked."""

    fid: int
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass
class MapAnswer:
    """What the user showed on the map.

    Args:
        kind: What was asked.
        crs: CRS of ``geometry`` and ``points``.
        geometry: WKT of the point(s), rectangle, line or polygon.
        points: The clicked coordinates ``[x, y]``.
        layer: Layer of the picked features.
        features: The picked features (``features`` kind).
        seconds: How long the user took.
    """

    kind: str
    crs: str
    geometry: str | None = None
    points: list[list[float]] = field(default_factory=list)
    layer: str | None = None
    features: list[PickedFeature] = field(default_factory=list)
    seconds: float = 0.0


class CaptureTool(QgsMapTool):  # type: ignore[misc]  # PyQt base class
    """A temporary map tool that collects the user's answer."""

    def __init__(self, canvas: Any, kind: str, *, layer: Any = None, limit: int = 0) -> None:
        super().__init__(canvas)
        from qgis.core import Qgis, QgsWkbTypes
        from qgis.gui import QgsRubberBand
        from qgis.PyQt.QtGui import QColor

        self.kind = kind
        self.layer = layer
        self.limit = limit
        self.points: list[Any] = []
        self.picked: dict[int, Any] = {}
        self.status = "waiting"  # waiting | done | cancelled
        #: True if the request ended because ``layer`` was removed from the project.
        self.layer_removed = False
        self.on_finish: Any = None
        self._press: Any = None
        geometry_type = getattr(Qgis, "GeometryType", None)
        polygon = (geometry_type.Polygon if geometry_type is not None
                   else QgsWkbTypes.PolygonGeometry)  # fmt: skip
        line = geometry_type.Line if geometry_type is not None else QgsWkbTypes.LineGeometry
        point = geometry_type.Point if geometry_type is not None else QgsWkbTypes.PointGeometry
        band_type = {"rectangle": polygon, "polygon": polygon, "line": line}.get(kind, point)
        self.band_type = band_type
        self.band = QgsRubberBand(canvas, band_type)
        self.band.setStrokeColor(QColor("#ff0066"))
        fill = QColor("#ff0066")
        fill.setAlpha(50)
        self.band.setFillColor(fill)
        self.band.setWidth(2)
        if kind in ("point", "points"):
            self.band.setIconSize(10)
        self.highlights: dict[int, Any] = {}
        self.setCursor(_cross_cursor())

    # ------------------------------------------------------------------ events

    def canvasPressEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        """Start a rectangle."""
        if self.kind == "rectangle" and _is(event.button(), "LeftButton"):
            self._press = event.mapPoint()

    def canvasMoveEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        """Show the shape so far."""
        point = event.mapPoint()
        if self.kind == "rectangle" and self._press is not None:
            self._show_rectangle(self._press, point)
        elif self.kind in ("line", "polygon") and self.points:
            self._show_vertices([*self.points, point])

    def canvasReleaseEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        """Add a point, finish a rectangle, or pick a feature."""
        point = event.mapPoint()
        if _is(event.button(), "RightButton"):
            self.finish()
            return
        if not _is(event.button(), "LeftButton"):
            return
        if self.kind == "rectangle":
            if self._press is not None and (self._press.x() != point.x()
                                            and self._press.y() != point.y()):  # fmt: skip
                self.points = [self._press, point]
                self.finish()
            self._press = None
        elif self.kind == "features":
            self._pick(point)
        else:
            self.points.append(point)
            self._show_vertices(self.points)
            if self.kind == "point" or (self.limit and len(self.points) >= self.limit):
                self.finish()

    def keyPressEvent(self, event: Any) -> None:  # noqa: N802 - Qt override
        """Enter finishes, Esc cancels, Backspace undoes."""
        from qgis.PyQt.QtCore import Qt

        key = event.key()
        if key in (enum(Qt, "Key", "Key_Return"), enum(Qt, "Key", "Key_Enter")):
            self.finish()
        elif key == enum(Qt, "Key", "Key_Escape"):
            self.cancel()
        elif key == enum(Qt, "Key", "Key_Backspace") and self.points:
            self.points.pop()
            self._show_vertices(self.points)
        else:
            return
        event.accept()

    def deactivated(self) -> None:
        """The user picked another map tool: treat it as cancel."""
        if self.status == "waiting":
            self.cancel()
        super().deactivated()

    # ------------------------------------------------------------------ outcome

    def complete(self) -> bool:
        """True if the answer has enough to finish."""
        need = {"point": 1, "points": 1, "rectangle": 2, "line": 2, "polygon": 3}
        if self.kind == "features":
            return bool(self.picked)
        return len(self.points) >= need[self.kind]

    def finish(self) -> None:
        """Finish if the answer is complete (Enter, right-click, Done)."""
        if self.status == "waiting" and self.complete():
            self.status = "done"
            if self.on_finish is not None:
                self.on_finish()

    def cancel(self) -> None:
        """Give up (Esc, Cancel, timeout, another map tool)."""
        if self.status == "waiting":
            self.status = "cancelled"
            if self.on_finish is not None:
                self.on_finish()

    def cleanup(self) -> None:
        """Remove the rubber band and highlights."""
        for item in [self.band, *self.highlights.values()]:
            try:
                item.hide()
                if item.scene() is not None:
                    item.scene().removeItem(item)
            except RuntimeError:
                pass
        self.highlights.clear()

    # ------------------------------------------------------------------ drawing

    def _show_vertices(self, points: list[Any]) -> None:
        from qgis.core import QgsGeometry

        if self.kind in ("point", "points"):
            self.band.reset(self.band_type)
            for p in points:
                self.band.addPoint(p, True)
            return
        if self.kind == "polygon" and len(points) >= 3:
            geom = QgsGeometry.fromPolygonXY([[*points, points[0]]])
        else:
            geom = QgsGeometry.fromPolylineXY(points) if len(points) >= 2 else None
        if geom is not None:
            self.band.setToGeometry(geom)

    def _show_rectangle(self, a: Any, b: Any) -> None:
        from qgis.core import QgsGeometry, QgsRectangle

        self.band.setToGeometry(QgsGeometry.fromRect(QgsRectangle(a, b)))

    def _pick(self, point: Any) -> None:
        from qgis.core import (
            QgsCoordinateTransform,
            QgsFeatureRequest,
            QgsGeometry,
            QgsProject,
            QgsRectangle,
        )
        from qgis.gui import QgsHighlight
        from qgis.PyQt.QtGui import QColor

        canvas = self.canvas()
        radius = QgsMapTool.searchRadiusMU(canvas)
        box = QgsRectangle(point.x() - radius, point.y() - radius,
                           point.x() + radius, point.y() + radius)  # fmt: skip
        to_layer = QgsCoordinateTransform(canvas.mapSettings().destinationCrs(),
                                          self.layer.crs(), QgsProject.instance())  # fmt: skip
        layer_box = to_layer.transformBoundingBox(box)
        probe = QgsGeometry.fromRect(layer_box)
        request = QgsFeatureRequest().setFilterRect(layer_box)
        nearest = None
        for feature in self.layer.getFeatures(request):
            if feature.hasGeometry() and feature.geometry().intersects(probe):
                nearest = feature
                break
        if nearest is None:
            return
        fid = nearest.id()
        if fid in self.picked:
            del self.picked[fid]
            item = self.highlights.pop(fid, None)
            if item is not None:
                item.hide()
                if item.scene() is not None:
                    item.scene().removeItem(item)
        else:
            self.picked[fid] = nearest
            item = QgsHighlight(canvas, nearest, self.layer)
            item.setColor(QColor("#ff0066"))
            fill = QColor("#ff0066")
            fill.setAlpha(70)
            item.setFillColor(fill)
            item.setWidth(3)
            item.show()
            self.highlights[fid] = item
            if self.limit and len(self.picked) >= self.limit:
                self.finish()


class AskToolset(Toolset):
    """Ask the user to show something on the map."""

    name = "ask"
    description = (
        "QGIS Desktop live: ask the user to click a point, drag a rectangle, draw a line or "
        "polygon, or pick features on the map, and get the answer as coordinates or fids."
    )

    def __init__(self, state: LiveState) -> None:
        self.state = state
        #: Called with the CaptureTool once it is active (tests drive it from here).
        self.started: Any = None

    @tool(read_only=True)
    def on_map(
        self,
        kind: Kind,
        message: str,
        *,
        layer: str | None = None,
        limit: int = 0,
        crs: str | None = None,
        attributes: bool = True,
        timeout: float = 180.0,
    ) -> ToolResult[MapAnswer]:
        """Ask the user to show something on the map, and wait for the answer.

        Use it when the task needs a place, an area or features the user has in mind and has
        not named: "the area I care about", "this river", "here". The request appears in the
        QGIS message bar; the user answers on the map (or presses Cancel). Say in ``message``
        what you need and why. The answer comes in the map CRS unless ``crs`` is given.

        Args:
            kind: ``point``, ``points``, ``rectangle``, ``line``, ``polygon``, or ``features``
                (picked by clicking them on ``layer``).
            message: What to show, e.g. "Click the outlet of the catchment you want".
            layer: Layer to pick features from (``features`` only).
            limit: Most points or features (0 = until the user finishes).
            crs: CRS for the answer (default: the map CRS).
            attributes: Return the attributes of picked features.
            timeout: Seconds to wait for the user (10 to 900).
        """
        if not message.strip():
            raise ToolError("message is empty: say what you need the user to show.",
                            code="invalid_arguments")  # fmt: skip
        iface = self.state.iface
        canvas = self.state.canvas()
        if not _canvas_shown(canvas):
            raise ToolError(
                "The map is not shown in QGIS (welcome page or hidden canvas), so the user "
                "cannot click on it.",
                code="canvas_hidden",
                hint="Ask the user to open or create a project, then retry.",
            )
        target = None
        if kind == "features":
            if layer is None:
                raise ToolError("kind 'features' needs layer.", code="invalid_arguments")
            target = _vector(layer)
        elif layer is not None:
            raise ToolError("layer is only for kind 'features'.", code="invalid_arguments")
        target_name = target.name() if target is not None else ""
        timeout = max(10.0, min(float(timeout), 900.0))
        dest = canvas.mapSettings().destinationCrs()
        out_crs = parse_crs(crs) if crs else dest

        capture = CaptureTool(canvas, kind, layer=target, limit=max(0, int(limit)))
        started = time.monotonic()
        timed_out = _wait_for_user(
            iface,
            capture,
            kind,
            message,
            timeout=timeout,
            on_start=self.started,
            abandoned=self.state.abandoned,
        )
        seconds = round(time.monotonic() - started, 1)
        if capture.layer_removed:
            raise ToolError(
                f"The layer '{target_name}' was removed from the project while the user was "
                "asked to pick features from it.",
                code="layer_removed",
                hint="Read workspace_context to see the layers there are now.",
            )
        if capture.status != "done":
            if timed_out:
                raise ToolError(f"The user did not answer within {timeout:.0f} s.",
                                code="user_timeout", hint="Ask in the chat whether they still "
                                "want this, then retry with a longer timeout.")  # fmt: skip
            raise ToolError(
                "The user cancelled the request on the map.",
                code="user_cancelled",
                hint="Do not ask again right away; ask in the chat what they want.",
            )

        answer = _answer(capture, kind, dest, out_crs, target, attributes=attributes)
        answer.seconds = seconds
        return ToolResult(data=answer)


def _wait_for_user(iface: Any, capture: CaptureTool, kind: str, message: str, *,
                   timeout: float, on_start: Any,
                   abandoned: Any = None) -> bool:  # fmt: skip
    """Show the request, run a nested event loop until the user answers; True on timeout.

    Restores the user's map tool and removes the request whatever happens. Closing the
    request in the message bar cancels it; so does removing the layer features are picked from.
    """
    from qgis.core import QgsProject
    from qgis.PyQt.QtCore import QEventLoop, QTimer

    canvas = iface.mapCanvas()
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)
    timed_out: list[bool] = []

    def on_timeout() -> None:
        timed_out.append(True)
        capture.cancel()

    timer.timeout.connect(on_timeout)
    # The AI client disconnected: nobody will read the answer, so take the request down.
    watch = QTimer()
    watch.timeout.connect(lambda: capture.cancel() if abandoned and abandoned() else None)
    capture.on_finish = loop.quit
    bar = iface.messageBar()
    item = _request_bar(iface, kind, message, capture)

    def bar_closed(widget: Any) -> None:
        # The bar's own close button: the user turned the request down.
        if widget is item:
            capture.cancel()

    def layers_removed(layer_ids: list[str]) -> None:
        # The layer to pick from is going: its features can no longer be read.
        if layer_id is not None and layer_id in layer_ids:
            capture.layer_removed = True
            capture.picked.clear()
            capture.cancel()

    project = QgsProject.instance()
    layer_id = capture.layer.id() if capture.layer is not None else None
    bar.widgetRemoved.connect(bar_closed)
    project.layersWillBeRemoved.connect(layers_removed)
    previous = canvas.mapTool()
    try:
        canvas.setMapTool(capture)
        window = iface.mainWindow()
        if window is not None:
            window.raise_()
            window.activateWindow()
        canvas.setFocus()
        timer.start(int(timeout * 1000))
        watch.start(250)
        if on_start is not None:
            QTimer.singleShot(0, lambda: on_start(capture))
        if capture.status == "waiting":
            loop.exec()
    finally:
        timer.stop()
        watch.stop()
        capture.on_finish = None
        if capture.status == "waiting":
            capture.status = "cancelled"
        for signal, slot in ((bar.widgetRemoved, bar_closed),
                             (project.layersWillBeRemoved, layers_removed)):  # fmt: skip
            with contextlib.suppress(TypeError, RuntimeError):
                signal.disconnect(slot)
        capture.cleanup()
        if canvas.mapTool() is capture:
            if previous is not None:
                canvas.setMapTool(previous)
            else:
                canvas.unsetMapTool(capture)
        with contextlib.suppress(RuntimeError):
            bar.popWidget(item)
    return bool(timed_out)


def _answer(capture: CaptureTool, kind: str, dest: Any, out_crs: Any, target: Any, *,
            attributes: bool) -> MapAnswer:  # fmt: skip
    """Turn what the capture tool collected into the answer, in ``out_crs``."""
    from qgis.core import QgsCoordinateTransform, QgsGeometry, QgsProject, QgsRectangle

    transform = QgsCoordinateTransform(dest, out_crs, QgsProject.instance())
    answer = MapAnswer(kind=kind, crs=out_crs.authid())
    if kind == "features":
        from mcp_for_qgis_host.exprs import plain

        names = target.fields().names()
        answer.layer = target.name()
        answer.features = [
            PickedFeature(fid, {n: plain(f[n]) for n in names} if attributes else {})
            for fid, f in sorted(capture.picked.items())
        ]
        return answer
    points = [transform.transform(p) for p in capture.points]
    answer.points = [[p.x(), p.y()] for p in points]
    if kind == "point":
        geom = QgsGeometry.fromPointXY(points[0])
    elif kind == "points":
        geom = QgsGeometry.fromMultiPointXY(points)
    elif kind == "rectangle":
        rect = QgsRectangle(capture.points[0], capture.points[1])
        geom = QgsGeometry.fromRect(transform.transformBoundingBox(rect))
    elif kind == "line":
        geom = QgsGeometry.fromPolylineXY(points)
    else:
        geom = QgsGeometry.fromPolygonXY([[*points, points[0]]])
    answer.geometry = geom.asWkt(8 if out_crs.isGeographic() else 3)
    return answer


def _request_bar(iface: Any, kind: str, message: str, capture: CaptureTool) -> Any:
    """The message bar item showing the request, with Cancel (and Done) buttons."""
    from qgis.core import Qgis
    from qgis.PyQt.QtWidgets import QPushButton

    bar = iface.messageBar()
    item = bar.createMessage("AI request", f"{message.strip()}  —  {_HELP[kind]}")
    cancel_button = QPushButton("Cancel")
    cancel_button.clicked.connect(capture.cancel)
    item.layout().addWidget(cancel_button)
    if kind in ("points", "line", "polygon", "features"):
        done_button = QPushButton("Done")
        done_button.clicked.connect(capture.finish)
        item.layout().addWidget(done_button)
    bar.pushWidget(item, enum(Qgis, "MessageLevel", "Info"))
    return item


def _is(button: Any, name: str) -> bool:
    from qgis.PyQt.QtCore import Qt

    return bool(button == enum(Qt, "MouseButton", name))


def _cross_cursor() -> Any:
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtGui import QCursor

    return QCursor(enum(Qt, "CursorShape", "CrossCursor"))


__all__ = ["AskToolset", "CaptureTool", "MapAnswer"]
