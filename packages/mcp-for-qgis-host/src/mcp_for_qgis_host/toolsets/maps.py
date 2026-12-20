# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Map toolset: render layers to an image the agent can look at.

Rendering is stateless (no canvas): every call draws exactly the layers asked for, as they are
now. The stress benchmark found a stale canvas behind a wrong map, so the result lists what was
drawn and warns when the image is blank or a layer lies outside the extent.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_host.describe import Extent, crs_info, extent_of
from mcp_for_qgis_host.paths import writable_target
from mcp_for_qgis_host.refs import CrsRef, FileOut, LayerRef, read_rectangle, transform_box
from mcp_for_qgis_host.toolsets.layers import resolve_layer
from mcp_for_qgis_host.toolsets.project import parse_crs
from mcp_for_qgis_protocol import Image, Severity, ToolError, ToolResult, Toolset, tool

#: Largest image side rendered (pixels).
MAX_SIDE = 4096
#: Longest side of the image sent to the model; larger renders are downscaled for it.
MODEL_SIDE = 1568
#: Distinct colours below which a render is reported as (nearly) blank.
BLANK_SAMPLE = 64
#: Dots per inch a render accepts (0 draws nothing, a negative value gives a negative scale).
DPI_RANGE = (10, 2400)
#: Space around an extent worked out from layers (fraction of the longer side).
EXTENT_PAD = 0.03


@dataclass
class RenderedLayer:
    """A layer as drawn."""

    id: str
    name: str
    kind: str
    in_extent: bool


@dataclass
class RenderInfo:
    """What was rendered.

    Args:
        width: Image width in pixels.
        height: Image height in pixels.
        extent: Extent shown (may be wider than requested, to keep the aspect ratio).
        crs: CRS of the map.
        scale: Map scale denominator at ``dpi`` (1:scale).
        dpi: Dots per inch used for the scale.
        layers: Layers drawn, top first.
        path: File the full-size image was saved to, if any.
        image_sent: Size of the image sent to the model (it may be downscaled).
    """

    width: int
    height: int
    extent: Extent | None
    crs: Any
    scale: float
    dpi: int
    layers: list[RenderedLayer] = field(default_factory=list)
    path: str | None = None
    image_sent: list[int] = field(default_factory=list)


@dataclass
class Render3DInfo:
    """A 3D view.

    Args:
        width: Image width in pixels.
        height: Image height in pixels.
        crs: CRS of the scene.
        extent: Area shown as terrain, in the scene CRS.
        dem: Terrain layer, or None for flat terrain.
        layers: Layers draped on the terrain, top first.
        azimuth: Compass direction the view looks toward (degrees clockwise from north).
        pitch: Tilt: 0 looks straight down, 90 at the horizon.
        distance: Camera distance from the view centre, in map units.
        vertical_scale: Terrain height exaggeration.
        center_elevation: Elevation of the view centre (mean DEM value), in DEM units.
        seconds: Render time.
        path: File the image was saved to, if any.
        image_sent: Size of the image sent to the model.
    """

    width: int
    height: int
    crs: Any
    extent: Extent | None
    dem: str | None
    layers: list[str]
    azimuth: float
    pitch: float
    distance: float
    vertical_scale: float
    center_elevation: float
    seconds: float
    path: str | None = None
    image_sent: list[int] = field(default_factory=list)


