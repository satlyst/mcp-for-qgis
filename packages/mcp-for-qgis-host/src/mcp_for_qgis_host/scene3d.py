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
from pathlib import Path
from typing import Any

#: The QGIS 3D camera's vertical field of view in degrees.
FOV_DEG = 45.0

#: Samples per side when checking that a render drew something.
BLANK_GRID = 40


class GLUnavailableError(RuntimeError):
    """The render finished but drew nothing: this OpenGL cannot draw QGIS 3D scenes."""


def blank_reason(path: str, background: str) -> str | None:
    """Why the image at ``path`` holds no scene, or None if something was drawn.

    Without an OpenGL that Qt 3D can use (a server or virtual machine with no graphics driver:
    on Windows only the GDI software OpenGL 1.1), QGIS still writes an image: the background
    alone. A scene always has terrain, so an image of one colour that is the background, black
    or transparent is empty. One colour that is none of these is a legitimate view (the
    terrain filling the frame) and passes.
    """
    from qgis.PyQt.QtGui import QColor, QImage

    image = QImage(path)
    if image.isNull():
        return "the image could not be read"
    w, h = image.width(), image.height()
    seen = {
        image.pixel(x, y)
        for x in range(0, w, max(1, w // BLANK_GRID))
        for y in range(0, h, max(1, h // BLANK_GRID))
    }
    if len(seen) != 1:
        return None
    only = QColor.fromRgba(seen.pop())
    empty = {QColor(background).rgb(), QColor(0, 0, 0).rgb()}
    if only.alpha() == 0 or only.rgb() in empty:
        return f"every pixel is {only.name()}"
    return None


#: Qt 3D, which draws QGIS 3D views, needs this OpenGL (core profile) version.
GL_NEEDED = (3, 3)


def opengl_version() -> tuple[int, int] | None:
    """The OpenGL version this computer gives for a 3.3 core profile request.

    ``(0, 0)`` when no context can be made at all; None when it could not be found out (then
    nothing is refused on its account). A computer without a graphics driver answers below
    3.3 (CI's Windows runner: 2.0), and Qt 3D then draws nothing.
    """
    try:
        from qgis.PyQt.QtGui import QOpenGLContext, QSurfaceFormat

        from mcp_for_qgis_host.compat import enum

        fmt = QSurfaceFormat()
        fmt.setVersion(*GL_NEEDED)
        fmt.setProfile(enum(QSurfaceFormat, "OpenGLContextProfile", "CoreProfile"))
        context = QOpenGLContext()
        context.setFormat(fmt)
        if not context.create():
            return (0, 0)
        got = context.format()
        return (int(got.majorVersion()), int(got.minorVersion()))
    except Exception:  # diagnostics only: never stop a render on our own failure
        return None


def describe_gl(version: tuple[int, int] | None) -> str:
    """``OpenGL 2.0``, or what is known when there is no version."""
    if version is None:
        return "OpenGL version unknown"
    if version == (0, 0):
        return "no OpenGL context could be created"
    return f"OpenGL {version[0]}.{version[1]}"


def check_opengl() -> None:
    """Refuse before rendering when this computer's OpenGL is known to be too old.

    Raises:
        GLUnavailableError: The OpenGL version is below ``GL_NEEDED``.
    """
    version = opengl_version()
    if version is not None and version < GL_NEEDED:
        raise GLUnavailableError(
            f"this computer's OpenGL ({describe_gl(version)}) cannot draw QGIS 3D scenes, "
            f"which need OpenGL {GL_NEEDED[0]}.{GL_NEEDED[1]}"
        )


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


def _terrain(settings: Any, dem: Any, crs: Any, project: Any, *, vertical_scale: float,
             extent: Any) -> None:  # fmt: skip
    import qgis._3d as q3d

    if hasattr(q3d, "QgsDemTerrainSettings") and hasattr(settings, "setTerrainSettings"):
        if dem is None:
            settings.setTerrainSettings(q3d.QgsFlatTerrainSettings())
            return
        terrain = q3d.QgsDemTerrainSettings()
        terrain.setLayer(dem)
        terrain.setResolution(64)
        terrain.setVerticalScale(vertical_scale)
        terrain.setMaximumScreenError(1.5)
        settings.setTerrainSettings(terrain)
        return
    _terrain_from_xml(settings, dem, crs, project, vertical_scale=vertical_scale, extent=extent)


def _terrain_from_xml(settings: Any, dem: Any, crs: Any, project: Any, *,
                      vertical_scale: float, extent: Any) -> None:  # fmt: skip
    """Set the terrain through the settings' XML (QGIS < 3.42).

    QGIS 3.40 exposes no terrain setter to Python, but ``readXml`` builds the DEM terrain
    generator from ``<terrain><generator type="dem" layer=...>``. The XML is written here
    from scratch: a new settings object has no generator yet, and its ``writeXml`` crashes
    (measured on 3.40). ``readXml`` drops the default lights unless the XML lists them, so
    they are copied back.
    """
    from qgis.core import QgsReadWriteContext
    from qgis.PyQt.QtXml import QDomDocument

    lights = [light.clone() for light in settings.lightSources()]
    doc = QDomDocument()
    root = doc.createElement("qgis3d")
    doc.appendChild(root)
    centre = extent.center()
    origin = doc.createElement("origin")
    for key, value in (("x", centre.x()), ("y", centre.y()), ("z", 0.0)):
        origin.setAttribute(key, repr(float(value)))
    root.appendChild(origin)
    box = doc.createElement("extent")
    for key, value in (("xMin", extent.xMinimum()), ("yMin", extent.yMinimum()),
                       ("xMax", extent.xMaximum()), ("yMax", extent.yMaximum())):  # fmt: skip
        box.setAttribute(key, repr(float(value)))
    root.appendChild(box)
    crs_elem = doc.createElement("crs")
    crs.writeXml(crs_elem, doc)
    root.appendChild(crs_elem)
    terrain = doc.createElement("terrain")
    for key, value in (("exaggeration", str(vertical_scale)), ("max-terrain-error", "1.5"),
                       ("terrain-rendering-enabled", "1"), ("texture-size", "512")):  # fmt: skip
        terrain.setAttribute(key, value)
    generator = doc.createElement("generator")
    if dem is None:
        generator.setAttribute("type", "flat")
    else:
        generator.setAttribute("type", "dem")
        generator.setAttribute("layer", dem.id())
        generator.setAttribute("resolution", "64")
        generator.setAttribute("skirt-height", "10")
    terrain.appendChild(generator)
    root.appendChild(terrain)
    settings.readXml(root, QgsReadWriteContext())
    settings.resolveReferences(project)
    if lights and hasattr(settings, "setLightSources"):
        settings.setLightSources(lights)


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
    _terrain(
        settings, dem, crs, project, vertical_scale=float(spec["vertical_scale"]), extent=extent
    )
    settings.setLayers(layers)  # after the terrain: the XML route resets the layers
    settings.setBackgroundColor(QColor(spec["background"]))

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
    seconds = time.monotonic() - started
    empty = blank_reason(spec["out"], spec["background"])
    if empty:
        Path(spec["out"]).unlink(missing_ok=True)  # never leave an empty view to be used
        raise GLUnavailableError(
            f"the 3D view came out empty ({empty}): this computer's OpenGL "
            f"({describe_gl(opengl_version())}) cannot draw QGIS 3D scenes, which need "
            f"OpenGL {GL_NEEDED[0]}.{GL_NEEDED[1]}"
        )
    return seconds


def main() -> int:
    """Render the spec named on the command line; print the JSON report."""
    import faulthandler

    from qgis.core import QgsApplication

    faulthandler.enable()  # a crash inside QGIS/OpenGL prints the Python stack for the host

    from mcp_for_qgis_host.runtime import _select_profile

    with open(sys.argv[1], encoding="utf-8") as fh:
        spec = json.load(fh)
    _select_profile()  # the host's QGIS profile, never QGIS's own default
    app = QgsApplication([], True)
    app.initQgis()
    try:
        check_opengl()  # before any work: a too-old OpenGL draws nothing, or garbage
        seconds = render(spec)
        print(json.dumps({"ok": True, "seconds": round(seconds, 2)}), flush=True)
        return 0
    except GLUnavailableError as exc:
        print(json.dumps({"ok": False, "code": "gl_unavailable", "error": str(exc)}), flush=True)
        return 1
    except Exception as exc:  # report every failure to the host as one line
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), flush=True)
        return 1
    finally:
        app.exitQgis()


if __name__ == "__main__":
    sys.exit(main())
