# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""A QGIS Desktop stand-in for tests: the real MCP for QGIS plugin in a GUI QgsApplication.

Runs as its own process (one QgsApplication per process). It builds a main window with a real
map canvas and message bar, loads sample layers, starts :class:`McpForQgisPlugin` with auto-start
and prints ``READY <port>`` once the server listens. Environment:

- ``MCP_FOR_QGIS_DESKTOP_DIR``: where the connection file goes (tests use a temp folder).
- ``HARNESS_PROFILE``: QGIS profile folder for settings (required; a temp folder).
- ``HARNESS_APPROVE``: ``allow``, ``deny`` or ``remember``: how the approval dialog is answered
  (by clicking its real buttons).
- ``HARNESS_SETTINGS``: JSON of plugin settings to apply before start.
- ``HARNESS_CONTROL``: a JSON file re-read every 100 ms that scripts the user:
  ``{"approve": "allow|deny|remember|wait",
  "clicks": {"point": "cancel|ignore|delay:1.5|close_bar|remove_layer"},
  "actions": [{"id": "a1", "do": "select|add_layer|remove_layer|move_map|pause|resume|
  dialog_count|cancel_call|cancel_tasks|new_project|busy"}]}``.
  ``add_layer`` takes ``name`` and ``point`` ([x, y] of one feature);
  ``close_bar`` closes the request in the message bar, ``remove_layer`` (as a click script)
  removes the layer the request picks from.

``ticks reset`` and ``ticks`` on stdin measure how long the GUI thread was frozen: the second
prints ``TICKS <longest gap in ms> <ticks>`` of a 20 ms timer since the reset. ``waits off`` /
``waits on`` switch the tools to their blocking waits and back, to compare results and
freezes. ``connect <command>`` opens the "Connect an AI client" dialog with that command and
clicks Connect (``CONNECT started <running>``, later ``CONNECT done <json>``); ``connect
cancel`` clicks its Cancel.

"Ask" requests are answered by simulated mouse clicks on the canvas. ``unload`` on stdin unloads
the plugin; ``quit`` (or stdin closing) exits.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["MCP_FOR_QGIS_DESKTOP_AUTOSTART"] = "1"


def main() -> int:
    from qgis.core import (
        QgsApplication,
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
        QgsRectangle,
        QgsVectorLayer,
    )
    from qgis.PyQt.QtCore import QCoreApplication

    profile = os.environ["HARNESS_PROFILE"]  # required: never touch the user's QGIS profile
    os.makedirs(profile, exist_ok=True)
    os.environ["QGIS_CUSTOM_CONFIG_PATH"] = profile
    QCoreApplication.setOrganizationName(QgsApplication.QGIS_ORGANIZATION_NAME)
    QCoreApplication.setOrganizationDomain(QgsApplication.QGIS_ORGANIZATION_DOMAIN)
    QCoreApplication.setApplicationName(QgsApplication.QGIS_APPLICATION_NAME)
    app = QgsApplication([], True)
    app.initQgis()

    from qgis.gui import QgsMapCanvas, QgsMessageBar
    from qgis.PyQt.QtCore import QPoint, QSize, Qt, QTimer
    from qgis.PyQt.QtTest import QTest
    from qgis.PyQt.QtWidgets import QApplication, QCheckBox, QMainWindow, QVBoxLayout, QWidget
    from qgis.testing import mocked

    iface = mocked.get_iface()
    window = QMainWindow()
    body = QWidget()
    layout = QVBoxLayout(body)
    bar = QgsMessageBar()
    canvas = QgsMapCanvas()
    layout.addWidget(bar)
    layout.addWidget(canvas)
    window.setCentralWidget(body)
    window.resize(QSize(900, 700))
    iface.mainWindow.return_value = window
    iface.mapCanvas.return_value = canvas
    iface.messageBar.return_value = bar
    iface.activeLayer.return_value = None

    project = QgsProject.instance()
    crs = QgsCoordinateReferenceSystem("EPSG:32644")
    project.setCrs(crs)
    parcels = QgsVectorLayer("Polygon?crs=EPSG:32644&field=name:string&field=area:double",
                             "parcels", "memory")  # fmt: skip
    features = []
    for i in range(4):
        for j in range(3):
            f = QgsFeature(parcels.fields())
            x0, y0 = 500000 + i * 1000, 3000000 + j * 1000
            f.setGeometry(QgsGeometry.fromRect(QgsRectangle(x0, y0, x0 + 900, y0 + 900)))
            f.setAttributes([f"p{i}{j}", 810000.0])
            features.append(f)
    parcels.dataProvider().addFeatures(features)
    from qgis.PyQt.QtGui import QColor

    parcels.renderer().symbol().setColor(QColor("#c8c8c8"))  # fixed: tests read pixel colours
    wells = QgsVectorLayer("Point?crs=EPSG:4326&field=id:integer", "wells", "memory")
    w = QgsFeature(wells.fields())
    w.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(81.0, 27.1)))
    w.setAttributes([1])
    wells.dataProvider().addFeatures([w])
    project.addMapLayers([parcels, wells])
    canvas.setDestinationCrs(crs)
    canvas.setLayers([parcels])
    canvas.setExtent(QgsRectangle(499500, 2999500, 504500, 3003500))
    window.show()
    canvas.refresh()

    settings = json.loads(os.environ.get("HARNESS_SETTINGS", "{}") or "{}")
    if settings:
        from mcp_for_qgis_host.desktop.settings import Settings

        stored = Settings.load()
        for key, value in settings.items():
            setattr(stored, key, value)
        stored.save()

    # Load through the plugin's real entry point, as QGIS and Plugin Reloader do.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "qgis_plugin"))
    import mcp_for_qgis_desktop

    plugin = mcp_for_qgis_desktop.classFactory(iface)
    plugin.initGui()

    # ---- the "user", scripted by the control file (re-read every 100 ms)
    control_path = os.environ.get("HARNESS_CONTROL", "")
    state: dict[str, object] = {"done": set(), "stdin": []}

    def control() -> dict:
        if not control_path or not os.path.exists(control_path):
            return {}
        try:
            with open(control_path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def answer_dialogs() -> None:
        from qgis.PyQt.QtWidgets import QPushButton

        dialog = QApplication.activeModalWidget()
        if dialog is None or dialog.objectName() != "McpForQgisApproval":
            return
        approve = control().get("approve", os.environ.get("HARNESS_APPROVE", "deny"))
        if approve == "wait":
            return
        state["dialogs"] = int(state.get("dialogs", 0)) + 1  # type: ignore[call-overload]
        if approve == "remember":
            dialog.findChild(QCheckBox, "remember").setChecked(True)
        dialog.findChild(QPushButton, "deny" if approve == "deny" else "allow").click()

    def user_actions() -> None:
        nonlocal plugin
        done = state["done"]
        for action in control().get("actions", []):
            if action["id"] in done:  # type: ignore[operator]
                continue
            done.add(action["id"])  # type: ignore[attr-defined]
            do = action["do"]
            if do == "select":
                parcels.selectByExpression(action.get("filter", "\"name\" = 'p00'"))
            elif do == "add_layer":
                extra = QgsVectorLayer("Point?crs=EPSG:32644", action.get("name", "user pts"),
                                       "memory")  # fmt: skip
                if action.get("point"):
                    spot = QgsFeature(extra.fields())
                    spot.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(*action["point"])))
                    extra.dataProvider().addFeatures([spot])
                    extra.updateExtents()
                project.addMapLayer(extra)
            elif do == "remove_layer":
                for old in project.mapLayersByName(action["name"]):
                    project.removeMapLayer(old.id())
            elif do == "move_map":
                canvas.setExtent(QgsRectangle(500000, 3000000, 501000, 3001000))
            elif do == "pause":
                plugin.server.set_paused(True)
            elif do == "resume":
                plugin.server.set_paused(False)
            elif do == "dialog_count":
                print(f"DIALOGS {state.get('dialogs', 0)}", flush=True)
            elif do == "cancel_call":  # the user clicks Cancel in the MCP for QGIS panel
                button = plugin.dock.cancel_button
                shown = plugin.dock.busy.isVisibleTo(plugin.dock) and button.isEnabled()
                label = plugin.dock.busy_label.text()
                if shown:
                    button.click()
                print(f"CANCEL {int(shown)} {label}", flush=True)
            elif do == "cancel_tasks":  # the user cancels the task in QGIS's task manager
                QgsApplication.taskManager().cancelAll()
            elif do == "new_project":
                project.clear()
            elif do == "busy":
                print(f"BUSY {plugin.server.waiting_for!r}", flush=True)
        for line in state["stdin"]:  # type: ignore[attr-defined]
            if line == "unload" and plugin.dock is not None:
                plugin.unload()
                print("UNLOADED", flush=True)
            elif line == "reload":  # what Plugin Reloader does
                plugin = reload_plugin(plugin)
                print(f"READY {plugin.server.port} {plugin.server.instance_name}", flush=True)
            elif line == "docks":
                from qgis.PyQt.QtWidgets import QDockWidget

                docks = iface.mainWindow().findChildren(QDockWidget, "McpForQgisDock")
                print(f"DOCKS {len(docks)}", flush=True)
            elif line == "ticks reset":
                beat.update(last=time.monotonic(), worst=0.0, count=0)
            elif line == "ticks":
                tick()  # a freeze that has just ended is measured now, not at the next tick
                print(f"TICKS {beat['worst'] * 1000:.0f} {beat['count']}", flush=True)
            elif line in ("waits off", "waits on"):  # the blocking path, for comparison
                from mcp_for_qgis_host import waiting

                if line == "waits off":
                    waiting.disable()
                else:
                    waiting.enable(abandoned=plugin.server.current_abandoned)
                print(f"WAITS {line[6:]}", flush=True)
            elif line == "connect cancel":
                state["connect"].stop_button.click()  # type: ignore[attr-defined]
            elif line == "quit":
                app.quit()
            elif line.startswith("connect "):  # the user runs "Connect an AI client"
                from mcp_for_qgis_host.desktop.dock import ConnectDialog

                dialog = ConnectDialog(plugin.server, window)
                dialog.command.setText(line[8:])
                dialog.show()
                dialog.run()  # what the Connect button does
                state["connect"] = dialog
                # 1: run() came back while the command still runs (it did not block).
                print(f"CONNECT started {int(getattr(dialog, 'running', False))}", flush=True)
        state["stdin"] = []
        dialog = state.get("connect")
        if dialog is not None and not getattr(dialog, "running", False):
            state["connect"] = None
            text = dialog.output.toPlainText()  # type: ignore[attr-defined]
            bar = getattr(dialog, "progress", None)
            shown = bar is not None and bar.isVisibleTo(dialog)
            print("CONNECT done " + json.dumps({"output": text, "progress": shown}), flush=True)
            dialog.close()  # type: ignore[attr-defined]

    # The GUI thread's heartbeat: the longest gap between two 20 ms ticks shows how long the
    # window was frozen ("ticks reset" / "ticks" on stdin).
    beat: dict[str, float] = {"last": time.monotonic(), "worst": 0.0, "count": 0}

    def tick() -> None:
        now = time.monotonic()
        beat["worst"] = max(beat["worst"], now - beat["last"])
        beat["last"] = now
        beat["count"] += 1

    heart = QTimer()
    heart.timeout.connect(tick)
    heart.start(20)

    ticker = QTimer()
    ticker.timeout.connect(answer_dialogs)
    ticker.timeout.connect(user_actions)
    ticker.start(100)

    left = Qt.MouseButton.LeftButton if hasattr(Qt, "MouseButton") else Qt.LeftButton
    right = Qt.MouseButton.RightButton if hasattr(Qt, "MouseButton") else Qt.RightButton

    def to_pixel(x: float, y: float) -> QPoint:
        p = canvas.getCoordinateTransform().transform(QgsPointXY(x, y))
        return QPoint(round(p.x()), round(p.y()))

    def play(capture: object) -> None:
        kind = capture.kind  # type: ignore[attr-defined]
        script = str(control().get("clicks", {}).get(kind, ""))
        if script == "cancel":
            capture.cancel()  # type: ignore[attr-defined]
        elif script == "close_bar":  # the user closes the request with the bar's own button
            bar.popWidget()
        elif script == "remove_layer":
            project.removeMapLayer(capture.layer.id())  # type: ignore[attr-defined]
        elif script.startswith("delay:"):
            QTimer.singleShot(int(float(script[6:]) * 1000), lambda: click(capture, kind))
        elif script != "ignore":
            click(capture, kind)

    def click(capture: object, kind: str) -> None:
        port = canvas.viewport()
        none = Qt.KeyboardModifier.NoModifier if hasattr(Qt, "KeyboardModifier") else Qt.NoModifier
        if kind == "rectangle":
            a, b = to_pixel(500100, 3000100), to_pixel(502800, 3001800)
            QTest.mousePress(port, left, none, a)
            QTest.mouseMove(port, b)
            QTest.mouseRelease(port, left, none, b)
            return
        points = {
            "point": [(501450, 3001450)],
            "points": [(500450, 3000450), (502450, 3002450)],
            "line": [(500000, 3000000), (502000, 3001000), (503000, 3003000)],
            "polygon": [(500000, 3000000), (503000, 3000000), (503000, 3002000)],
            "features": [(500450, 3000450), (501450, 3000450), (501450, 3000450),
                         (502450, 3001450)],
        }[kind]  # fmt: skip
        for x, y in points:
            QTest.mouseClick(port, left, none, to_pixel(x, y))
        if kind != "point":
            QTest.mouseClick(port, right, none, to_pixel(*points[-1]))

    plugin.registry._toolsets["ask"].started = play

    def reload_plugin(old: object) -> object:
        old.unload()  # type: ignore[attr-defined]
        for name in [n for n in sys.modules if n.startswith("mcp_for_qgis_desktop")]:
            del sys.modules[name]
        import mcp_for_qgis_desktop as shell

        new = shell.classFactory(iface)
        new.initGui()
        new.registry._toolsets["ask"].started = play
        return new

    # ---- lifecycle: "unload" / "quit" on stdin, or stdin closing, handled on the GUI thread
    def watch_stdin() -> None:
        for line in sys.stdin:
            state["stdin"].append(line.strip())  # type: ignore[attr-defined]
        state["stdin"].append("quit")  # type: ignore[attr-defined]

    threading.Thread(target=watch_stdin, daemon=True).start()
    print(f"READY {plugin.server.port} {plugin.server.instance_name}", flush=True)
    app.exec()
    if plugin.dock is not None:
        plugin.unload()
        print("UNLOADED", flush=True)
    sys.stdout.flush()
    # os._exit skips exitQgis, which is what deletes QGIS's Processing temp folder.
    from qgis.core import QgsProcessingUtils

    shutil.rmtree(QgsProcessingUtils.tempFolder(), ignore_errors=True)
    os._exit(0)  # skip interpreter teardown: Qt objects outliving QgsApplication can crash it


if __name__ == "__main__":
    sys.exit(main())