class MapToolset(Toolset):
    """Render maps to images."""

    name = "map"
    description = "Render layers to an image the agent can look at (or save as PNG/JPEG)."

    @tool(read_only=True)
    def render(
        self,
        layers: list[LayerRef] | None = None,
        *,
        theme: str | None = None,
        extent: dict[str, Any] | str | None = None,
        crs: CrsRef | None = None,
        width: int = 1024,
        height: int | None = None,
        background: str = "#ffffff",
        dpi: int = 96,
        image_format: Literal["png", "jpeg"] = "png",
        path: FileOut | None = None,
        overwrite: bool = False,
    ) -> ToolResult[RenderInfo]:
        """Render layers to an image and look at it.

        Draws the current state of the layers with their current styles. Use it to check a
        result by eye: catchment shape, classification, whether layers line up.

        Args:
            layers: Layer names or ids, top first. Default: the visible layers in layer-tree
                order.
            theme: Draw a map theme (themes.create): its layers with its styles, whatever the
                project shows now.
            extent: ``{"xmin", "ymin", "xmax", "ymax", "crs"?}``, a layer name/id, or a bookmark
                name. Default: all rendered layers.
            crs: Map CRS (e.g. EPSG:32644). Default: the project CRS.
            width: Image width in pixels (16 to 4096).
            height: Image height in pixels. Default: follows the extent's shape.
            background: Background colour (#rrggbb, or "transparent").
            dpi: Dots per inch (10 to 2400): sets the reported scale and the size of symbols
                and text, which are in millimetres.
            image_format: png (sharp, larger) or jpeg (smaller, for imagery).
            path: Also save the full-size image here (absolute .png/.jpg path).
            overwrite: Allow replacing an existing file at ``path``.
        """
        from qgis.core import QgsProject

        project = QgsProject.instance()
        overrides: dict[str, str] = {}
        if theme and layers:
            raise ToolError("Give layers or theme, not both.", code="invalid_arguments")
        if theme:
            from mcp_for_qgis_host.toolsets.views import theme_layers

            targets, overrides = theme_layers(theme)
        else:
            targets = [resolve_layer(r) for r in layers] if layers else _visible_layers(project)
        if not targets:
            raise ToolError(
                "There is nothing to render: no layers were given and none are visible.",
                code="invalid_arguments",
                hint="Add a layer with layers.add, or pass layers=[...].",
            )
        if not DPI_RANGE[0] <= dpi <= DPI_RANGE[1]:
            raise ToolError(
                f"dpi must be {DPI_RANGE[0]} to {DPI_RANGE[1]}.", code="invalid_arguments"
            )
        dest = _map_crs(crs, project, targets)
        rect = _extent(extent, dest, targets, project)
        if not 16 <= width <= MAX_SIDE:
            raise ToolError(f"width must be 16 to {MAX_SIDE} pixels.", code="invalid_arguments")
        if height is None:
            ratio = rect.height() / rect.width() if rect.width() > 0 else 1.0
            height = max(16, min(MAX_SIDE, round(width * ratio)))
        elif not 16 <= height <= MAX_SIDE:
            raise ToolError(f"height must be 16 to {MAX_SIDE} pixels.", code="invalid_arguments")
        target = None
        if path:
            target = writable_target(
                path, suffixes=(".png", ".jpg", ".jpeg"), overwrite=overwrite, what="image"
            )

        result: ToolResult[RenderInfo] = ToolResult()
        settings = _settings(
            project, targets, dest, rect, width=width, height=height, dpi=dpi, background=background
        )
        if overrides:
            settings.setLayerStyleOverrides(overrides)
        image, errors = _draw(settings)
        for err in errors[:10]:
            result.warn("render_error", err, Severity.WARNING)

        drawn = _drawn_layers(targets, settings, result)
        colour = _single_colour(image)
        if colour is not None and colour == settings.backgroundColor().rgba():
            result.warn(
                "blank_render",
                "Nothing visible was drawn: the image is only background. Layers may lie "
                "outside the extent, be empty, or be styled transparent.",
                Severity.WARNING,
            )
        elif colour is not None:
            result.warn(
                "uniform_render",
                "The whole image is one colour: an opaque layer (such as a polygon fill) "
                "covers the entire view. Zoom out, reorder layers or style it hollow.",
                Severity.INFO,
            )
        if target is not None:
            save_fmt = "JPG" if target.suffix.lower() in (".jpg", ".jpeg") else "PNG"
            if not image.save(str(target), save_fmt):
                raise ToolError(f"Could not write the image to '{target}'.", code="write_failed")

        sent = _scaled(image, MODEL_SIDE)
        data = _encode(sent, image_format)
        result.images.append(Image(data, "image/png" if image_format == "png" else "image/jpeg"))
        visible = settings.visibleExtent()
        result.data = RenderInfo(
            width=width,
            height=height,
            extent=extent_of(visible, dest),
            crs=crs_info(dest),
            scale=round(settings.scale(), 1),
            dpi=dpi,
            layers=drawn,
            path=str(target) if target else None,
            image_sent=[sent.width(), sent.height()],
        )
        return result

    @tool(read_only=True, open_world=True)
    def render_3d(
        self,
        dem: LayerRef | None = None,
        *,
        layers: list[LayerRef] | None = None,
        extent: dict[str, Any] | str | None = None,
        crs: CrsRef | None = None,
        azimuth: float = 0.0,
        pitch: float = 45.0,
        distance: float | None = None,
        vertical_scale: float = 1.0,
        width: int = 1200,
        height: int = 800,
        background: str = "#ffffff",
        path: FileOut | None = None,
        overwrite: bool = False,
        timeout: float = 180.0,
    ) -> ToolResult[Render3DInfo]:
        """Render a 3D view: layers draped over DEM terrain, seen from a tilted camera.

        For a look at relief, a valley or a flood extent in perspective. The view centre is
        the middle of the extent at the DEM's mean height; the default distance fits the
        whole extent. Runs QGIS 3D in a separate process (software OpenGL under Xvfb on a
        server), so it takes a few seconds.

        Args:
            dem: Raster for the terrain heights (default: flat terrain).
            layers: Layers draped on the terrain, top first (default: the visible layers,
                with the DEM under them). The terrain shows only where these draw: include a
                raster (the DEM or a basemap) for a full surface.
            extent: Area to show: ``{"xmin","ymin","xmax","ymax","crs"?}``, a layer or a
                bookmark (default: the DEM's extent).
            crs: Projected scene CRS (default: the project CRS).
            azimuth: Compass direction the view looks toward: 0 looks north (north at the
                top, far side), 90 looks east.
            pitch: Camera tilt: 0 looks straight down, 60-75 is a low oblique view.
            distance: Camera distance from the view centre, in map units (default: fits the
                extent).
            vertical_scale: Height exaggeration (1 = true relief; 2-3 helps gentle terrain).
            width: Image width in pixels (64 to 4096).
            height: Image height in pixels.
            background: Sky colour (#rrggbb).
            path: Also save the image here (absolute .png path).
            overwrite: Allow replacing an existing file at ``path``.
            timeout: Seconds to wait for the render (at most 600).
        """
        return _render_3d(locals())


