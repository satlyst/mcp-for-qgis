# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Style toolset: symbology for vector and raster layers, labels, QML files.

Every style result lists its classes (values and colours), so the agent can describe the legend
without guessing, and points to ``map.render`` to check it by eye.
"""

from __future__ import annotations

import dataclasses
import math
import os
from dataclasses import dataclass
from typing import Any, Literal

from mcp_for_qgis_host.attributes import canonical_fields, vector_layer
from mcp_for_qgis_host.compat import enum
from mcp_for_qgis_host.paths import guard_write, is_remote
from mcp_for_qgis_host.refs import FileIn, FileOut, LayerRef
from mcp_for_qgis_host.toolsets.layers import resolve_layer
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool

#: Most categories a categorized style will create.
MAX_CATEGORIES = 60
#: Pixels QGIS reads to estimate a raster's statistics when it does not read them all.
SAMPLE_PIXELS = 250_000
#: Largest local raster (pixels) whose min/max are computed from every pixel (about 0.2 s).
EXACT_PIXELS = 25_000_000
#: Metres per degree of latitude (for hillshades on geographic DEMs).
METRES_PER_DEGREE = 111_320.0

VectorMode = Literal["single", "categorized", "graduated"]
RasterMode = Literal["gray", "pseudocolor", "rgb", "hillshade"]
Method = Literal["quantile", "equal", "jenks", "pretty", "stddev", "log"]
Stretch = Literal["minmax", "percent", "stddev"]

_METHOD_IDS = {
    "quantile": "Quantile",
    "equal": "EqualInterval",
    "jenks": "Jenks",
    "pretty": "Pretty",
    "stddev": "StdDev",
    "log": "Logarithmic",
}


@dataclass
class StyleClass:
    """One legend entry.

    Args:
        label: Legend label.
        color: Colour as #rrggbb (or #rrggbbaa when translucent).
        value: The category value (categorized) or the ramp stop (rasters).
        lower: Lower bound (graduated).
        upper: Upper bound (graduated).
        count: Features in the class, when counted.
    """

    label: str
    color: str
    value: Any = None
    lower: float | None = None
    upper: float | None = None
    count: int | None = None


@dataclass
class StyleResult:
    """The style now applied to a layer.

    Args:
        layer: Layer name.
        renderer: QGIS renderer type.
        field: Field or band styled.
        min: Lowest value of the colour scale (rasters, graduated).
        max: Highest value of the colour scale.
        classes: Legend entries.
        units: Units of sizes and widths (millimetres on the map).
    """

    layer: str
    renderer: str
    field: str | None = None
    min: float | None = None
    max: float | None = None
    classes: list[StyleClass] = dataclasses.field(default_factory=list)
    units: str = "sizes and widths in millimetres"


@dataclass
class QmlResult:
    """A QML style file read or written."""

    layer: str
    path: str


class StyleToolset(Toolset):
    """Layer symbology."""

    name = "style"
    description = (
        "Style layers: single/categorized/graduated vectors, gray/pseudocolor/RGB/hillshade "
        "rasters, labels, QML files. Results list the legend classes."
    )

    @tool(idempotent=True)
    def vector(
        self,
        layer: LayerRef,
        mode: VectorMode = "single",
        *,
        field: str | None = None,
        color: str | None = None,
        ramp: str | None = None,
        classes: int = 5,
        method: Method = "quantile",
        opacity: float = 1.0,
        stroke_color: str | None = None,
        stroke_width: float | None = None,
        size: float | None = None,
    ) -> ToolResult[StyleResult]:
        """Style a vector layer.

        Args:
            layer: Vector layer id or name.
            mode: single (one symbol), categorized (one colour per value) or graduated
                (classes of a numeric field).
            field: Field for categorized and graduated (or an expression for graduated).
            color: Fill/line colour for single (#rrggbb or a name like "steelblue").
            ramp: Colour ramp for categorized/graduated, e.g. Viridis, Blues, RdYlGn, Spectral.
            classes: Number of classes (graduated).
            method: Class breaks (graduated): quantile, equal, jenks, pretty, stddev, log.
            opacity: 0 (invisible) to 1 (opaque).
            stroke_color: Outline colour (polygons, points).
            stroke_width: Outline or line width in millimetres.
            size: Point size in millimetres.
        """
        lyr = vector_layer(resolve_layer(layer))
        if not 0 <= opacity <= 1:
            raise ToolError("opacity must be between 0 and 1.", code="invalid_arguments")
        result: ToolResult[StyleResult] = ToolResult()
        base = _base_symbol(
            lyr,
            color=color,
            stroke_color=stroke_color,
            stroke_width=stroke_width,
            size=size,
            opacity=opacity,
        )
        out = StyleResult(lyr.name(), mode)
        if mode == "single":
            from qgis.core import QgsSingleSymbolRenderer

            if field:  # asking for a field and getting one colour is a wrong map, not a style
                raise ToolError(
                    f"field ('{field}') is not used by mode 'single', which draws every "
                    "feature alike.",
                    code="invalid_arguments",
                    hint="Pass mode='categorized' (one colour per value) or 'graduated' "
                    "(classes of numbers), or leave field out.",
                )

            renderer: Any = QgsSingleSymbolRenderer(base)
            out.renderer = "singleSymbol"
            out.classes = [StyleClass(lyr.name(), _hex(base.color()))]
        else:
            if not field:
                raise ToolError(f"mode '{mode}' needs a field.", code="invalid_arguments")
            color_ramp = _ramp(ramp or ("Spectral" if mode == "categorized" else "Viridis"))
            if mode == "categorized":
                renderer = _categorized(
                    lyr, field, base=base, ramp=color_ramp, out=out, result=result
                )
            else:
                renderer = _graduated(
                    lyr,
                    field,
                    base=base,
                    ramp=color_ramp,
                    classes=classes,
                    method=method,
                    out=out,
                    result=result,
                )
        lyr.setRenderer(renderer)
        _changed(lyr)
        result.data = out
        return result

    @tool(idempotent=True)
    def raster(
        self,
        layer: LayerRef,
        mode: RasterMode = "pseudocolor",
        *,
        band: int = 1,
        bands: list[int] | None = None,
        ramp: str = "Viridis",
        stretch: Stretch = "percent",
        min: float | None = None,
        max: float | None = None,
        classes: int = 7,
        invert: bool = False,
        azimuth: float = 315.0,
        altitude: float = 45.0,
        z_factor: float | None = None,
        opacity: float = 1.0,
    ) -> ToolResult[StyleResult]:
        """Style a raster layer.

        The colour scale runs from ``min`` to ``max``; when not given they come from the data
        (``stretch``: percent = 2-98% cumulative cut, minmax, stddev = mean ± 2 sd), ignoring
        no-data.

        Args:
            layer: Raster layer id or name.
            mode: gray, pseudocolor (colour ramp), rgb (three bands) or hillshade (from a DEM;
                a quick preview: QGIS's live hillshade shows a faint grid at full resolution,
                so for a finished map compute one with processing native:hillshade).
            band: Band for gray, pseudocolor and hillshade.
            bands: [red, green, blue] bands for rgb (default 1, 2, 3).
            ramp: Colour ramp for pseudocolor, e.g. Viridis, Spectral, RdYlGn, Blues, Turbo.
            stretch: How min/max are found when not given: percent, minmax or stddev.
            min: Value at the start of the colour scale.
            max: Value at the end of the colour scale.
            classes: Colour stops for pseudocolor.
            invert: Reverse the colour ramp.
            azimuth: Sun direction for hillshade, degrees clockwise from north.
            altitude: Sun height for hillshade, degrees above the horizon.
            z_factor: Vertical exaggeration for hillshade (default: 1, or the degree-to-metre
                factor when the DEM is in a geographic CRS).
            opacity: 0 (invisible) to 1 (opaque).
        """
        from qgis.core import QgsRasterLayer

        lyr = resolve_layer(layer)
        if not isinstance(lyr, QgsRasterLayer):
            raise ToolError(
                f"'{lyr.name()}' is not a raster layer.",
                code="invalid_arguments",
                hint="For vector layers use style.vector.",
            )
        if not 0 <= opacity <= 1:
            raise ToolError("opacity must be between 0 and 1.", code="invalid_arguments")
        count = lyr.bandCount()
        wanted = (bands or [1, 2, 3]) if mode == "rgb" else [band]
        if mode == "rgb" and len(wanted) != 3:
            raise ToolError("bands must be [red, green, blue].", code="invalid_arguments")
        bad = [b for b in wanted if not 1 <= b <= count]
        if bad:
            raise ToolError(
                f"'{lyr.name()}' has bands 1 to {count}; no band {bad}.",
                code="invalid_arguments",
            )
        result: ToolResult[StyleResult] = ToolResult()
        out = StyleResult(lyr.name(), mode, field=f"band {band}" if mode != "rgb" else
                          "bands " + ", ".join(map(str, wanted)), units="")  # fmt: skip
        provider = lyr.dataProvider()
        if mode == "hillshade":
            renderer = _hillshade(
                lyr,
                band,
                azimuth=azimuth,
                altitude=altitude,
                z_factor=z_factor,
                out=out,
                result=result,
            )
        elif mode == "rgb":
            renderer = _rgb(lyr, wanted, stretch=stretch, lo=min, hi=max, out=out, result=result)
        else:
            lo, hi = _range(lyr, band, stretch=stretch, lo=min, hi=max, result=result)
            out.min, out.max = lo, hi
            if mode == "gray":
                from qgis.core import QgsSingleBandGrayRenderer

                renderer = QgsSingleBandGrayRenderer(provider, band)
                renderer.setContrastEnhancement(_contrast(provider, band, lo, hi))
                out.classes = [
                    StyleClass(_num(lo), "#000000", lo),
                    StyleClass(_num(hi), "#ffffff", hi),
                ]
            else:
                renderer = _pseudocolor(
                    provider,
                    band,
                    ramp=_ramp(ramp),
                    lo=lo,
                    hi=hi,
                    classes=classes,
                    invert=invert,
                    out=out,
                )
        renderer.setOpacity(opacity)
        lyr.setRenderer(renderer)
        _changed(lyr)
        result.data = out
        return result

    @tool(idempotent=True)
    def labels(
        self,
        layer: LayerRef,
        field: str | None = None,
        *,
        expression: str | None = None,
        size: float = 9.0,
        color: str = "#000000",
        buffer_color: str | None = "#ffffff",
        buffer_size: float = 1.0,
        enabled: bool = True,
    ) -> ToolResult[StyleResult]:
        """Label a vector layer by a field or an expression (or turn labels off).

        Args:
            layer: Vector layer id or name.
            field: Field to label with.
            expression: QGIS expression instead of a field,
                e.g. ``"name" || ' (' || "elev" || ' m)'``.
            size: Text size in points.
            color: Text colour.
            buffer_color: Halo colour around the text (null for none).
            buffer_size: Halo width in millimetres.
            enabled: False turns labels off.
        """
        from qgis.core import (
            QgsPalLayerSettings,
            QgsTextBufferSettings,
            QgsTextFormat,
            QgsVectorLayerSimpleLabeling,
        )

        from mcp_for_qgis_host.exprs import prepare

        lyr = vector_layer(resolve_layer(layer))
        result: ToolResult[StyleResult] = ToolResult()
        out = StyleResult(lyr.name(), "labels", units="text size in points, halo in millimetres")
        if not enabled:
            lyr.setLabelsEnabled(False)
            _changed(lyr)
            out.renderer = "labels off"
            result.data = out
            return result
        if bool(field) == bool(expression):
            raise ToolError("Give exactly one of field or expression.", code="invalid_arguments")
        settings = QgsPalLayerSettings()
        if field:
            settings.fieldName = canonical_fields(lyr, [field], result)[0]
            settings.isExpression = False
            out.field = settings.fieldName
        else:
            # QGIS reads an unknown field as NULL: every label would be empty, silently
            prepare(str(expression), lyr, result, what="label expression")
            settings.fieldName = str(expression)
            settings.isExpression = True
            out.field = str(expression)
        fmt = QgsTextFormat()
        fmt.setSize(size)
        fmt.setColor(_color(color))
        if buffer_color:
            buf = QgsTextBufferSettings()
            buf.setEnabled(True)
            buf.setColor(_color(buffer_color))
            buf.setSize(buffer_size)
            fmt.setBuffer(buf)
        settings.setFormat(fmt)
        lyr.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        lyr.setLabelsEnabled(True)
        _changed(lyr)
        result.data = out
        return result

    @tool(destructive=False)
    def save_qml(
        self, layer: LayerRef, path: FileOut, *, overwrite: bool = False
    ) -> ToolResult[QmlResult]:
        """Save a layer's style to a QML file.

        Args:
            layer: Layer id or name.
            path: Absolute path ending in .qml.
            overwrite: Replace an existing file.
        """
        lyr = resolve_layer(layer)
        target = _qml_path(path)
        if os.path.exists(target) and not overwrite:
            raise ToolError(f"{target} exists.", code="already_exists",
                            hint="Pass overwrite=true to replace it.")  # fmt: skip
        if not os.path.isdir(os.path.dirname(target)):
            raise ToolError(f"Folder {os.path.dirname(target)} does not exist.", code="not_found")
        guard_write(target)
        message, ok = lyr.saveNamedStyle(target)
        if not ok:
            raise ToolError(f"Could not save the style: {message}", code="io_error")
        return ToolResult(data=QmlResult(lyr.name(), target))

    @tool(idempotent=True)
    def load_qml(self, layer: LayerRef, path: FileIn) -> ToolResult[QmlResult]:
        """Apply a style from a QML file.

        Args:
            layer: Layer id or name.
            path: Absolute path of the .qml file.
        """
        lyr = resolve_layer(layer)
        target = _qml_path(path)
        if not os.path.isfile(target):
            raise ToolError(f"{target} does not exist.", code="not_found")
        message, ok = lyr.loadNamedStyle(target)
        if not ok:
            raise ToolError(f"Could not load the style: {message}", code="invalid_arguments")
        _changed(lyr)
        return ToolResult(data=QmlResult(lyr.name(), target))


# ---------------------------------------------------------------------------- helpers


def _qml_path(path: str) -> str:
    if not os.path.isabs(path):
        raise ToolError("path must be absolute.", code="invalid_arguments")
    if not path.lower().endswith(".qml"):
        raise ToolError("path must end in .qml.", code="invalid_arguments")
    return os.path.normpath(path)


def _changed(layer: Any) -> None:
    from qgis.core import QgsProject

    layer.triggerRepaint()
    QgsProject.instance().setDirty(True)


def _color(value: str) -> Any:
    from qgis.PyQt.QtGui import QColor

    c = QColor(value)
    if not c.isValid():
        raise ToolError(
            f"'{value}' is not a colour.",
            code="invalid_arguments",
            hint='Use #rrggbb, #rrggbbaa or a name such as "steelblue".',
        )
    return c


def _hex(c: Any) -> str:
    base = f"#{c.red():02x}{c.green():02x}{c.blue():02x}"
    return base if c.alpha() == 255 else base + f"{c.alpha():02x}"


def _num(v: float) -> str:
    return f"{v:.6g}"


def _ramp(name: str) -> Any:
    from qgis.core import QgsStyle

    style = QgsStyle.defaultStyle()
    names = list(style.colorRampNames())
    match = next((n for n in names if n.lower() == name.lower()), None)
    if match is None:
        import difflib

        close = difflib.get_close_matches(name, names, n=3, cutoff=0.4)
        raise ToolError(
            f"No colour ramp '{name}'.",
            code="not_found",
            hint=(f"Did you mean {', '.join(close)}? " if close else "")
            + f"Ramps: {', '.join(names)}",
        )
    return style.colorRamp(match)


def _base_symbol(
    layer: Any,
    *,
    color: str | None,
    stroke_color: str | None,
    stroke_width: float | None,
    size: float | None,
    opacity: float,
) -> Any:
    from qgis.core import QgsSymbol

    symbol = QgsSymbol.defaultSymbol(layer.geometryType())
    if symbol is None:
        raise ToolError(f"'{layer.name()}' has no geometry to style.", code="invalid_arguments")
    if color:
        symbol.setColor(_color(color))
    symbol.setOpacity(opacity)
    kind = type(symbol).__name__
    if size is not None and kind == "QgsMarkerSymbol":
        symbol.setSize(size)
    for i in range(symbol.symbolLayerCount()):
        sl = symbol.symbolLayer(i)
        if stroke_color and hasattr(sl, "setStrokeColor"):
            sl.setStrokeColor(_color(stroke_color))
        if stroke_width is not None:
            if kind == "QgsLineSymbol" and hasattr(sl, "setWidth"):
                sl.setWidth(stroke_width)
            elif hasattr(sl, "setStrokeWidth"):
                sl.setStrokeWidth(stroke_width)
    return symbol


def _categorized(
    layer: Any, name: str, *, base: Any, ramp: Any, out: StyleResult, result: ToolResult[Any]
) -> Any:
    from qgis.core import QgsCategorizedSymbolRenderer, QgsRendererCategory

    name = canonical_fields(layer, [name], result)[0]
    idx = layer.fields().indexOf(name)
    # two more than the cap: NULL may be among them, and it is not a category
    found = layer.uniqueValues(idx, MAX_CATEGORIES + 2)
    values = sorted((v for v in found if not _is_null(v)), key=_category_order)
    if len(values) > MAX_CATEGORIES:
        raise ToolError(
            f"'{name}' has more than {MAX_CATEGORIES} distinct values; a categorized style "
            "would be unreadable.",
            code="invalid_arguments",
            hint="Use mode='graduated' for numbers, or style a field with fewer values.",
        )
    if not values:
        raise ToolError(f"'{name}' has no values to categorize.", code="invalid_arguments")
    categories = []
    n = len(values)
    for i, value in enumerate(values):
        symbol = base.clone()
        symbol.setColor(ramp.color(i / (n - 1) if n > 1 else 0.5))
        label = str(value)
        categories.append(QgsRendererCategory(value, symbol, label))
        out.classes.append(StyleClass(label, _hex(symbol.color()), value=_plain(value)))
    out.renderer = "categorizedSymbol"
    out.field = name
    nulls = _null_count(layer, name)
    if nulls:
        result.warn(
            "null_values",
            f"{nulls} feature(s) have no value (NULL) in '{name}': they get no symbol and are "
            "not drawn. Fill the field, or style them with a rule.",
            Severity.WARNING,
            features=nulls,
        )
    return QgsCategorizedSymbolRenderer(name, categories)


def _is_null(value: Any) -> bool:
    """True for NULL as PyQGIS gives it: None, or a null QVariant (PyQt5)."""
    return value is None or bool(hasattr(value, "isNull") and value.isNull())


def _category_order(value: Any) -> tuple[int, float, str]:
    """Numbers in numeric order (0, 1, 2, 10, not 0, 1, 10, 2), then everything else as text."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (0, float(value), "")
    return (1, 0.0, str(value))


def _null_count(layer: Any, name: str) -> int:
    from qgis.core import QgsExpression, QgsFeatureRequest

    from mcp_for_qgis_host.compat import no_geometry_flag

    request = QgsFeatureRequest().setFilterExpression(
        f"{QgsExpression.quotedColumnRef(name)} IS NULL"
    )
    request.setFlags(no_geometry_flag())
    request.setNoAttributes()
    return sum(1 for _ in layer.getFeatures(request))


def _graduated(
    layer: Any,
    name: str,
    *,
    base: Any,
    ramp: Any,
    classes: int,
    method: Method,
    out: StyleResult,
    result: ToolResult[Any],
) -> Any:
    from qgis.core import QgsApplication, QgsGraduatedSymbolRenderer

    if not 2 <= classes <= 20:
        raise ToolError("classes must be 2 to 20.", code="invalid_arguments")
    fields = layer.fields()
    if fields.lookupField(name) >= 0:
        name = canonical_fields(layer, [name], result)[0]
        if not fields.field(name).isNumeric():
            raise ToolError(
                f"'{name}' is {fields.field(name).typeName()}, not numeric; graduated styles "
                "need numbers.",
                code="invalid_arguments",
                hint="Use mode='categorized' for text values.",
            )
    else:  # an expression: every field it reads must exist
        from qgis.core import QgsExpression, QgsFeatureRequest

        expr = QgsExpression(name)
        if expr.hasParserError():
            raise ToolError(
                f"'{name}' is neither a field of '{layer.name()}' nor a valid expression: "
                f"{expr.parserErrorString().strip()}",
                code="invalid_arguments",
                hint=f"Fields: {', '.join(f.name() for f in fields)[:400]}",
            )
        known = {f.name() for f in fields}
        unknown = [c for c in expr.referencedColumns()
                   if c not in known and c != QgsFeatureRequest.ALL_ATTRIBUTES]  # fmt: skip
        if unknown:
            canonical_fields(layer, unknown, None)  # not_found, with the closest names
    if method == "log":
        # Checked here, not from the breaks: QGIS versions differ in what they return for a
        # logarithm of zero or a negative number (NaN breaks, or classes that hide the values).
        from qgis.core import QgsAggregateCalculator

        lowest, found = layer.aggregate(QgsAggregateCalculator.Aggregate.Min, name)
        if found and lowest is not None and float(lowest) <= 0:
            raise ToolError(
                f"No log classes could be made from '{name}': logarithmic classes need values "
                f"above 0, and its lowest value is {float(lowest):g}.",
                code="invalid_arguments",
                hint="Use another method (quantile, jenks, equal), or style an expression that "
                "is always above 0.",
            )
    renderer = QgsGraduatedSymbolRenderer(name)
    renderer.setSourceSymbol(base.clone())
    renderer.setSourceColorRamp(ramp.clone())
    renderer.setClassificationMethod(
        QgsApplication.classificationMethodRegistry().method(_METHOD_IDS[method])
    )
    renderer.updateClasses(layer, classes)
    renderer.updateColorRamp(ramp.clone())
    ranges = renderer.ranges()
    if any(not (math.isfinite(r.lowerValue()) and math.isfinite(r.upperValue())) for r in ranges):
        # a logarithm of zero or a negative number: QGIS returns breaks that are not numbers
        raise ToolError(
            f"No {method} classes could be made from '{name}'"
            + (": logarithmic classes need values above 0, and it has values of 0 or below."
               if method == "log" else ": its values gave breaks that are not numbers."),
            code="invalid_arguments",
            hint="Use another method (quantile, jenks, equal), or style an expression that "
            "is always above 0.",
        )  # fmt: skip
    if ranges:
        _tidy_labels(renderer, ranges[0].lowerValue(), ranges[-1].upperValue(), len(ranges))
        ranges = renderer.ranges()
    if not ranges:
        raise ToolError(
            f"No classes could be made from '{name}' (all empty or one value?).",
            code="invalid_arguments",
        )
    for r in ranges:
        out.classes.append(
            StyleClass(
                r.label(), _hex(r.symbol().color()), lower=r.lowerValue(), upper=r.upperValue()
            )
        )
    if len(ranges) < classes:
        result.warn(
            "fewer_classes",
            f"Only {len(ranges)} of {classes} classes could be made (too few distinct values).",
            Severity.INFO,
        )
    out.renderer = "graduatedSymbol"
    out.field = name
    out.min, out.max = ranges[0].lowerValue(), ranges[-1].upperValue()
    return renderer


def _tidy_labels(renderer: Any, lo: float, hi: float, n: int) -> None:
    """Legend labels with the decimals the class width needs: 895 - 1,178, not 1,177.6667."""
    import math

    step = (hi - lo) / max(n, 1)
    decimals = 0 if step <= 0 else max(0, min(6, 1 - math.floor(math.log10(step))))
    method = renderer.classificationMethod()
    if method is not None:
        method.setLabelPrecision(decimals)
        method.setLabelTrimTrailingZeroes(True)
        renderer.updateRangeLabels()


def _plain(value: Any) -> Any:
    from mcp_for_qgis_host.attributes import to_json

    return to_json(value)


def _range(
    layer: Any,
    band: int,
    *,
    stretch: Stretch,
    lo: float | None,
    hi: float | None,
    result: ToolResult[Any],
) -> tuple[float, float]:
    """The colour scale's min and max, from the arguments or the data."""
    provider = layer.dataProvider()
    if lo is None or hi is None:
        # Every pixel of a local file of moderate size (sample size 0), else a sample: reading
        # all of a huge or remote raster would take minutes.
        pixels = int(layer.width()) * int(layer.height())
        exact = (
            0 < pixels <= EXACT_PIXELS
            and layer.providerType() == "gdal"
            and not is_remote(layer.source())
        )
        sample = 0 if exact or pixels <= SAMPLE_PIXELS else SAMPLE_PIXELS
        if sample and not any(w.code == "approximate_range" for w in result.warnings):
            result.warn(
                "approximate_range",
                f"The colour scale's min and max are approximate: they come from a sample of "
                f"about {SAMPLE_PIXELS:,} of the raster's {pixels:,} pixels, so single extreme "
                "values can be missed. Pass min and max for an exact scale.",
                Severity.INFO,
                sample_pixels=SAMPLE_PIXELS,
                pixels=pixels,
            )
        # Keyword form: picks the QGIS >= 3.40 overload (default: all statistics).
        stats = provider.bandStatistics(band, extent=layer.extent(), sampleSize=sample)
        dlo, dhi = stats.minimumValue, stats.maximumValue
        if stretch == "stddev":
            dlo, dhi = stats.mean - 2 * stats.stdDev, stats.mean + 2 * stats.stdDev
        elif stretch == "percent" and dhi > dlo:
            # Newer GDAL returns NaN for the cut of a constant band; keep min/max then.
            clo, chi = provider.cumulativeCut(band, 0.02, 0.98, layer.extent(), sample)
            if math.isfinite(clo) and math.isfinite(chi) and chi > clo:
                dlo, dhi = clo, chi
        lo = dlo if lo is None else lo
        hi = dhi if hi is None else hi
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ToolError(
            f"Band {band} of '{layer.name()}' has no valid values to scale colours by.",
            code="invalid_arguments",
            hint="Give min and max, or check the no-data value.",
        )
    if hi <= lo:
        result.warn(
            "flat_band",
            f"Band {band} has a single value ({_num(lo)}); the style shows one colour.",
            Severity.WARNING,
        )
        hi = lo + 1
    return float(lo), float(hi)


def _contrast(provider: Any, band: int, lo: float, hi: float) -> Any:
    from qgis.core import QgsContrastEnhancement

    ce = QgsContrastEnhancement(provider.dataType(band))
    ce.setContrastEnhancementAlgorithm(
        enum(QgsContrastEnhancement, "ContrastEnhancementAlgorithm", "StretchToMinimumMaximum")
    )
    ce.setMinimumValue(lo)
    ce.setMaximumValue(hi)
    return ce


def _pseudocolor(
    provider: Any,
    band: int,
    *,
    ramp: Any,
    lo: float,
    hi: float,
    classes: int,
    invert: bool,
    out: StyleResult,
) -> Any:
    from qgis.core import (
        QgsColorRampShader,
        QgsRasterShader,
        QgsSingleBandPseudoColorRenderer,
    )

    if not 2 <= classes <= 50:
        raise ToolError("classes must be 2 to 50.", code="invalid_arguments")
    shader = QgsColorRampShader(lo, hi)
    shader.setColorRampType(_interpolated())
    items = []
    for i in range(classes):
        t = i / (classes - 1)
        value = lo + (hi - lo) * t
        color = ramp.color(1 - t if invert else t)
        items.append(QgsColorRampShader.ColorRampItem(value, color, _num(value)))
        out.classes.append(StyleClass(_num(value), _hex(color), value=value))
    shader.setColorRampItemList(items)
    raster_shader = QgsRasterShader()
    raster_shader.setRasterShaderFunction(shader)
    renderer = QgsSingleBandPseudoColorRenderer(provider, band, raster_shader)
    renderer.setClassificationMin(lo)
    renderer.setClassificationMax(hi)
    out.renderer = "singlebandpseudocolor"
    return renderer


def _interpolated() -> Any:
    from qgis.core import Qgis, QgsColorRampShader

    method = getattr(Qgis, "ShaderInterpolationMethod", None)
    if method is not None and hasattr(method, "Linear"):
        return method.Linear
    return enum(QgsColorRampShader, "Type", "Interpolated")


def _rgb(
    layer: Any,
    bands: list[int],
    *,
    stretch: Stretch,
    lo: float | None,
    hi: float | None,
    out: StyleResult,
    result: ToolResult[Any],
) -> Any:
    from qgis.core import QgsMultiBandColorRenderer

    provider = layer.dataProvider()
    renderer = QgsMultiBandColorRenderer(provider, *bands)
    setters = (
        renderer.setRedContrastEnhancement,
        renderer.setGreenContrastEnhancement,
        renderer.setBlueContrastEnhancement,
    )
    for b, setter, colour in zip(bands, setters, ("#ff0000", "#00ff00", "#0000ff"), strict=True):
        blo, bhi = _range(layer, b, stretch=stretch, lo=lo, hi=hi, result=result)
        setter(_contrast(provider, b, blo, bhi))
        out.classes.append(StyleClass(f"band {b}: {_num(blo)} to {_num(bhi)}", colour, value=b,
                                      lower=blo, upper=bhi))  # fmt: skip
    out.renderer = "multibandcolor"
    return renderer


def _hillshade(
    layer: Any,
    band: int,
    *,
    azimuth: float,
    altitude: float,
    z_factor: float | None,
    out: StyleResult,
    result: ToolResult[Any],
) -> Any:
    from qgis.core import QgsHillshadeRenderer

    if not 0 < altitude <= 90:
        raise ToolError("altitude must be in (0, 90] degrees.", code="invalid_arguments")
    renderer = QgsHillshadeRenderer(layer.dataProvider(), band, azimuth, altitude)
    crs = layer.crs()
    if z_factor is None:
        z_factor = 1.0
        if crs.isGeographic():
            lat = layer.extent().center().y()
            z_factor = 1.0 / (METRES_PER_DEGREE * max(math.cos(math.radians(lat)), 0.01))
            result.warn(
                "geographic_dem",
                f"'{layer.name()}' is in degrees but its heights are (probably) metres; the "
                f"hillshade uses z_factor {z_factor:.3g} (1 / metres per degree at "
                f"{lat:.1f}°). For analysis, reproject the DEM to a metric CRS.",
                Severity.INFO,
                z_factor=z_factor,
            )
    elif crs.isGeographic() and z_factor > 0.001:
        result.warn(
            "z_factor_in_degrees",
            f"'{layer.name()}' is in degrees, so z_factor {z_factor:g} exaggerates the relief "
            "about 100,000 times: the hillshade will be almost black. Leave z_factor out to use "
            "the degree-to-metre factor.",
            Severity.WARNING,
        )
    renderer.setZFactor(z_factor)
    out.renderer = "hillshade"
    out.classes = [StyleClass(f"sun {azimuth:g}° / {altitude:g}°, z {z_factor:.3g}", "#808080")]
    return renderer
