# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Render one 3D view to a PNG. Run as a child process: ``python scene3d.py spec.json``.

QGIS draws 3D through OpenGL. Measured on QGIS 3.44 (docs/research/layout-atlas-themes-3d-
research.md): with the offscreen Qt platform the render waits forever; with a broken GLX
display the X error kills the process. So the host never renders 3D itself: it writes a spec,
runs this script under a virtual X display (Xvfb, software OpenGL) with a timeout, and reads
the image back.

The spec (JSON): crs (WKT), extent [xmin, ymin, xmax, ymax], dem (layer spec or null for flat
terrain), layers (layer specs draped on the terrain, top first), vertical_scale, azimuth (the
compass direction the viewer looks toward, degrees clockwise from north), pitch (0 looks
straight down, 90 at the horizon), distance (map units from the camera to the view centre),
center_z (elevation of the view centre, map units), width, height (pixels), background
(#rrggbb), out (PNG path). A layer spec: source, provider, name, qml (style), kind.

Prints one JSON line: {"ok": true, "seconds": ...} or {"ok": false, "error": "..."}.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any

#: The QGIS 3D camera's vertical field of view in degrees.
FOV_DEG = 45.0


def heading_for(azimuth: float) -> float:
    """QGIS camera heading for a compass azimuth.

    Measured: heading 0 looks north, heading 90 looks WEST (the heading turns anticlockwise),
    so the compass direction is the negative heading.
    """
    return (-azimuth) % 360.0


def _layer(spec: dict[str, Any]) -> Any:
    from qgis.core import QgsRasterLayer, QgsVectorLayer
    from qgis.PyQt.QtXml import QDomDocument

    cls = QgsRasterLayer if spec["kind"] == "raster" else QgsVectorLayer
    layer = cls(spec["source"], spec["name"], spec["provider"])
    if not layer.isValid():
        raise RuntimeError(f"layer '{spec['name']}' did not load in the 3D renderer")
    if spec.get("qml"):
        doc = QDomDocument()
        doc.setContent(spec["qml"])
        layer.importNamedStyle(doc)
    return layer


def _terrain(settings: Any, dem: Any, crs: Any, project: Any, vertical_scale: float) -> None:
    import qgis._3d as q3d

    if dem is None:
        if hasattr(q3d, "QgsFlatTerrainSettings") and hasattr(settings, "setTerrainSettings"):
            settings.setTerrainSettings(q3d.QgsFlatTerrainSettings())
        else:  # QGIS < 3.42
            gen = q3d.QgsFlatTerrainGenerator()
            gen.setCrs(crs)
            settings.setTerrainGenerator(gen)
        return
    if hasattr(q3d, "QgsDemTerrainSettings") and hasattr(settings, "setTerrainSettings"):
        terrain = q3d.QgsDemTerrainSettings()
        terrain.setLayer(dem)
        terrain.setResolution(64)
        terrain.setVerticalScale(vertical_scale)
        terrain.setMaximumScreenError(1.5)
        settings.setTerrainSettings(terrain)
    else:  # QGIS < 3.42
        gen = q3d.QgsDemTerrainGenerator()
        gen.setCrs(crs, project.transformContext())
        gen.setLayer(dem)
        gen.setResolution(64)
        settings.setTerrainGenerator(gen)
        settings.setTerrainVerticalScale(vertical_scale)
        settings.setMaxTerrainScreenError(1.5)


def render(spec: dict[str, Any]) -> float:
    """Draw the scene described by ``spec`` to ``spec["out"]``; return the seconds taken."""
    import qgis._3d as q3d
    from qgis.core import (
        Qgis,
        QgsCoordinateReferenceSystem,
        QgsLayoutExporter,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsPrintLayout,
        QgsProject,
        QgsRectangle,
        QgsVector3D,
    )
    from qgis.PyQt.QtGui import QColor

    project = QgsProject.instance()
    crs = QgsCoordinateReferenceSystem.fromWkt(spec["crs"])
    project.setCrs(crs)
    dem = _layer(spec["dem"]) if spec.get("dem") else None
    layers = [_layer(s) for s in spec["layers"]]
    project.addMapLayers([*layers, *([dem] if dem is not None else [])])

    settings = q3d.Qgs3DMapSettings()
    settings.setCrs(crs)
    settings.setTransformContext(project.transformContext())
    extent = QgsRectangle(*spec["extent"])
    settings.setExtent(extent)
    settings.setLayers(layers)
    settings.setBackgroundColor(QColor(spec["background"]))
    _terrain(settings, dem, crs, project, float(spec["vertical_scale"]))

    width, height = int(spec["width"]), int(spec["height"])
    dpi = 96.0
    mm = Qgis.LayoutUnit.Millimeters
    layout = QgsPrintLayout(project)
    layout.initializeDefaults()
    page = layout.pageCollection().page(0)
    page.setPageSize(QgsLayoutSize(width * 25.4 / dpi, height * 25.4 / dpi, mm))
    item = q3d.QgsLayoutItem3DMap(layout)
    layout.addLayoutItem(item)
    item.attemptMove(QgsLayoutPoint(0, 0, mm))
    item.attemptResize(QgsLayoutSize(width * 25.4 / dpi, height * 25.4 / dpi, mm))
    item.setFrameEnabled(False)
    item.setBackgroundColor(QColor(spec["background"]))
    item.setMapSettings(settings)

    centre = extent.center()
    world = QgsVector3D(centre.x(), centre.y(), float(spec["center_z"]))
    if hasattr(settings, "mapToWorldCoordinates"):
        world = settings.mapToWorldCoordinates(world)
    pose = q3d.QgsCameraPose()
    pose.setCenterPoint(world)
    pose.setDistanceFromCenterPoint(float(spec["distance"]))
    pose.setPitchAngle(float(spec["pitch"]))
    pose.setHeadingAngle(heading_for(float(spec["azimuth"])))
    item.setCameraPose(pose)

    exporter = QgsLayoutExporter(layout)
    image_settings = QgsLayoutExporter.ImageExportSettings()
    image_settings.dpi = dpi
    started = time.monotonic()
    status = exporter.exportToImage(spec["out"], image_settings)
    if status != QgsLayoutExporter.ExportResult.Success:
        raise RuntimeError(f"export failed ({status}): {exporter.errorMessage()}")
    return time.monotonic() - started


def main() -> int:
    """Render the spec named on the command line; print the JSON report."""
    from qgis.core import QgsApplication

    from orogen_qgis.runtime import _select_profile

    with open(sys.argv[1], encoding="utf-8") as fh:
        spec = json.load(fh)
    _select_profile()  # the host's QGIS profile, never QGIS's own default
    app = QgsApplication([], True)
    app.initQgis()
    try:
        seconds = render(spec)
        print(json.dumps({"ok": True, "seconds": round(seconds, 2)}), flush=True)
        return 0
    except Exception as exc:  # report every failure to the host as one line
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), flush=True)
        return 1
    finally:
        app.exitQgis()


if __name__ == "__main__":
    sys.exit(main())