def _check_3d(args: dict[str, Any]) -> tuple[int, int, float, float]:
    from qgis.PyQt.QtGui import QColor

    width, height = int(args["width"]), int(args["height"])
    for label, value in (("width", width), ("height", height)):
        if not 64 <= value <= MAX_SIDE:
            raise ToolError(f"{label} must be 64 to {MAX_SIDE} pixels.", code="invalid_arguments")
    pitch, vscale = float(args["pitch"]), float(args["vertical_scale"])
    if not 0 <= pitch <= 89:
        raise ToolError("pitch must be 0 (straight down) to 89 degrees.", code="invalid_arguments")
    if not 0 < vscale <= 100:
        raise ToolError("vertical_scale must be above 0 and at most 100.", code="invalid_arguments")
    if not QColor(str(args["background"])).isValid():
        raise ToolError(f"background '{args['background']}' is not a colour (#rrggbb).",
                        code="invalid_arguments")  # fmt: skip
    return width, height, pitch, vscale


def _render_3d(args: dict[str, Any]) -> ToolResult[Render3DInfo]:
    import shutil as _shutil

    from qgis.core import QgsProject, QgsRasterLayer
    from qgis.PyQt.QtGui import QImage

    from mcp_for_qgis_host import view3d

    project = QgsProject.instance()
    width, height, pitch, vscale = _check_3d(args)
    dem = resolve_layer(args["dem"]) if args.get("dem") else None
    if dem is not None and not isinstance(dem, QgsRasterLayer):
        raise ToolError(f"'{dem.name()}' is not a raster: the terrain needs a DEM.",
                        code="invalid_arguments")  # fmt: skip
    refs = args.get("layers")
    draped = [resolve_layer(r) for r in refs] if refs else _visible_layers(project)
    added_dem = False
    if dem is not None and not refs and all(lyr.id() != dem.id() for lyr in draped):
        # the terrain is drawn only where draped layers draw: keep the DEM as its surface
        draped.append(dem)
        added_dem = True
    if not draped and dem is None:
        raise ToolError("Nothing to show: give dem and/or layers.", code="invalid_arguments")
    dest = _map_crs(args.get("crs"), project, [d for d in (dem, *draped) if d is not None])
    if dest.isGeographic():
        raise ToolError(
            f"3D views need a projected CRS; {dest.authid()} is in degrees.",
            code="invalid_crs",
            hint="Pass crs (e.g. the UTM zone from crs.suggest_projected).",
        )
    extent = args.get("extent")
    if extent is None and dem is not None:
        rect = _transform(dem.extent(), dem.crs(), dest, project)
    else:
        rect = _extent(extent, dest, draped, project)
    target = None
    if args.get("path"):
        target = writable_target(
            args["path"], suffixes=(".png",), overwrite=bool(args.get("overwrite")), what="image"
        )
    result: ToolResult[Render3DInfo] = ToolResult()
    elevation = view3d.mean_elevation(dem, rect, dest) if dem is not None else 0.0
    distance = (
        float(args["distance"])
        if args.get("distance")
        else view3d.camera_distance(rect, width, height)
    )
    if distance <= 0:
        raise ToolError("distance must be positive.", code="invalid_arguments")
    folder = view3d.scratch()
    try:
        out = folder / "view.png"
        spec = {
            "crs": dest.toWkt(),
            "extent": [rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum()],
            "dem": view3d.layer_spec(dem, folder) if dem is not None else None,
            "layers": [view3d.layer_spec(lyr, folder) for lyr in draped],
            "vertical_scale": vscale,
            "azimuth": float(args["azimuth"]) % 360.0,
            "pitch": pitch,
            "distance": distance,
            "center_z": elevation * vscale,
            "width": width,
            "height": height,
            "background": args["background"],
            "out": str(out),
        }
        used = [lyr for lyr in (dem, *draped) if lyr is not None]
        seconds = view3d.run(spec, folder, float(args["timeout"]), used)
        image = QImage(str(out))
        if image.isNull():
            raise ToolError("The 3D render wrote no image.", code="render_failed")
        if target is not None:
            _shutil.copyfile(out, target)
    finally:
        _shutil.rmtree(folder, ignore_errors=True)
    colour = _single_colour(image)
    if colour is not None:
        result.warn(
            "blank_render",
            "The 3D view is a single colour: the camera may look past the terrain (check "
            "distance, pitch and extent) or the draped layers draw nothing there.",
            Severity.WARNING,
        )
    if added_dem:
        result.warn(
            "dem_draped",
            "The DEM is hidden in the project; it was draped under the visible layers so the "
            "terrain has a surface.",
            Severity.INFO,
        )
    if not any(isinstance(lyr, QgsRasterLayer) for lyr in draped):
        result.warn(
            "terrain_transparent",
            "No raster is draped, so the terrain shows only where the vector layers draw. Add "
            "the DEM or a basemap to layers for a surface.",
            Severity.INFO,
        )
    sent = _scaled(image, MODEL_SIDE)
    result.images.append(Image(_encode(sent, "png"), "image/png"))
    result.data = Render3DInfo(
        width=width,
        height=height,
        crs=crs_info(dest),
        extent=extent_of(rect, dest),
        dem=dem.name() if dem is not None else None,
        layers=[lyr.name() for lyr in draped],
        azimuth=spec["azimuth"],
        pitch=pitch,
        distance=round(distance, 1),
        vertical_scale=vscale,
        center_elevation=round(elevation, 2),
        seconds=seconds,
        path=str(target) if target else None,
        image_sent=[sent.width(), sent.height()],
    )
    return result


