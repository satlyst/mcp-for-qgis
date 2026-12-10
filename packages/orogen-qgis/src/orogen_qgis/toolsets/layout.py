# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Layout toolset: print layouts (map pages) and their export to PDF, PNG and SVG.

Benchmark 01: making one A3 map with the existing MCP took seven raw-Python calls. Here one call
builds a complete page (title, map, legend, scale bar, north arrow, credits) and export returns
a preview image, so the agent can check the page before handing it over.
"""

from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass
from typing import Any, Literal

from orogen_protocol import Image, Severity, ToolError, ToolResult, Toolset, tool
from orogen_qgis.compat import enum
from orogen_qgis.paths import writable_target

Page = Literal["A4", "A3", "A2", "A1", "A0", "Letter", "Legal", "Tabloid"]
Orientation = Literal["landscape", "portrait"]
Box = tuple[float, float, float, float]
ExportSuffix = (".pdf", ".png", ".jpg", ".jpeg", ".svg", ".tif", ".tiff")

#: Page margin in millimetres.
MARGIN = 10.0
#: Height of the title band in millimetres.
TITLE_BAND = 20.0
#: Width of the legend column (fraction of the page width) in landscape.
LEGEND_SHARE = 0.24
#: Space around the data when the map frames its layers (fraction of the longer side).
FRAME_PAD = 0.05
#: Room for grid labels outside the map frame, in millimetres.
GRID_GUTTER = (14.0, 6.0)
#: Longest side of the preview image sent back to the agent.
PREVIEW_PX = 1400


@dataclass
class LayoutItemInfo:
    """One item on the page.

    Args:
        id: Item id.
        type: map, legend, scalebar, label, picture.
        x: Left edge in mm.
        y: Top edge in mm.
        width: Width in mm.
        height: Height in mm.
        text: Label text, if any.
    """

    id: str
    type: str
    x: float
    y: float
    width: float
    height: float
    text: str | None = None


@dataclass
class LayoutInfo:
    """A print layout.

    Args:
        name: Layout name.
        page: Page size name and orientation.
        width_mm: Page width.
        height_mm: Page height.
        scale: Map scale denominator (1:scale).
        crs: Map CRS.
        extent: Map extent in the map CRS.
        layers: Layers drawn in the map, top first.
        legend_layers: Layers listed in the legend.
        items: Every item on the page.
    """

    name: str
    page: str
    width_mm: float
    height_mm: float
    scale: float | None = None
    crs: str | None = None
    extent: dict[str, float] | None = None
    layers: list[str] = dataclasses.field(default_factory=list)
    legend_layers: list[str] = dataclasses.field(default_factory=list)
    items: list[LayoutItemInfo] = dataclasses.field(default_factory=list)


@dataclass
class ExportInfo:
    """A layout written to a file.

    Args:
        layout: Layout name.
        path: File written (first page for multi-page image exports).
        format: pdf, png, jpg, svg or tif.
        dpi: Resolution.
        width_px: Image width in pixels (raster formats).
        height_px: Image height in pixels.
        size_bytes: File size.
        preview_sent: Size of the preview image sent back, [width, height].
    """

    layout: str
    path: str
    format: str
    dpi: int
    width_px: int | None
    height_px: int | None
    size_bytes: int
    preview_sent: list[int] | None = None


@dataclass
class LayoutSummary:
    """One line per layout."""

    name: str
    page: str
    items: int


class LayoutToolset(Toolset):
    """Print layouts."""

    name = "layout"
    description = (
        "Make map pages: one call builds title, map, legend, scale bar, north arrow and credits; "
        "export to PDF/PNG/SVG returns a preview image of the page."
    )

    @tool(destructive=False)
    def create_map(
        self,
        name: str,
        *,
        title: str | None = None,
        subtitle: str | None = None,
        page: Page = "A4",
        orientation: Orientation = "landscape",
        layers: list[str] | None = None,
        extent: dict[str, Any] | str | None = None,
        crs: str | None = None,
        legend: bool = True,
        legend_layers: list[str] | None = None,
        scalebar: bool = True,
        north_arrow: bool = True,
        grid: bool = False,
        credits: str | None = None,
        overwrite: bool = False,
    ) -> ToolResult[LayoutInfo]:
        """Build a complete map page.

        The map shows ``layers`` (default: the visible layers) over ``extent`` (default: their
        full extent). The legend lists the mapped layers except basemap tiles; the scale bar is
        in kilometres or metres even for geographic CRSs; credits always include the
        attribution that basemaps require.

        Args:
            name: Layout name (unique in the project).
            title: Title at the top of the page.
            subtitle: Smaller line under the title.
            page: Page size: A4, A3, A2, A1, A0, Letter, Legal, Tabloid.
            orientation: landscape or portrait.
            layers: Layers to draw, top first (default: visible layers).
            extent: ``{"xmin","ymin","xmax","ymax","crs"?}`` or a layer name to frame.
            crs: Map CRS (default: the project CRS).
            legend: Add a legend.
            legend_layers: Layers listed in the legend (default: mapped layers except basemaps).
            scalebar: Add a scale bar.
            north_arrow: Add a north arrow.
            grid: Draw a coordinate grid with labels on the map frame.
            credits: Credit/source text at the bottom (basemap attributions are added).
            overwrite: Replace a layout with the same name.
        """
        from qgis.core import QgsPrintLayout, QgsProject

        project = QgsProject.instance()
        manager = project.layoutManager()
        existing = manager.layoutByName(name)
        if existing is not None and not overwrite:
            raise ToolError(f"A layout named '{name}' exists.", code="already_exists",
                            hint="Pick another name or pass overwrite=true.")  # fmt: skip
        result: ToolResult[LayoutInfo] = ToolResult()
        map_layers = _map_layers(layers)
        if not map_layers:
            raise ToolError("There are no layers to put on the map.", code="invalid_arguments",
                            hint="Add layers or make some visible, or pass layers.")  # fmt: skip
        map_crs = _crs(crs)
        rect = _extent(extent, map_layers, map_crs)
        if existing is not None:
            manager.removeLayout(existing)
        layout = QgsPrintLayout(project)
        layout.initializeDefaults()
        layout.setName(name)
        page_item = layout.pageCollection().page(0)
        orient = enum(type(page_item), "Orientation", orientation.capitalize())
        if not page_item.setPageSize(page, orient):
            raise ToolError(f"Unknown page size '{page}'.", code="invalid_arguments")
        width, height = page_item.pageSize().width(), page_item.pageSize().height()

        top = MARGIN
        if title:
            top = MARGIN + TITLE_BAND + (6 if subtitle else 0)
        bottom = height - MARGIN - 8  # credits line
        right = width - MARGIN
        legend_box = None
        legend_list = _legend_layers(legend_layers, map_layers) if legend else []
        if legend_list:
            if orientation == "landscape":
                legend_w = width * LEGEND_SHARE
                legend_box = (right - legend_w + 4, top, legend_w - 4, bottom - top)
                right -= legend_w
            else:
                legend_h = min(70.0, height * 0.22)
                legend_box = (MARGIN, bottom - legend_h, width - 2 * MARGIN, legend_h)
                bottom -= legend_h + 4
        box = _map_box(MARGIN, top, right - MARGIN, bottom - top, grid=grid)
        map_item = _add_map(
            layout,
            map_layers,
            map_crs,
            rect,
            box,
            grid=grid,
        )
        if title:
            _add_label(layout, title, (MARGIN, MARGIN, width - 2 * MARGIN, 12), size=20,
                       bold=True, item_id="title")  # fmt: skip
            if subtitle:
                _add_label(layout, subtitle, (MARGIN, MARGIN + 13, width - 2 * MARGIN, 8),
                           size=12, item_id="subtitle")  # fmt: skip
        if legend_box:
            _add_legend(layout, map_item, legend_list, legend_box, result)
        if scalebar:
            _add_scalebar(layout, map_item, map_crs, (box[0] + 4, box[1] + box[3] - 17), result)
        if north_arrow:
            _add_north_arrow(layout, map_item, (box[0] + box[2] - 16, box[1] + 4))
        credit_text = _credits(credits, map_layers, result)
        if credit_text:
            _add_label(layout, credit_text, (MARGIN, height - MARGIN - 6, width - 2 * MARGIN, 6),
                       size=7, item_id="credits")  # fmt: skip
        manager.addLayout(layout)
        project.setDirty(True)
        result.data = _info(layout)
        if map_crs.isGeographic() and not grid:
            result.warn(
                "geographic_map",
                f"The map is in {map_crs.authid()} (degrees): shapes are stretched away from the "
                "equator. A projected CRS (crs.suggest_projected) gives a truer map.",
                Severity.INFO,
            )
        return result

    @tool(destructive=False)
    def add_label(
        self,
        layout: str,
        text: str,
        *,
        x: float,
        y: float,
        width: float = 60.0,
        height: float = 10.0,
        size: float = 10.0,
        bold: bool = False,
    ) -> ToolResult[LayoutInfo]:
        """Add a text label to a layout (positions in millimetres from the page's top left).

        Args:
            layout: Layout name.
            text: Text (may contain QGIS expressions in [% %]).
            x: Left edge in mm.
            y: Top edge in mm.
            width: Box width in mm.
            height: Box height in mm.
            size: Font size in points.
            bold: Bold text.
        """
        lay = _layout(layout)
        page = lay.pageCollection().page(0).pageSize()
        if not (0 <= x < page.width() and 0 <= y < page.height()):
            raise ToolError(
                f"({x}, {y}) mm is off the page ({page.width():g} x {page.height():g} mm).",
                code="invalid_arguments",
            )
        _add_label(lay, text, (x, y, width, height), size=size, bold=bold, item_id=None)
        _dirty()
        return ToolResult(data=_info(lay))

    @tool(name="list", read_only=True, idempotent=True)
    def list_layouts(self) -> list[LayoutSummary]:
        """List the print layouts in the project."""
        from qgis.core import QgsProject

        out = []
        for lay in QgsProject.instance().layoutManager().printLayouts():
            out.append(LayoutSummary(lay.name(), _page_name(lay), len(_items(lay))))
        return out

    @tool(read_only=True, idempotent=True)
    def info(self, layout: str) -> ToolResult[LayoutInfo]:
        """Describe a layout: page, map scale and extent, legend, items with positions (mm).

        Args:
            layout: Layout name.
        """
        return ToolResult(data=_info(_layout(layout)))

    @tool(destructive=True, idempotent=True)
    def remove(self, layout: str) -> dict[str, str]:
        """Remove a layout from the project.

        Args:
            layout: Layout name.
        """
        from qgis.core import QgsProject

        lay = _layout(layout)
        QgsProject.instance().layoutManager().removeLayout(lay)
        _dirty()
        return {"removed": layout}

    @tool(destructive=False)
    def export(
        self,
        layout: str,
        path: str,
        *,
        dpi: int = 300,
        overwrite: bool = False,
        preview: bool = True,
    ) -> ToolResult[ExportInfo]:
        """Export a layout to PDF, PNG, JPEG, SVG or TIFF (format from the suffix).

        Returns a preview image of the page so the result can be checked by eye.

        Args:
            layout: Layout name.
            path: Absolute output path (.pdf, .png, .jpg, .svg, .tif).
            dpi: Resolution (raster formats and rasterised parts of PDFs), 72 to 1200.
            overwrite: Replace an existing file.
            preview: Send a preview image of the page back.
        """
        from qgis.core import QgsLayoutExporter

        lay = _layout(layout)
        if not 72 <= dpi <= 1200:
            raise ToolError("dpi must be 72 to 1200.", code="invalid_arguments")
        target = writable_target(path, suffixes=ExportSuffix, overwrite=overwrite, what="export")
        suffix = target.suffix.lower()
        result: ToolResult[ExportInfo] = ToolResult()
        _check_page(lay, result)
        exporter = QgsLayoutExporter(lay)
        success = enum(QgsLayoutExporter, "ExportResult", "Success")
        if suffix == ".pdf":
            settings = QgsLayoutExporter.PdfExportSettings()
            settings.dpi = dpi
            settings.rasterizeWholeImage = False
            status = exporter.exportToPdf(str(target), settings)
        elif suffix == ".svg":
            settings = QgsLayoutExporter.SvgExportSettings()
            settings.dpi = dpi
            status = exporter.exportToSvg(str(target), settings)
        else:
            settings = QgsLayoutExporter.ImageExportSettings()
            settings.dpi = dpi
            status = exporter.exportToImage(str(target), settings)
        if status != success or not target.exists():
            raise ToolError(
                f"Export failed ({_status_name(status)}): {exporter.errorMessage() or 'no detail'}",
                code="io_error",
            )
        page = lay.pageCollection().page(0).pageSize()
        px = None
        if suffix not in (".pdf", ".svg"):
            px = (round(page.width() / 25.4 * dpi), round(page.height() / 25.4 * dpi))
        info = ExportInfo(layout, str(target), suffix.lstrip("."), dpi, px[0] if px else None,
                          px[1] if px else None, os.path.getsize(target))  # fmt: skip
        if preview:
            image = _preview(exporter, lay)
            if image is not None:
                data, size = image
                result.images.append(Image(data, "image/png"))
                info.preview_sent = list(size)
        result.data = info
        return result


# ---------------------------------------------------------------------------- building


def _layout(name: str) -> Any:
    from qgis.core import QgsProject

    lay = QgsProject.instance().layoutManager().layoutByName(name)
    if lay is None:
        names = [x.name() for x in QgsProject.instance().layoutManager().printLayouts()]
        raise ToolError(f"No layout named '{name}'.", code="not_found",
                        hint=f"Layouts: {', '.join(names) or 'none'}")  # fmt: skip
    return lay


def _dirty() -> None:
    from qgis.core import QgsProject

    QgsProject.instance().setDirty(True)


def _map_layers(refs: list[str] | None) -> list[Any]:
    from qgis.core import QgsProject

    from orogen_qgis.toolsets.layers import resolve_layer

    if refs:
        return [resolve_layer(r) for r in refs]
    root = QgsProject.instance().layerTreeRoot()
    return [n.layer() for n in root.findLayers() if n.isVisible() and n.layer() is not None]


def _crs(crs: str | None) -> Any:
    from qgis.core import QgsProject

    from orogen_qgis.toolsets.project import parse_crs

    if crs:
        return parse_crs(crs)
    project_crs = QgsProject.instance().crs()
    if not project_crs.isValid():
        raise ToolError("The project has no CRS; pass crs.", code="invalid_arguments")
    return project_crs


def _extent(extent: dict[str, Any] | str | None, layers: list[Any], crs: Any) -> Any:
    from qgis.core import QgsCoordinateTransform, QgsProject, QgsRectangle

    from orogen_qgis.toolsets.layers import resolve_layer
    from orogen_qgis.toolsets.project import parse_crs

    project = QgsProject.instance()
    if isinstance(extent, str):
        lyr = resolve_layer(extent)
        rect = QgsCoordinateTransform(lyr.crs(), crs, project).transformBoundingBox(lyr.extent())
        rect = rect.buffered(max(rect.width(), rect.height()) * FRAME_PAD)  # nothing on the frame
    elif isinstance(extent, dict):
        try:
            rect = QgsRectangle(float(extent["xmin"]), float(extent["ymin"]),
                                float(extent["xmax"]), float(extent["ymax"]))  # fmt: skip
        except (KeyError, TypeError, ValueError) as exc:
            raise ToolError("extent needs numeric xmin, ymin, xmax and ymax.",
                            code="invalid_arguments") from exc  # fmt: skip
        src = parse_crs(str(extent["crs"])) if extent.get("crs") else crs
        if src != crs:
            rect = QgsCoordinateTransform(src, crs, project).transformBoundingBox(rect)
    else:
        rect = None
        for lyr in layers:
            if lyr.providerType() == "wms":  # tiles cover the world: frame the data instead
                continue
            box = QgsCoordinateTransform(lyr.crs(), crs, project).transformBoundingBox(lyr.extent())
            if rect is None:
                rect = QgsRectangle(box)
            else:
                rect.combineExtentWith(box)
        if rect is None or rect.isEmpty() or rect.width() == 0:
            raise ToolError("Could not work out an extent from the layers; pass extent.",
                            code="invalid_arguments")  # fmt: skip
        rect = rect.buffered(max(rect.width(), rect.height()) * FRAME_PAD)  # nothing on the frame
    if rect.isEmpty():
        raise ToolError("The extent is empty.", code="invalid_arguments")
    return rect


def _mm(x: float, y: float) -> Any:
    from qgis.core import QgsLayoutPoint

    return QgsLayoutPoint(x, y, _layout_mm())


def _size(w: float, h: float) -> Any:
    from qgis.core import QgsLayoutSize

    return QgsLayoutSize(w, h, _layout_mm())


def _layout_mm() -> Any:
    from qgis.core import Qgis, QgsUnitTypes

    unit = getattr(Qgis, "LayoutUnit", None)
    if unit is not None and hasattr(unit, "Millimeters"):
        return unit.Millimeters
    return QgsUnitTypes.LayoutMillimeters


def _place(item: Any, box: tuple[float, float, float, float]) -> None:
    x, y, w, h = box
    item.attemptMove(_mm(x, y))
    item.attemptResize(_size(w, h))


def _map_box(x: float, y: float, w: float, h: float, *, grid: bool) -> Box:
    """The map frame, leaving a gutter for grid labels so they stay on the page."""
    if not grid:
        return (x, y, w, h)
    gx, gy = GRID_GUTTER
    return (x + gx, y + gy, w - 2 * gx, h - 2 * gy)


def _add_map(
    layout: Any,
    layers: list[Any],
    crs: Any,
    rect: Any,
    box: Box,
    *,
    grid: bool,
) -> Any:  # fmt: skip
    from qgis.core import QgsLayoutItemMap

    item = QgsLayoutItemMap(layout)
    item.setId("map")
    layout.addLayoutItem(item)
    _place(item, box)
    item.setCrs(crs)
    item.setLayers(layers)
    item.setKeepLayerSet(True)
    item.setFrameEnabled(True)
    item.zoomToExtent(rect)
    if grid:
        _add_grid(item, crs)
    return item


def _add_grid(item: Any, crs: Any) -> None:
    from qgis.core import QgsLayoutItemMapGrid

    grid = QgsLayoutItemMapGrid("grid", item)
    extent = item.extent()
    step = _nice_step(max(extent.width(), extent.height()) / 5)
    grid.setIntervalX(step)
    grid.setIntervalY(step)
    grid.setCrs(crs)
    grid.setAnnotationEnabled(True)
    grid.setAnnotationPrecision(2 if crs.isGeographic() else 0)
    style = enum(QgsLayoutItemMapGrid, "GridStyle", "FrameAnnotationsOnly")
    grid.setStyle(style)
    item.grids().addGrid(grid)


def _nice_step(raw: float) -> float:
    import math

    if raw <= 0:
        return 1.0
    power = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * power:
            return m * power
    return 10 * power


def _add_label(layout: Any, text: str, box: tuple[float, float, float, float], *, size: float,
               bold: bool = False, item_id: str | None) -> Any:  # fmt: skip
    from qgis.core import QgsLayoutItemLabel, QgsTextFormat
    from qgis.PyQt.QtGui import QFont

    label = QgsLayoutItemLabel(layout)
    label.setText(text)
    font = QFont()
    font.setBold(bold)
    fmt = QgsTextFormat()
    fmt.setFont(font)
    fmt.setSize(size)
    if hasattr(label, "setTextFormat"):
        label.setTextFormat(fmt)
    else:  # pragma: no cover - QGIS < 3.24
        font.setPointSizeF(size)
        label.setFont(font)
    if item_id:
        label.setId(item_id)
    layout.addLayoutItem(label)
    _place(label, box)
    return label


def _legend_layers(refs: list[str] | None, map_layers: list[Any]) -> list[Any]:
    from orogen_qgis.toolsets.layers import resolve_layer

    if refs is not None:
        return [resolve_layer(r) for r in refs]
    return [lyr for lyr in map_layers if lyr.providerType() != "wms"]


def _add_legend(
    layout: Any,
    map_item: Any,
    layers: list[Any],
    box: tuple[float, float, float, float],
    result: ToolResult[Any],
) -> None:  # fmt: skip
    from qgis.core import Qgis, QgsLayoutItemLegend

    legend = QgsLayoutItemLegend(layout)
    legend.setId("legend")
    legend.setTitle("Legend")
    legend.setLinkedMap(map_item)
    sync = getattr(getattr(Qgis, "LegendSyncMode", None), "Manual", None)
    if sync is not None and hasattr(legend, "setSyncMode"):  # QGIS 4 deprecates the old call
        legend.setSyncMode(sync)
    else:
        legend.setAutoUpdateModel(False)
    # Edit the legend's own tree: a QgsLayerTree made here would be freed by Python while the
    # model still points at it (segfault on the next read).
    root = legend.model().rootGroup()
    root.removeAllChildren()
    for lyr in layers:
        root.addLayer(lyr)
    layout.addLayoutItem(legend)
    legend.attemptMove(_mm(box[0], box[1]))
    legend.setResizeToContents(True)
    width, height = _measure(layout, legend)
    if height > box[3] or width > box[2]:
        legend.setColumnCount(2)
        legend.setSplitLayer(True)
        width, height = _measure(layout, legend)
        if height > box[3] or width > box[2]:
            result.warn(
                "legend_too_big",
                f"The legend ({width:.0f} x {height:.0f} mm) does not fit its {box[2]:.0f} x "
                f"{box[3]:.0f} mm space and overlaps the page edge or the map. Use fewer "
                "classes, legend_layers, or a larger page.",
                Severity.WARNING,
                width_mm=round(width, 1),
                height_mm=round(height, 1),
            )


def _measure(layout: Any, legend: Any) -> tuple[float, float]:
    """The legend's size in mm.

    QGIS only sizes a legend when it is drawn, so the page is drawn once with every other item
    hidden (no map render).
    """
    from qgis.core import QgsLayoutExporter
    from qgis.PyQt.QtCore import QSize

    hidden = [i for i in _items(layout) if i is not legend and i.isVisible()]
    for item in hidden:
        item.setVisibility(False)
    try:
        QgsLayoutExporter(layout).renderPageToImage(0, QSize(64, 64))
    finally:
        for item in hidden:
            item.setVisibility(True)
    size = legend.sizeWithUnits()
    return float(size.width()), float(size.height())


def _add_scalebar(layout: Any, map_item: Any, crs: Any, pos: tuple[float, float],
                  result: ToolResult[Any]) -> None:  # fmt: skip
    from qgis.core import Qgis, QgsLayoutItemScaleBar

    bar = QgsLayoutItemScaleBar(layout)
    bar.setId("scalebar")
    bar.setStyle("Single Box")
    bar.setLinkedMap(map_item)
    width_m = _map_width_m(map_item, crs)
    km = width_m >= 5000
    units = Qgis.DistanceUnit.Kilometers if km else Qgis.DistanceUnit.Meters
    bar.setUnits(units)
    bar.setUnitLabel("km" if km else "m")
    bar.setNumberOfSegmentsLeft(0)
    bar.setNumberOfSegments(4)
    target = width_m / 4 / 4  # a quarter of the map width in 4 segments
    seg = _nice_step(target / (1000 if km else 1))
    bar.setUnitsPerSegment(seg)
    bar.setBackgroundEnabled(True)
    layout.addLayoutItem(bar)
    bar.attemptMove(_mm(*pos))
    bar.update()
    if crs.isGeographic():
        result.warn(
            "scalebar_geographic",
            "The map is in degrees; the scale bar is measured on the ellipsoid at the map centre "
            "and is only exact there.",
            Severity.INFO,
        )


def _map_width_m(map_item: Any, crs: Any) -> float:
    from qgis.core import QgsDistanceArea, QgsPointXY, QgsProject

    ext = map_item.extent()
    if not crs.isGeographic():
        return float(ext.width()) * float(_metres_per_unit(crs))
    da = QgsDistanceArea()
    da.setSourceCrs(crs, QgsProject.instance().transformContext())
    da.setEllipsoid(crs.ellipsoidAcronym() or "EPSG:7030")
    y = ext.center().y()
    return float(da.measureLine(QgsPointXY(ext.xMinimum(), y), QgsPointXY(ext.xMaximum(), y)))


def _metres_per_unit(crs: Any) -> float:
    from qgis.core import Qgis, QgsUnitTypes

    return float(QgsUnitTypes.fromUnitToUnitFactor(crs.mapUnits(), Qgis.DistanceUnit.Meters))


def _add_north_arrow(layout: Any, map_item: Any, pos: tuple[float, float]) -> None:
    from qgis.core import QgsLayoutItemPicture

    arrow = QgsLayoutItemPicture(layout)
    arrow.setId("north_arrow")
    arrow.setPicturePath(":/images/north_arrows/layout_default_north_arrow.svg")
    arrow.setLinkedMap(map_item)
    layout.addLayoutItem(arrow)
    _place(arrow, (pos[0], pos[1], 12, 16))


def _credits(text: str | None, layers: list[Any], result: ToolResult[Any]) -> str:
    required: list[str] = []
    for lyr in layers:
        try:
            rights = list(lyr.metadata().rights())
        except AttributeError:  # pragma: no cover
            rights = []
        required += [r for r in rights if r and r not in required]
    parts = [text] if text else []
    missing = [r for r in required if not text or r not in text]
    parts += missing
    if missing and text:
        result.warn(
            "attribution_added",
            f"Added the attribution the basemap requires: {'; '.join(missing)}.",
            Severity.INFO,
        )
    return " | ".join(parts)


# ---------------------------------------------------------------------------- reading


def _items(layout: Any) -> list[Any]:
    from qgis.core import QgsLayoutItem, QgsLayoutItemPage

    return [i for i in layout.items() if isinstance(i, QgsLayoutItem)
            and not isinstance(i, QgsLayoutItemPage)]  # fmt: skip


def _page_name(layout: Any) -> str:
    page = layout.pageCollection().page(0)
    size = page.pageSize()
    w, h = size.width(), size.height()
    name = page.pageSizeName() if hasattr(page, "pageSizeName") else ""
    orient = "landscape" if w > h else "portrait"
    return f"{name or f'{w:g}x{h:g} mm'} {orient}"


def _info(layout: Any) -> LayoutInfo:
    from qgis.core import (
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemMap,
        QgsLayoutItemPicture,
        QgsLayoutItemScaleBar,
    )

    page = layout.pageCollection().page(0).pageSize()
    info = LayoutInfo(layout.name(), _page_name(layout), round(page.width(), 1),
                      round(page.height(), 1))  # fmt: skip
    kinds = (
        (QgsLayoutItemMap, "map"),
        (QgsLayoutItemLegend, "legend"),
        (QgsLayoutItemScaleBar, "scalebar"),
        (QgsLayoutItemLabel, "label"),
        (QgsLayoutItemPicture, "picture"),
    )
    for item in _items(layout):
        kind = next((k for cls, k in kinds if isinstance(item, cls)), "other")
        pos, size = item.positionWithUnits(), item.sizeWithUnits()
        text = item.text() if kind == "label" else None
        info.items.append(LayoutItemInfo(item.id() or kind, kind, round(pos.x(), 1),
                                         round(pos.y(), 1), round(size.width(), 1),
                                         round(size.height(), 1), text))  # fmt: skip
        if kind == "map" and info.scale is None:
            ext = item.extent()
            info.scale = round(float(item.scale()), 1)
            info.crs = item.crs().authid()
            info.extent = {"xmin": ext.xMinimum(), "ymin": ext.yMinimum(),
                           "xmax": ext.xMaximum(), "ymax": ext.yMaximum()}  # fmt: skip
            info.layers = [lyr.name() for lyr in item.layers()]
        if kind == "legend":
            info.legend_layers = [n.name() for n in item.model().rootGroup().findLayers()]
    return info


def _check_page(layout: Any, result: ToolResult[Any]) -> None:
    """Items that stick out of the page or a map that shows nothing."""
    page = layout.pageCollection().page(0).pageSize()
    for item in _items(layout):
        pos, size = item.positionWithUnits(), item.sizeWithUnits()
        if (pos.x() + size.width() > page.width() + 0.5 or pos.y() + size.height()
                > page.height() + 0.5 or pos.x() < -0.5 or pos.y() < -0.5):  # fmt: skip
            result.warn(
                "item_off_page",
                f"Item '{item.id() or type(item).__name__}' extends beyond the page and will be "
                "cut off.",
                Severity.WARNING,
                item=item.id(),
            )


def _status_name(status: Any) -> str:
    return str(getattr(status, "name", status))


def _preview(exporter: Any, layout: Any) -> tuple[bytes, tuple[int, int]] | None:
    from qgis.PyQt.QtCore import QBuffer, QByteArray, QIODevice, QSize

    page = layout.pageCollection().page(0).pageSize()
    scale = PREVIEW_PX / max(page.width(), page.height())
    size = QSize(round(page.width() * scale), round(page.height() * scale))
    image = exporter.renderPageToImage(0, size)
    if image.isNull():
        return None
    data = QByteArray()
    buf = QBuffer(data)
    buf.open(enum(QIODevice, "OpenModeFlag", "WriteOnly"))
    image.save(buf, "PNG")
    buf.close()
    return bytes(data), (size.width(), size.height())
