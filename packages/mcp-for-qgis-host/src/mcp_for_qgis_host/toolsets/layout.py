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

from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_host.paths import guard_write, writable_target
from mcp_for_qgis_host.refs import CrsRef, FileOut, LayerRef, read_rectangle, transform_box
from mcp_for_qgis_protocol import Image, Severity, ToolError, ToolResult, Toolset, tool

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
#: Gap between the map frame and the items placed beside or under it, in millimetres.
GAP = 4.0
#: Height kept under an atlas map for its scale bar, in millimetres.
BAR_STRIP = 14.0
#: Share of a scale bar or north arrow box that may cover data before a warning.
COVER_WARN = 0.02
#: Shortest scale-bar segment in millimetres, so the labels do not run together.
SEGMENT_MM = 14.0
#: North arrow size in millimetres.
ARROW = (12.0, 16.0)
#: Share by which map distances may differ from ground distances before the scale bar says so
#: (UTM stays within 0.1 %; Web Mercator is 15 % out at 30 degrees latitude, 100 % at 60).
SCALE_TOLERANCE = 0.01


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


@dataclass
class AtlasInfo:
    """An atlas layout.

    Args:
        layout: The layout (first page shown).
        coverage: Coverage layer.
        pages: Number of pages.
        page_names: Names of the first 50 pages, in page order.
        skipped_no_geometry: Features left out because they have no geometry.
        scaling: auto (zoom to each feature plus margin) or fixed (one scale, points).
    """

    layout: LayoutInfo
    coverage: str
    pages: int
    page_names: list[str]
    skipped_no_geometry: int
    scaling: str


@dataclass
class AtlasPage:
    """One exported atlas page."""

    page: int
    name: str
    file: str
    scale: float


@dataclass
class AtlasExportInfo:
    """An exported atlas.

    Args:
        layout: Layout name.
        path: The PDF, or the folder holding one file per page.
        format: pdf, png or jpg.
        dpi: Resolution.
        pages: Pages exported.
        files: Files written.
        size_bytes: Total size of the files.
        page_list: The first 100 pages: number, name, file and map scale.
        preview_sent: Size of the preview image of page 1, [width, height].
    """

    layout: str
    path: str
    format: str
    dpi: int
    pages: int
    files: int
    size_bytes: int
    page_list: list[AtlasPage]
    preview_sent: list[int] | None = None