def _visible_layers(project: Any) -> list[Any]:
    root = project.layerTreeRoot()
    return [lyr for lyr in root.checkedLayers() if lyr is not None and lyr.isValid()]


def _map_crs(crs: CrsRef | None, project: Any, layers: list[Any]) -> Any:
    if crs:
        return parse_crs(crs)
    if project.crs().isValid():
        return project.crs()
    for layer in layers:
        if layer.crs().isValid():
            return layer.crs()
    raise ToolError(
        "No map CRS: the project has none and neither do the layers.",
        code="invalid_crs",
        hint="Pass crs, or set one with project.set_crs.",
    )


def _transform(rect: Any, src: Any, dest: Any, project: Any, what: str = "extent") -> Any:
    return transform_box(rect, src, dest, what=what)


def _extent(extent: Any, dest: Any, layers: list[Any], project: Any) -> Any:
    """The extent to show, in ``dest``.

    A box or a bookmark is shown exactly as given. An extent taken from layers gets a little
    space around it, so features on the edge are not cut. A dimension of zero size (a point,
    a straight horizontal or vertical line) is always given room: it cannot be drawn otherwise.
    """
    from qgis.core import QgsRectangle

    exact = True
    if isinstance(extent, dict):
        rect, given = read_rectangle(extent)
        src = parse_crs(given) if given else dest
        rect = _transform(rect, src, dest, project)
    elif isinstance(extent, str):
        from mcp_for_qgis_host.toolsets.views import named_extent

        rect = named_extent(extent, dest)  # a layer or a bookmark
        exact = not _is_layer(extent)
    else:
        exact = False
        rect = QgsRectangle()
        for layer in layers:
            part = _transform(layer.extent(), layer.crs(), dest, project,
                              f"extent of layer '{layer.name()}'")  # fmt: skip
            if not part.isNull():  # a single point has an extent too (of no size)
                if rect.isNull():
                    rect = QgsRectangle(part)
                else:
                    rect.combineExtentWith(part)
    if rect.isNull() or not all(
        math.isfinite(v)
        for v in (rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
    ):
        raise ToolError(
            "Could not work out an extent to render.",
            code="invalid_arguments",
            hint="Pass extent explicitly.",
        )
    width, height = rect.width(), rect.height()
    pad = max(width, height) * EXTENT_PAD
    if width == 0 and height == 0:  # a single point: show some space around it
        rect.grow(0.001 if dest.isGeographic() else 50.0)
    elif not exact:
        rect.grow(pad)
    elif width == 0:  # a vertical line: room across it only, the length stays as asked
        rect.setXMinimum(rect.xMinimum() - pad)
        rect.setXMaximum(rect.xMaximum() + pad)
    elif height == 0:
        rect.setYMinimum(rect.yMinimum() - pad)
        rect.setYMaximum(rect.yMaximum() + pad)
    return rect


def _is_layer(name: str) -> bool:
    try:
        resolve_layer(name)
    except ToolError:
        return False
    return True


def _settings(
    project: Any,
    layers: list[Any],
    dest: Any,
    rect: Any,
    *,
    width: int,
    height: int,
    dpi: int,
    background: str,
) -> Any:
    from qgis.core import QgsMapSettings
    from qgis.PyQt.QtCore import QSize
    from qgis.PyQt.QtGui import QColor

    settings = QgsMapSettings()
    settings.setLayers(layers)
    settings.setDestinationCrs(dest)
    settings.setTransformContext(project.transformContext())
    settings.setEllipsoid(project.ellipsoid())
    settings.setOutputSize(QSize(width, height))
    settings.setOutputDpi(dpi)
    settings.setExtent(rect)
    color = QColor(0, 0, 0, 0) if background == "transparent" else QColor(background)
    if not color.isValid():
        raise ToolError(
            f"background '{background}' is not a colour (use #rrggbb or 'transparent').",
            code="invalid_arguments",
        )
    settings.setBackgroundColor(color)
    set_expression_context(settings, project)
    return settings


def set_expression_context(settings: Any, project: Any) -> None:
    """Give a render the variables the map canvas has: global, project and map settings.

    Without them ``@map_scale``, ``@project_crs`` and the user's project variables are NULL, so
    a rule filter or data-defined property that uses one draws nothing. Call it after the
    extent, size and CRS are set (the map variables are read from them).
    """
    from qgis.core import QgsExpressionContext, QgsExpressionContextUtils

    context = QgsExpressionContext()
    context.appendScope(QgsExpressionContextUtils.globalScope())
    context.appendScope(QgsExpressionContextUtils.projectScope(project))
    context.appendScope(QgsExpressionContextUtils.mapSettingsScope(settings))
    settings.setExpressionContext(context)


def _draw(settings: Any) -> tuple[Any, list[str]]:
    from qgis.core import QgsMapRendererSequentialJob

    job = QgsMapRendererSequentialJob(settings)
    wait_for_render(job, settings)
    errors = [f"{e.layerID}: {e.message}" for e in job.errors()]
    return job.renderedImage(), errors


def wait_for_render(job: Any, settings: Any) -> None:
    """Start a map render job and wait for it; in QGIS Desktop without freezing the window.

    The job draws on its own threads either way. Only the wait differs: an event loop
    (:mod:`mcp_for_qgis_host.waiting`) instead of ``waitForFinished``, which blocked the GUI thread.

    Raises:
        ToolError: In QGIS Desktop, ``cancelled``, ``layer_removed`` or ``project_closed`` if
            that happened while the map was drawn.
    """
    from mcp_for_qgis_host import waiting

    if not waiting.responsive():
        job.start()
        job.waitForFinished()
        return
    with waiting.Wait(
        "the map render",
        layers=settings.layers(),
        cancel=job.cancelWithoutBlocking,
        block=job.waitForFinished,
    ) as wait:
        job.finished.connect(wait.done)
        job.start()
        wait.run()


def _drawn_layers(layers: list[Any], settings: Any, result: ToolResult[Any]) -> list[RenderedLayer]:
    from mcp_for_qgis_host.describe import layer_kind

    visible = settings.visibleExtent()
    drawn = []
    for layer in layers:
        if not layer.isValid():
            result.warn(
                "invalid_layer",
                f"'{layer.name()}' is invalid (QGIS cannot read its data source), so it is not "
                "drawn.",
                Severity.WARNING,
                layer=layer.name(),
            )
            drawn.append(RenderedLayer(layer.id(), layer.name(), layer_kind(layer), False))
            continue
        rect = settings.layerExtentToOutputExtent(layer, layer.extent())
        inside = rect.intersects(visible) if not rect.isNull() else False
        if not inside:
            result.warn(
                "layer_outside_extent",
                f"'{layer.name()}' lies outside the rendered extent, so it does not appear.",
                Severity.WARNING,
                layer=layer.name(),
            )
        drawn.append(RenderedLayer(layer.id(), layer.name(), layer_kind(layer), inside))
    return drawn


def _single_colour(image: Any) -> int | None:
    """The colour (ARGB) of a grid of sample pixels if they are all the same, else None."""
    w, h = image.width(), image.height()
    first = None
    for i in range(BLANK_SAMPLE):
        for j in range(BLANK_SAMPLE):
            x = min(w - 1, int((i + 0.5) * w / BLANK_SAMPLE))
            y = min(h - 1, int((j + 0.5) * h / BLANK_SAMPLE))
            px = image.pixel(x, y)
            if first is None:
                first = (px, x, y)
            elif px != first[0]:
                return None
    if first is None:
        return None
    return int(image.pixelColor(first[1], first[2]).rgba())  # unpremultiplied, like QColor


def _scaled(image: Any, side: int) -> Any:
    from qgis.PyQt.QtCore import Qt

    if max(image.width(), image.height()) <= side:
        return image
    return image.scaled(
        side,
        side,
        enum(Qt, "AspectRatioMode", "KeepAspectRatio"),
        enum(Qt, "TransformationMode", "SmoothTransformation"),
    )


#: Images from this many pixels on are encoded off the GUI thread in QGIS Desktop (a PNG of
#: 2.5 million pixels takes about 0.4 s; small ones are faster than the hand-over).
ENCODE_IN_THREAD_PX = 500_000


def _encode(image: Any, image_format: str) -> bytes:
    from mcp_for_qgis_host import waiting

    if image.width() * image.height() < ENCODE_IN_THREAD_PX:
        return _encode_now(image, image_format)
    # A QImage may be used from any one thread at a time; nothing else touches it meanwhile.
    return waiting.in_thread("the image encoding", lambda: _encode_now(image, image_format))


def _encode_now(image: Any, image_format: str) -> bytes:
    from qgis.PyQt.QtCore import QBuffer, QByteArray, QIODevice

    data = QByteArray()
    buf = QBuffer(data)
    buf.open(enum(QIODevice, "OpenModeFlag", "WriteOnly"))
    if image_format == "jpeg":
        image.save(buf, "JPG", 85)
    else:
        image.save(buf, "PNG")
    buf.close()
    return bytes(data)