@dataclass
class PageSpec:
    """What _build puts on a page (internal)."""

    title: str | None
    subtitle: str | None
    page: str
    orientation: str
    layers: list[Any]
    theme: str | None
    crs: Any
    rect: Any
    fit: bool
    legend: bool
    legend_layers: list[str] | None
    units: dict[str, str]
    scalebar: bool
    north_arrow: bool
    grid: bool
    credits: str | None
    atlas: bool = False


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
        layers: list[LayerRef] | None = None,
        theme: str | None = None,
        extent: dict[str, Any] | str | None = None,
        crs: CrsRef | None = None,
        fit_frame: bool = True,
        legend: bool = True,
        legend_layers: list[LayerRef] | None = None,
        legend_units: dict[str, str] | None = None,
        scalebar: bool = True,
        north_arrow: bool = True,
        grid: bool = False,
        credits: str | None = None,
        overwrite: bool = False,
    ) -> ToolResult[LayoutInfo]:
        """Build a complete map page.

        The map shows ``layers`` (default: the visible layers) over ``extent`` (default: their
        full extent). The map frame takes the extent's shape, so no blank strips of
        unrequested area show at the sides. The scale bar and north arrow go outside the map
        when there is room, otherwise in the corner of the map with the least data. Raster
        legends show the colour ramp's end values rounded, with units, and mark clipped ends
        (≤, ≥). Basemap attributions are always added to the credits.

        Args:
            name: Layout name (unique in the project).
            title: Title at the top of the page.
            subtitle: Smaller line under the title.
            page: Page size: A4, A3, A2, A1, A0, Letter, Legal, Tabloid.
            orientation: landscape or portrait.
            layers: Layers to draw, top first (default: visible layers).
            theme: Draw a map theme (themes.create) instead of ``layers``.
            extent: ``{"xmin","ymin","xmax","ymax","crs"?}``, a layer name, or a bookmark name.
            crs: Map CRS (default: the project CRS).
            fit_frame: Shape the map frame to the extent (false: fill the space, showing
                extra area around the extent).
            legend: Add a legend.
            legend_layers: Layers listed in the legend (default: mapped layers except basemaps).
            legend_units: Units for raster legends, e.g. ``{"dem": "m"}`` (default: the band's
                unit from the file, if it has one).
            scalebar: Add a scale bar.
            north_arrow: Add a north arrow.
            grid: Draw a coordinate grid with labels on the map frame.
            credits: Credit/source text at the bottom (basemap attributions are added).
            overwrite: Replace a layout with the same name.
        """
        from qgis.core import QgsProject

        manager = QgsProject.instance().layoutManager()
        existing = manager.layoutByName(name)
        if existing is not None and not overwrite:
            raise ToolError(f"A layout named '{name}' exists.", code="already_exists",
                            hint="Pick another name or pass overwrite=true.")  # fmt: skip
        result: ToolResult[LayoutInfo] = ToolResult()
        map_layers = _theme_or_layers(theme, layers)
        map_crs = _crs(crs)
        rect = _extent(extent, map_layers, map_crs)
        spec = PageSpec(title=title, subtitle=subtitle, page=page, orientation=orientation,
                        layers=map_layers, theme=theme, crs=map_crs, rect=rect, fit=fit_frame,
                        legend=legend, legend_layers=legend_layers, units=legend_units or {},
                        scalebar=scalebar, north_arrow=north_arrow, grid=grid,
                        credits=credits)  # fmt: skip
        layout, _ = _build(name, spec, result)
        if existing is not None:
            manager.removeLayout(existing)
        manager.addLayout(layout)
        _dirty()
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
    def create_atlas(
        self,
        name: str,
        coverage: LayerRef,
        *,
        title: str | None = None,
        page_name: str | None = None,
        filter: str | None = None,
        sort_by: str | None = None,
        descending: bool = False,
        layers: list[LayerRef] | None = None,
        theme: str | None = None,
        margin: float = 0.1,
        scale: float | None = None,
        page: Page = "A4",
        orientation: Orientation = "landscape",
        legend: bool = True,
        legend_layers: list[LayerRef] | None = None,
        legend_units: dict[str, str] | None = None,
        north_arrow: bool = True,
        credits: str | None = None,
        overwrite: bool = False,
    ) -> ToolResult[AtlasInfo]:
        """Build an atlas: one map page per feature of a coverage layer (district, basin, site).

        Each page zooms to its feature; the title shows the page name. Features without a
        geometry are left out (QGIS would draw them at the previous page's extent). Export
        with layout.export_atlas.

        Args:
            name: Layout name (unique in the project).
            coverage: Vector layer with one feature per page.
            title: Page title; may use expressions in [% %] (default: the page name).
            page_name: Field or expression naming each page (default: the first text field,
                else the feature id).
            filter: Expression choosing the features, e.g. ``"state" = 'Uttarakhand'``.
            sort_by: Field or expression ordering the pages (default: layer order).
            descending: Sort in descending order.
            layers: Layers on the map (default: visible layers).
            theme: Draw a map theme instead of ``layers``.
            margin: Space around each feature, as a fraction of its size (lines, polygons).
            scale: Map scale denominator for point coverages (required for points; 1:scale).
            page: Page size.
            orientation: landscape or portrait.
            legend: Add a legend.
            legend_layers: Layers listed in the legend.
            legend_units: Units for raster legends, e.g. ``{"dem": "m"}``.
            north_arrow: Add a north arrow.
            credits: Credit/source text (basemap attributions are added).
            overwrite: Replace a layout with the same name.
        """
        from qgis.core import QgsProject

        manager = QgsProject.instance().layoutManager()
        existing = manager.layoutByName(name)
        if existing is not None and not overwrite:
            raise ToolError(f"A layout named '{name}' exists.", code="already_exists",
                            hint="Pick another name or pass overwrite=true.")  # fmt: skip
        cover, points = _coverage(coverage, scale, margin)
        page_expr = page_name or _default_page_name(cover)
        for label, text in (("page_name", page_expr), ("filter", filter), ("sort_by", sort_by)):
            if text:
                _check_expression(text, cover, label)
        result: ToolResult[AtlasInfo] = ToolResult()
        map_layers = _theme_or_layers(theme, layers)
        map_crs = _crs(None)
        rect = _extent(cover.id(), map_layers, map_crs)
        spec = PageSpec(title=title or "[% @atlas_pagename %]", subtitle=None, page=page,
                        orientation=orientation, layers=map_layers, theme=theme, crs=map_crs,
                        rect=rect, fit=False, legend=legend, legend_layers=legend_layers,
                        units=legend_units or {}, scalebar=True, north_arrow=north_arrow,
                        grid=False, credits=credits, atlas=True)  # fmt: skip
        layout, map_item = _build(name, spec, result)
        count = _configure_atlas(
            layout,
            map_item,
            cover,
            page_expr,
            filter_text=filter,
            sort_by=sort_by,
            descending=descending,
            scale=scale if points else None,
            margin=margin,
        )
        skipped = _count(cover, filter) - count
        if skipped > 0:
            result.warn(
                "atlas_features_skipped",
                f"{skipped} feature(s) have no geometry and get no page.",
                Severity.WARNING,
                skipped=skipped,
            )
        _atlas_scalebar_units(layout, map_item, map_crs)
        if existing is not None:
            manager.removeLayout(existing)
        manager.addLayout(layout)
        _dirty()
        names = [layout.atlas().nameForPage(i) for i in range(min(count, 50))]
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            result.warn(
                "atlas_duplicate_names",
                f"Several pages share a name ({', '.join(dupes[:5])}); export_atlas numbers the "
                "files so none is overwritten, but titles repeat. Use a unique page_name.",
                Severity.WARNING,
            )
        result.data = AtlasInfo(
            layout=_info(layout),
            coverage=cover.name(),
            pages=count,
            page_names=names,
            skipped_no_geometry=max(skipped, 0),
            scaling="fixed" if points else "auto",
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
        path: FileOut,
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
        if lay.atlas().enabled():
            result.warn(
                "atlas_layout",
                "This layout is an atlas; export writes only the page currently shown. Use "
                "layout.export_atlas for every page.",
                Severity.WARNING,
            )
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

    @tool(destructive=False)
    def export_atlas(
        self,
        layout: str,
        path: FileOut,
        *,
        image_format: Literal["png", "jpg", "pdf"] = "png",
        dpi: int = 150,
        overwrite: bool = False,
        preview: bool = True,
    ) -> ToolResult[AtlasExportInfo]:
        """Export every atlas page: one PDF with all pages, or one file per page in a folder.

        Files in a folder are numbered and named after the page (``001_Alpha.png``), so two
        pages never write the same file. Returns a preview of the first page.

        Args:
            layout: Atlas layout name (layout.create_atlas).
            path: A ``.pdf`` path for one multi-page PDF, or a folder for one file per page.
            image_format: File type per page when ``path`` is a folder: png, jpg or pdf.
            dpi: Resolution, 72 to 1200.
            overwrite: Replace existing files.
            preview: Send a preview image of the first page back.
        """
        from pathlib import Path

        from qgis.core import QgsLayoutExporter

        lay = _layout(layout)
        atlas = lay.atlas()
        if not atlas.enabled() or atlas.coverageLayer() is None:
            raise ToolError(
                f"Layout '{layout}' is not an atlas.",
                code="invalid_arguments",
                hint="Make one with layout.create_atlas, or use layout.export.",
            )
        if not 72 <= dpi <= 1200:
            raise ToolError("dpi must be 72 to 1200.", code="invalid_arguments")
        count = atlas.updateFeatures()
        if count == 0:
            raise ToolError(
                "The atlas has no pages (no feature matches).", code="invalid_arguments"
            )
        result: ToolResult[AtlasExportInfo] = ToolResult()
        exporter = QgsLayoutExporter(lay)
        target = Path(path).expanduser()
        if not target.is_absolute():
            raise ToolError("path must be absolute.", code="invalid_arguments")
        if target.suffix.lower() == ".pdf":
            target = writable_target(path, suffixes=(".pdf",), overwrite=overwrite, what="export")
            files = _atlas_to_pdf(atlas, target, dpi, count)
            fmt = "pdf"
        else:
            fmt = image_format
            files = _atlas_to_files(atlas, exporter, target, fmt, dpi, overwrite=overwrite)
        pages = _atlas_pages(lay, [str(f) for f in files])
        info = AtlasExportInfo(
            layout=layout,
            path=str(target),
            format=fmt,
            dpi=dpi,
            pages=count,
            files=len(set(files)),
            size_bytes=sum(os.path.getsize(f) for f in set(files)),
            page_list=pages[:100],
        )
        if preview:
            atlas.beginRender()
            try:
                atlas.seekTo(0)
                image = _preview(exporter, lay)
            finally:
                atlas.endRender()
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

    from mcp_for_qgis_host.toolsets.layers import resolve_layer

    if refs:
        return [resolve_layer(r) for r in refs]
    root = QgsProject.instance().layerTreeRoot()
    return [n.layer() for n in root.findLayers() if n.isVisible() and n.layer() is not None]


def _crs(crs: CrsRef | None) -> Any:
    from qgis.core import QgsProject

    from mcp_for_qgis_host.toolsets.project import parse_crs

    if crs:
        return parse_crs(crs)
    project_crs = QgsProject.instance().crs()
    if not project_crs.isValid():
        raise ToolError("The project has no CRS; pass crs.", code="invalid_arguments")
    return project_crs


def _extent(extent: dict[str, Any] | str | None, layers: list[Any], crs: Any) -> Any:
    from qgis.core import QgsProject, QgsRectangle

    from mcp_for_qgis_host.toolsets.layers import resolve_layer
    from mcp_for_qgis_host.toolsets.project import parse_crs

    QgsProject.instance()
    if isinstance(extent, str):
        try:
            lyr = resolve_layer(extent)
        except ToolError as exc:
            if exc.code != "not_found":
                raise
            from mcp_for_qgis_host.toolsets.views import named_extent

            return named_extent(extent, crs)  # a bookmark: exactly the saved extent
        rect = transform_box(lyr.extent(), lyr.crs(), crs, what=f"extent of '{lyr.name()}'")
        rect = rect.buffered(max(rect.width(), rect.height()) * FRAME_PAD)  # nothing on the frame
    elif isinstance(extent, dict):
        rect, given = read_rectangle(extent)
        src = parse_crs(given) if given else crs
        rect = transform_box(rect, src, crs)
    else:
        rect = None
        for lyr in layers:
            if lyr.providerType() == "wms":  # tiles cover the world: frame the data instead
                continue
            box = transform_box(lyr.extent(), lyr.crs(), crs, what=f"extent of '{lyr.name()}'")
            if box.isNull():  # an empty layer has no place on the map
                continue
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


def _theme_or_layers(theme: str | None, layers: list[LayerRef] | None) -> list[Any]:
    if theme and layers:
        raise ToolError("Give layers or theme, not both.", code="invalid_arguments")
    if theme:
        from mcp_for_qgis_host.toolsets.views import theme_layers

        found, _ = theme_layers(theme)
        if not found:
            raise ToolError(f"Map theme '{theme}' shows no layer that is still in the project.",
                            code="invalid_arguments")  # fmt: skip
        return found
    found = _map_layers(layers)
    if not found:
        raise ToolError("There are no layers to put on the map.", code="invalid_arguments",
                        hint="Add layers or make some visible, or pass layers.")  # fmt: skip
    return found


def _build(name: str, spec: PageSpec, result: ToolResult[Any]) -> tuple[Any, Any]:
    """Lay out a page: title, map, legend, scale bar, north arrow, credits."""
    from qgis.core import QgsPrintLayout, QgsProject

    layout = QgsPrintLayout(QgsProject.instance())
    layout.initializeDefaults()
    layout.setName(name)
    page_item = layout.pageCollection().page(0)
    orient = enum(type(page_item), "Orientation", spec.orientation.capitalize())
    if not page_item.setPageSize(spec.page, orient):
        raise ToolError(f"Unknown page size '{spec.page}'.", code="invalid_arguments")
    width, height = page_item.pageSize().width(), page_item.pageSize().height()
    top = MARGIN + ((TITLE_BAND + (6 if spec.subtitle else 0)) if spec.title else 0)
    bottom = height - MARGIN - 8  # credits line
    legend_list = _legend_layers(spec.legend_layers, spec.layers) if spec.legend else []
    landscape = spec.orientation == "landscape"
    side = width * LEGEND_SHARE if legend_list and landscape else 0.0
    under = min(70.0, height * 0.22) + GAP if legend_list and not landscape else 0.0
    strip = BAR_STRIP if spec.atlas and spec.scalebar else 0.0
    box = _map_box(MARGIN, top, width - 2 * MARGIN - side, bottom - top - under - strip,
                   grid=spec.grid)  # fmt: skip
    frame = _fit(box, spec.rect) if spec.fit else box
    gx, gy = GRID_GUTTER if spec.grid else (0.0, 0.0)
    group = frame[2] + 2 * gx + side  # map (with grid labels) and legend column, centred
    frame = (MARGIN + (width - 2 * MARGIN - group) / 2 + gx, frame[1], frame[2], frame[3])
    map_item = _add_map(layout, spec, frame)
    below = frame[1] + frame[3] + gy  # under the map and its grid labels
    if spec.title:
        _add_label(layout, spec.title, (MARGIN, MARGIN, width - 2 * MARGIN, 12), size=20,
                   bold=True, item_id="title")  # fmt: skip
        if spec.subtitle:
            _add_label(layout, spec.subtitle, (MARGIN, MARGIN + 13, width - 2 * MARGIN, 8),
                       size=12, item_id="subtitle")  # fmt: skip
    free: list[Box] = []  # room outside the map for the scale bar and north arrow
    legend_bottom = bottom
    if legend_list:
        if landscape:
            lx = frame[0] + frame[2] + gx + GAP
            legend_box = (lx, top, side - GAP, bottom - top)
        else:
            legend_box = (MARGIN, below + strip + GAP, width - 2 * MARGIN, under - GAP)
            legend_bottom = legend_box[1] - GAP / 2
        _, legend_h = _add_legend(
            layout, map_item, legend_list, legend_box, units=spec.units, result=result
        )
        if landscape:
            ly = top + legend_h + GAP
            free.append((legend_box[0], ly, legend_box[2], bottom - ly))
    strip_bottom = below + strip if spec.atlas else legend_bottom
    free.insert(0, (frame[0], below + 2, frame[2], strip_bottom - below - 2))
    sides: list[tuple[Box, str]] = []  # beside a map narrower than the page: (box, side)
    if not (legend_list and landscape):
        rx = frame[0] + frame[2] + gx + GAP
        sides.append(((rx, frame[1], width - MARGIN - rx, frame[3]), "right"))
    lw = frame[0] - gx - GAP - MARGIN
    sides.append(((MARGIN, frame[1], lw, frame[3]), "left"))
    _place_marks(layout, map_item, spec, frame, (free, sides), result=result)
    credit_text = _credits(spec.credits, spec.layers, result)
    if credit_text:
        _add_label(layout, credit_text, (MARGIN, height - MARGIN - 6, width - 2 * MARGIN, 6),
                   size=7, item_id="credits")  # fmt: skip
    return layout, map_item


def _fit(box: Box, rect: Any) -> Box:
    """The largest frame with the extent's shape inside ``box``, at the box's top left."""
    x, y, w, h = box
    if rect.width() <= 0 or rect.height() <= 0 or w <= 0 or h <= 0:
        return box
    aspect = rect.width() / rect.height()
    if aspect >= w / h:
        return (x, y, w, w / aspect)
    return (x, y, h * aspect, h)


def _place_marks(layout: Any, map_item: Any, spec: PageSpec, frame: Box,
                 room: tuple[list[Box], list[tuple[Box, str]]], *,
                 result: ToolResult[Any]) -> None:  # fmt: skip
    """Scale bar and north arrow: outside the map if there is room, else over the least data.

    Benchmark M4: a scale bar fixed at the bottom-left corner hid the basin outlet. Outside
    room is tried in order: under the map, under the legend, beside the map (aligned with
    the map's bottom edge, the arrow above it).
    """
    free, sides = room
    corners = ("bottom-left", "bottom-right", "top-left", "top-right")
    used: set[str] = set()
    share: Any = None
    strip: Box | None = None
    bar_w = bar_h = 0.0
    arrow_at: tuple[float, float] | None = None
    aw, ah = ARROW
    if spec.scalebar:
        bar = _add_scalebar(layout, map_item, spec.crs, result, atlas=spec.atlas)
        size = bar.sizeWithUnits()
        bar_w, bar_h = float(size.width()), float(size.height())
        spot = None
        if spec.atlas:  # the strip kept under the map; pages differ, so never over the map
            spot = (free[0][0], free[0][1])
            strip = free[0]
        else:
            strip = next((b for b in free if b[2] >= bar_w and b[3] >= bar_h), None)
            if strip is not None:
                spot = (strip[0], strip[1])
            else:
                for (x, y, w, h), side in sides:
                    if w >= bar_w and h >= bar_h:
                        bx = x if side == "right" else x + w - bar_w
                        spot = (bx, y + h - bar_h)
                        if w >= aw and h >= bar_h + ah + GAP:
                            arrow_at = (x if side == "right" else x + w - aw, y)
                        break
        if spot is not None:
            bar.attemptMove(_mm(*spot))
        else:
            share = _data_cover(map_item, spec, frame)
            name, cover = _emptiest(frame, (bar_w, bar_h), corners, share)
            used.add(name)
            bar.attemptMove(_mm(*_corner(frame, (bar_w, bar_h), name)))
            if cover > COVER_WARN:
                result.warn(
                    "scalebar_over_data",
                    f"No room outside the map, and every corner of the map has data: the scale "
                    f"bar ({name}) covers {cover:.0%} of its box with data. Use a larger page, "
                    "fit_frame, or a smaller extent margin.",
                    Severity.INFO,
                    corner=name,
                    covered=round(cover, 3),
                )
    if not spec.north_arrow:
        return
    if arrow_at is not None:
        _add_north_arrow(layout, map_item, arrow_at)
        return
    if strip is not None and strip[3] >= ah and strip[2] - bar_w >= aw + GAP:
        _add_north_arrow(layout, map_item, (strip[0] + strip[2] - aw, strip[1]))
        return
    if strip is not None and not spec.atlas and strip[3] >= bar_h + GAP + ah:
        _add_north_arrow(layout, map_item, (strip[0], strip[1] + bar_h + GAP))  # under the bar
        return
    if spec.atlas:  # the data under it changes with every page
        _add_north_arrow(layout, map_item, _corner(frame, ARROW, "top-right"))
        return
    if share is None:
        share = _data_cover(map_item, spec, frame)
    order = ("top-right", "top-left", "bottom-right", "bottom-left")
    name, cover = _emptiest(frame, ARROW, tuple(c for c in order if c not in used), share)
    _add_north_arrow(layout, map_item, _corner(frame, ARROW, name))
    if cover > COVER_WARN:
        result.warn(
            "north_arrow_over_data",
            f"The north arrow ({name}) covers {cover:.0%} of its box with data.",
            Severity.INFO,
        )


def _corner(frame: Box, size: tuple[float, float], name: str) -> tuple[float, float]:
    fx, fy, fw, fh = frame
    w, h = size
    x = fx + GAP if name.endswith("left") else fx + fw - w - GAP
    y = fy + GAP if name.startswith("top") else fy + fh - h - GAP
    return (x, y)


def _emptiest(frame: Box, size: tuple[float, float], names: tuple[str, ...],
              share: Any) -> tuple[str, float]:  # fmt: skip
    """The corner whose box covers the least data (first wins a tie)."""
    best = (names[0], 2.0)
    for name in names:
        x, y = _corner(frame, size, name)
        cover = float(share((x, y, size[0], size[1])))
        if cover < best[1] - 1e-9:
            best = (name, cover)
    return best


def _data_cover(map_item: Any, spec: PageSpec, frame: Box) -> Any:
    """A function giving the share of a page box (mm) that the map's data draws on.

    Draws the data layers (no basemaps) at 2 px/mm on a transparent background.
    """
    from qgis.core import QgsMapRendererSequentialJob, QgsMapSettings, QgsProject
    from qgis.PyQt.QtCore import QSize
    from qgis.PyQt.QtGui import QColor

    from mcp_for_qgis_host.toolsets.maps import set_expression_context, wait_for_render

    px = 2.0
    settings = QgsMapSettings()
    settings.setLayers([lyr for lyr in spec.layers if lyr.providerType() != "wms"])
    settings.setDestinationCrs(spec.crs)
    settings.setTransformContext(QgsProject.instance().transformContext())
    settings.setOutputSize(QSize(max(1, round(frame[2] * px)), max(1, round(frame[3] * px))))
    settings.setExtent(map_item.extent())
    settings.setBackgroundColor(QColor(0, 0, 0, 0))
    set_expression_context(settings, QgsProject.instance())  # rules may use @map_scale
    if spec.theme:
        from mcp_for_qgis_host.toolsets.views import theme_layers

        settings.setLayerStyleOverrides(theme_layers(spec.theme)[1])
    job = QgsMapRendererSequentialJob(settings)
    wait_for_render(job, settings)
    image = job.renderedImage()

    def share(box: Box) -> float:
        x0 = max(0, int((box[0] - frame[0]) * px))
        y0 = max(0, int((box[1] - frame[1]) * px))
        x1 = min(image.width(), int((box[0] + box[2] - frame[0]) * px))
        y1 = min(image.height(), int((box[1] + box[3] - frame[1]) * px))
        total = drawn = 0
        for i in range(x0, x1, 2):
            for j in range(y0, y1, 2):
                total += 1
                if (image.pixel(i, j) >> 24) & 0xFF:
                    drawn += 1
        return drawn / total if total else 0.0

    return share


def _raster_legend(model: Any, units: dict[str, str], result: ToolResult[Any]) -> None:
    """Readable raster legends (benchmark M3: "Band 1 (Gray)" over 1001.54 and 1800).

    Drops the band-name line, labels the ramp ends with rounded values and units, and marks
    an end where the data goes beyond the ramp (≤, ≥). Only this legend changes, not the
    layer's style.
    """
    from qgis.core import (
        QgsColorRampLegendNode,
        QgsMapLayerLegendUtils,
        QgsRasterLayer,
        QgsSimpleLegendNode,
    )

    seen: set[str] = set()
    for node in model.rootGroup().findLayers():
        layer = node.layer()
        if not isinstance(layer, QgsRasterLayer) or layer.renderer() is None:
            continue
        key = next((k for k in (layer.name(), layer.id()) if k in units), None)
        if key:
            seen.add(key)
        unit = units[key] if key else _band_unit(layer)
        kind = layer.renderer().type()
        nodes = model.layerLegendNodes(node)
        if kind == "multibandcolor":  # three "Band n" swatches say nothing about the data
            QgsMapLayerLegendUtils.setLegendNodeOrder(node, [])
        elif kind in ("singlebandgray", "singlebandpseudocolor"):
            keep = []
            for i, leg in enumerate(nodes):
                if i == 0 and isinstance(leg, QgsSimpleLegendNode):
                    continue  # "Band 1 (Gray)": the band's name, not a class
                keep.append(i)
                if isinstance(leg, QgsColorRampLegendNode):
                    labels = _ramp_labels(layer, leg, unit)
                    if labels is not None:
                        QgsMapLayerLegendUtils.setLegendNodeColorRampSettings(node, i, labels)
            QgsMapLayerLegendUtils.setLegendNodeOrder(node, keep)
        if unit:
            node.setCustomProperty("legend/title-label", f"{layer.name()} ({unit})")
        model.refreshLayerLegend(node)
    unused = sorted(set(units) - seen)
    if unused:
        result.warn(
            "legend_units_unused",
            f"legend_units names no raster in the legend: {', '.join(unused)}.",
            Severity.WARNING,
        )


def _ramp_labels(layer: Any, node: Any, unit: str | None) -> Any:
    from qgis.core import QgsColorRampLegendNodeSettings

    renderer = layer.renderer()
    if renderer.type() == "singlebandgray":
        ce = renderer.contrastEnhancement()
        if ce is None:
            return None
        lo, hi = float(ce.minimumValue()), float(ce.maximumValue())
    else:
        fn = renderer.shader().rasterShaderFunction()
        lo, hi = float(fn.minimumValue()), float(fn.maximumValue())
    if not hi > lo:
        return None
    stats = layer.dataProvider().bandStatistics(renderer.inputBand(), extent=layer.extent(),
                                                sampleSize=1_000_000)  # fmt: skip
    eps = (hi - lo) * 1e-6
    places = _decimals(hi - lo)
    suffix = f" {unit}" if unit else ""
    low = ("≤ " if stats.minimumValue < lo - eps else "") + f"{lo:,.{places}f}{suffix}"
    high = ("≥ " if stats.maximumValue > hi + eps else "") + f"{hi:,.{places}f}{suffix}"
    settings = QgsColorRampLegendNodeSettings(node.settings())
    settings.setMinimumLabel(low)
    settings.setMaximumLabel(high)
    settings.setPrefix("")
    settings.setSuffix("")  # QGIS appends the suffix even to custom labels
    return settings


def _decimals(span: float) -> int:
    """Decimal places that show about three significant digits of a range."""
    import math

    return max(0, min(6, 3 - math.ceil(math.log10(span)))) if span > 0 else 0


def _band_unit(layer: Any) -> str | None:
    """The band's unit from the file (GDAL), e.g. "m" or "metre"; None if it has none."""
    if layer.providerType() != "gdal":
        return None
    try:
        from osgeo import gdal

        ds = gdal.Open(layer.source())
        if ds is None:
            return None
        band = ds.GetRasterBand(int(layer.renderer().inputBand()))
        unit = band.GetUnitType() if band is not None else ""
        return unit.strip() or None
    except (RuntimeError, ValueError):
        return None


# ---------------------------------------------------------------------------- atlas


def _coverage(ref: str, scale: float | None, margin: float) -> tuple[Any, bool]:
    """The atlas coverage layer and whether it holds points (checked)."""
    from qgis.core import QgsVectorLayer, QgsWkbTypes

    from mcp_for_qgis_host.toolsets.layers import resolve_layer

    cover = resolve_layer(ref)
    if not isinstance(cover, QgsVectorLayer) or not cover.isSpatial():
        raise ToolError(f"'{ref}' is not a vector layer with geometry.", code="invalid_arguments")
    points = QgsWkbTypes.geometryType(cover.wkbType()) == enum(
        QgsWkbTypes, "GeometryType", "PointGeometry"
    )
    if points and scale is None:
        raise ToolError(
            "A point coverage needs scale: a point has no size to zoom to.",
            code="invalid_arguments",
            hint="Pass scale, e.g. 25000 for 1:25,000.",
        )
    if scale is not None and scale <= 0:
        raise ToolError("scale must be positive.", code="invalid_arguments")
    if not 0 <= margin <= 2:
        raise ToolError("margin must be 0 to 2 (a fraction of the feature size).",
                        code="invalid_arguments")  # fmt: skip
    return cover, points


def _configure_atlas(layout: Any, map_item: Any, cover: Any, page_expr: str, *,
                     filter_text: str | None, sort_by: str | None, descending: bool,
                     scale: float | None, margin: float) -> int:  # fmt: skip
    """Turn the layout into an atlas over ``cover``; return the page count.

    Features without a geometry are filtered out: QGIS would draw them at the previous
    page's extent under their own title (measured).
    """
    atlas = layout.atlas()
    atlas.setCoverageLayer(cover)
    atlas.setEnabled(True)
    atlas.setPageNameExpression(page_expr)
    has_geometry = "$geometry IS NOT NULL AND NOT is_empty($geometry)"
    atlas.setFilterFeatures(True)
    # the line break ends a "--" comment at the end of the caller's filter
    atlas.setFilterExpression(
        f"({filter_text}\n) AND {has_geometry}" if filter_text else has_geometry
    )
    if sort_by:
        atlas.setSortFeatures(True)
        atlas.setSortExpression(sort_by)
        atlas.setSortAscending(not descending)
    map_item.setAtlasDriven(True)
    if scale is not None:  # points: one scale, centred on each point
        map_item.setAtlasScalingMode(enum(type(map_item), "AtlasScalingMode", "Fixed"))
        map_item.setScale(float(scale))
    else:
        map_item.setAtlasScalingMode(enum(type(map_item), "AtlasScalingMode", "Auto"))
        map_item.setAtlasMargin(margin)
    count = int(atlas.updateFeatures())
    if count == 0:
        raise ToolError(
            f"No feature of '{cover.name()}' "
            f"{'matches the filter and ' if filter_text else ''}has a geometry: the atlas would "
            "have no pages.",
            code="invalid_arguments",
        )
    return count


def _default_page_name(layer: Any) -> str:
    from qgis.PyQt.QtCore import QVariant

    for f in layer.fields():
        if f.type() == QVariant.String or f.typeName().lower() in ("string", "text", "varchar"):
            return f'"{f.name()}"'
    return "$id"


def _check_expression(text: str, layer: Any, what: str) -> None:
    from qgis.core import (
        QgsExpression,
        QgsExpressionContext,
        QgsExpressionContextUtils,
        QgsFeatureRequest,
    )

    expr = QgsExpression(text)
    if expr.hasParserError():
        raise ToolError(f"{what} is not a valid expression: {expr.parserErrorString()}",
                        code="invalid_expression")  # fmt: skip
    names = set(layer.fields().names())
    missing = sorted(c for c in expr.referencedColumns() if c not in names
                     and c != QgsFeatureRequest.ALL_ATTRIBUTES)  # fmt: skip
    if missing:  # QGIS reads an unknown field as NULL: the filter would silently match nothing
        raise ToolError(f"{what} names fields '{layer.name()}' does not have: "
                        f"{', '.join(missing)}.", code="invalid_expression",
                        hint=f"Fields: {', '.join(sorted(names))}")  # fmt: skip
    ctx = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    expr.prepare(ctx)
    feature = next(iter(layer.getFeatures(QgsFeatureRequest().setLimit(1))), None)
    if feature is not None:
        ctx.setFeature(feature)
        expr.evaluate(ctx)
        if expr.hasEvalError():
            raise ToolError(f"{what} fails on '{layer.name()}': {expr.evalErrorString()}",
                            code="invalid_expression",
                            hint=f"Fields: {', '.join(layer.fields().names())}")  # fmt: skip


def _count(layer: Any, filter_text: str | None) -> int:
    from qgis.core import QgsFeatureRequest

    if not filter_text:
        return int(layer.featureCount())
    request = QgsFeatureRequest().setFilterExpression(filter_text).setNoAttributes()
    return sum(1 for _ in layer.getFeatures(request))


def _atlas_map(layout: Any) -> Any:
    from qgis.core import QgsLayoutItemMap

    return next(i for i in _items(layout) if isinstance(i, QgsLayoutItemMap))


def _atlas_scalebar_units(layout: Any, map_item: Any, crs: Any) -> None:
    """Units from the first page; the bar then fits 25-60 mm on every page."""
    from qgis.core import Qgis, QgsLayoutItemScaleBar

    bar = next((i for i in _items(layout) if isinstance(i, QgsLayoutItemScaleBar)), None)
    if bar is None:
        return
    atlas = layout.atlas()
    atlas.beginRender()
    try:
        atlas.seekTo(0)
        km = _measure_map(map_item, crs).width_m >= 5000
    finally:
        atlas.endRender()
    bar.setUnits(Qgis.DistanceUnit.Kilometers if km else Qgis.DistanceUnit.Meters)
    bar.setUnitLabel("km" if km else "m")
    bar.setSegmentSizeMode(Qgis.ScaleBarSegmentSizeMode.FitWidth)
    bar.setMinimumBarWidth(25)
    bar.setMaximumBarWidth(60)
    bar.update()


def _atlas_to_pdf(atlas: Any, target: Any, dpi: int, count: int) -> list[Any]:
    """All pages into one PDF; returns the file once per page."""
    from qgis.core import QgsLayoutExporter

    settings = QgsLayoutExporter.PdfExportSettings()
    settings.dpi = dpi
    settings.rasterizeWholeImage = False
    status, error = QgsLayoutExporter.exportToPdf(atlas, str(target), settings)
    if status != enum(QgsLayoutExporter, "ExportResult", "Success") or not target.exists():
        raise ToolError(f"Atlas export failed ({_status_name(status)}): {error or 'no detail'}",
                        code="io_error")  # fmt: skip
    return [target] * count


def _atlas_to_files(atlas: Any, exporter: Any, folder: Any, fmt: str, dpi: int, *,
                    overwrite: bool) -> list[Any]:  # fmt: skip
    """One numbered file per page: ``001_<page name>.<fmt>``, so no page overwrites another.

    QGIS's own filename expression silently overwrote pages with equal names and turned a
    "/" in a name into a sub-folder (measured).
    """
    from qgis.core import QgsLayoutExporter

    from mcp_for_qgis_host import policy

    if folder.exists() and not folder.is_dir():
        raise ToolError(f"'{folder}' is a file; give a folder or a .pdf path.",
                        code="invalid_arguments")  # fmt: skip
    policy.current().check_write(folder)  # before the folder is made
    count = atlas.count()
    names = [atlas.nameForPage(i) for i in range(count)]
    width = max(3, len(str(count)))
    files = [folder / f"{i + 1:0{width}d}_{_safe_name(n)}.{fmt}" for i, n in enumerate(names)]
    clash = [f for f in files if f.exists()]
    if clash and not overwrite:
        raise ToolError(f"{len(clash)} file(s) exist, e.g. '{clash[0]}'.",
                        code="already_exists", hint="Pass overwrite=true.")  # fmt: skip
    for file in files:  # write policy and changes log, as for every other export
        guard_write(file)
    folder.mkdir(parents=True, exist_ok=True)
    success = enum(QgsLayoutExporter, "ExportResult", "Success")
    if not atlas.beginRender():
        raise ToolError("QGIS could not start the atlas.", code="io_error")
    try:
        for i, file in enumerate(files):
            atlas.seekTo(i)
            if fmt == "pdf":
                pdf = QgsLayoutExporter.PdfExportSettings()
                pdf.dpi = dpi
                status = exporter.exportToPdf(str(file), pdf)
            else:
                img = QgsLayoutExporter.ImageExportSettings()
                img.dpi = dpi
                status = exporter.exportToImage(str(file), img)
            if status != success or not file.exists():
                raise ToolError(
                    f"Page {i + 1} ('{names[i]}') failed ({_status_name(status)}): "
                    f"{exporter.errorMessage() or 'no detail'}",
                    code="io_error",
                )
    finally:
        atlas.endRender()
    return files


def _atlas_pages(layout: Any, files: list[str]) -> list[AtlasPage]:
    atlas = layout.atlas()
    map_item = _atlas_map(layout)
    out = []
    atlas.beginRender()
    try:
        for i in range(min(len(files), 100)):
            atlas.seekTo(i)
            out.append(
                AtlasPage(i + 1, atlas.nameForPage(i), files[i], round(float(map_item.scale()), 1))
            )
    finally:
        atlas.endRender()
    return out


def _safe_name(name: str) -> str:
    import re

    return re.sub(r"[^\w\-]+", "_", name).strip("_")[:60] or "page"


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


def _add_map(layout: Any, spec: PageSpec, box: Box) -> Any:
    from qgis.core import QgsLayoutItemMap

    item = QgsLayoutItemMap(layout)
    item.setId("map")
    layout.addLayoutItem(item)
    _place(item, box)
    item.setCrs(spec.crs)
    if spec.theme:
        item.setFollowVisibilityPreset(True)
        item.setFollowVisibilityPresetName(spec.theme)
    else:
        item.setLayers(spec.layers)
        item.setKeepLayerSet(True)
    item.setFrameEnabled(True)
    item.zoomToExtent(spec.rect)
    if spec.grid:
        _add_grid(item, spec.crs)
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
    from mcp_for_qgis_host.toolsets.layers import resolve_layer

    if refs is not None:
        return [resolve_layer(r) for r in refs]
    return [lyr for lyr in map_layers if lyr.providerType() != "wms"]


def _add_legend(
    layout: Any,
    map_item: Any,
    layers: list[Any],
    box: tuple[float, float, float, float],
    *,
    units: dict[str, str],
    result: ToolResult[Any],
) -> tuple[float, float]:  # fmt: skip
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
    _raster_legend(legend.model(), units, result)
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
    return width, height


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


def _add_scalebar(layout: Any, map_item: Any, crs: Any, result: ToolResult[Any], *,
                  atlas: bool = False) -> Any:  # fmt: skip
    from qgis.core import Qgis, QgsLayoutItemScaleBar

    bar = QgsLayoutItemScaleBar(layout)
    bar.setId("scalebar")
    bar.setStyle("Single Box")
    bar.setLinkedMap(map_item)
    ground = _measure_map(map_item, crs)
    if atlas and not ground.qgis_right:
        ground = _give_project_ellipsoid(map_item, crs, ground, result)
    width_m = ground.width_m
    km = width_m >= 5000
    units = Qgis.DistanceUnit.Kilometers if km else Qgis.DistanceUnit.Meters
    bar.setUnits(units)
    bar.setUnitLabel("km" if km else "m")
    bar.setNumberOfSegmentsLeft(0)
    span = width_m / (1000 if km else 1)  # map width in bar units
    frame_mm = float(map_item.sizeWithUnits().width())
    per_unit = frame_mm / span if span > 0 else 1.0  # mm of page per bar unit
    # segments long enough for their labels ("1,000" needs ~12 mm), about a quarter of the map
    seg = _nice_step(max(span / 16, SEGMENT_MM / per_unit))
    count = int(max(0.25 * frame_mm, 30.0) / (seg * per_unit))
    bar.setNumberOfSegments(max(2, min(4, count)))
    bar.setUnitsPerSegment(seg)
    if not ground.qgis_right and not atlas and span > 0:
        # QGIS would size the bar from map units. Size it here from the ground distance instead:
        # segments in map units, labelled in km or m.
        per_bar_unit = float(map_item.extent().width()) / span  # map units per km (or m)
        bar.setUnits(Qgis.DistanceUnit.Unknown)
        bar.setMapUnitsPerScaleBarUnit(per_bar_unit)
        bar.setUnitsPerSegment(seg * per_bar_unit)
    bar.setBackgroundEnabled(True)
    layout.addLayoutItem(bar)
    bar.update()
    bar.resizeToMinimumWidth()
    _scale_warnings(ground, crs, result, atlas=atlas)
    return bar


def _give_project_ellipsoid(
    map_item: Any, crs: Any, ground: Ground, result: ToolResult[Any]
) -> Ground:
    """Set the project ellipsoid so QGIS sizes an atlas scale bar on the ground.

    Every atlas page has its own extent and QGIS sizes the bar again on each. Without a
    project ellipsoid it does that from map units, which no fixed setting of the bar can
    correct (the error changes with latitude). With one, QGIS measures each page itself.
    """
    from qgis.core import QgsProject

    project = QgsProject.instance()
    project.setEllipsoid(ground.ellipsoid)
    again = _measure_map(map_item, crs)
    if not again.qgis_right:  # QGIS does not know this ellipsoid: leave the project as it was
        project.setEllipsoid("NONE")
        return ground
    result.warn(
        "project_ellipsoid_set",
        f"The project had no ellipsoid, so QGIS would have sized the scale bar from map units "
        f"({ground.stretch:.2f} times the ground distance on the first page). The project "
        f"ellipsoid is now {ground.ellipsoid} (the map CRS's own), and each page's scale bar "
        "is measured on it. Measures in MCP for QGIS were already ellipsoidal; in QGIS itself, "
        "measure tools and $area now use this ellipsoid too.",
        Severity.WARNING,
        ellipsoid=ground.ellipsoid,
        stretch=round(ground.stretch, 4),
    )
    return again


def _scale_warnings(ground: Ground, crs: Any, result: ToolResult[Any], *, atlas: bool) -> None:
    """Say how far the scale bar can be trusted."""
    where = (
        f"on the ellipsoid ({ground.ellipsoid}"
        + ("" if ground.from_project else ", from the map CRS: the project has none")
        + ")"
    )
    if not ground.qgis_right and atlas:
        # every page has its own extent, and QGIS sizes the bar from map units on each
        result.warn(
            "scalebar_wrong",
            f"The scale bar is wrong: the project has no ellipsoid, so QGIS sizes it from map "
            f"units, and in {crs.authid()} those are {ground.stretch:.2f} times the ground "
            f"distance on the first page (the bar is drawn {1 / ground.stretch:.2f} times its "
            "true length). Set a projected project CRS that keeps distances (crs."
            "suggest_projected, project.set_crs) and make the atlas again.",
            Severity.CRITICAL,
            stretch=round(ground.stretch, 4),
        )
    elif crs.isGeographic():
        result.warn(
            "scalebar_geographic",
            f"The map is in degrees; the scale bar is measured {where} at the map centre "
            "and is only exact there.",
            Severity.INFO,
        )
    elif ground.distorted:
        result.warn(
            "scalebar_projection_scale",
            f"{crs.authid()} does not keep distances: at the map centre a distance on the map "
            f"is {ground.stretch:.2f} times the distance on the ground, and the factor changes "
            f"across the map. The scale bar shows ground distance, measured {where} at the map "
            "centre; the map scale (1:n) is the projection's, not the ground's. For a map to "
            "measure on, use a projected CRS for the area (crs.suggest_projected).",
            Severity.WARNING,
            stretch=round(ground.stretch, 4),
        )


@dataclass
class Ground:
    """How the map's width compares with the ground (internal).

    Args:
        width_m: Width the scale bar is sized for, in metres, along the middle of the map.
        stretch: Map distance divided by ground distance at the map centre (for degrees:
            counted as QGIS does without an ellipsoid, 111.3 km each).
        distorted: The map CRS is in degrees, or its distances are off by more than
            SCALE_TOLERANCE.
        qgis_right: QGIS itself sizes a scale bar correctly for this map.
        ellipsoid: Ellipsoid the ground distance was measured on.
        from_project: The ellipsoid is the project's (else the map CRS's own).
    """

    width_m: float
    stretch: float
    distorted: bool
    qgis_right: bool
    ellipsoid: str
    from_project: bool


def _measure_map(map_item: Any, crs: Any) -> Ground:
    """Measure the map's width on the ground and decide who sizes the scale bar.

    QGIS measures a scale bar on the project's ellipsoid. An MCP for QGIS project often has none
    (ellipsoid NONE); QGIS then takes map units as ground distance, which is right for UTM
    and the like, but not for degrees (a degree of longitude counted as 111.3 km at any
    latitude) nor for Web Mercator (distances stretched by 1/cos(latitude)).
    """
    from qgis.core import QgsDistanceArea, QgsPointXY, QgsProject

    project = QgsProject.instance()
    ext = map_item.extent()
    planar = float(ext.width()) * _metres_per_unit(crs)
    named = project.ellipsoid()
    from_project = bool(named) and named.upper() != "NONE"
    ellipsoid = named if from_project else (crs.ellipsoidAcronym() or "EPSG:7030")
    da = QgsDistanceArea()
    da.setSourceCrs(crs, project.transformContext())
    measured = 0.0
    if da.setEllipsoid(ellipsoid):
        y = ext.center().y()
        measured = float(
            da.measureLine(QgsPointXY(ext.xMinimum(), y), QgsPointXY(ext.xMaximum(), y))
        )
    if not measured > 0:  # no ellipsoid for this CRS: map units are all there is
        return Ground(planar, 1.0, False, True, ellipsoid, from_project)
    stretch = planar / measured
    distorted = bool(crs.isGeographic()) or abs(stretch - 1.0) > SCALE_TOLERANCE
    # QGIS draws the measured width with a project ellipsoid, else the planar one
    width = measured if (from_project or distorted) else planar
    return Ground(width, stretch, distorted, from_project or not distorted, ellipsoid, from_project)


def _metres_per_unit(crs: Any) -> float:
    from qgis.core import Qgis, QgsUnitTypes

    return float(QgsUnitTypes.fromUnitToUnitFactor(crs.mapUnits(), Qgis.DistanceUnit.Meters))


def _add_north_arrow(layout: Any, map_item: Any, pos: tuple[float, float]) -> None:
    from qgis.core import QgsLayoutItemPicture

    arrow = QgsLayoutItemPicture(layout)
    arrow.setId("north_arrow")
    arrow.setPicturePath(":/images/north_arrows/layout_default_north_arrow.svg")
    arrow.setLinkedMap(map_item)
    # True north, not the grid's: they differ by the convergence angle, which is large in
    # conic and polar CRSs. QGIS turns the arrow as the map moves.
    arrow.setNorthMode(enum(type(arrow), "NorthMode", "TrueNorth"))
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
