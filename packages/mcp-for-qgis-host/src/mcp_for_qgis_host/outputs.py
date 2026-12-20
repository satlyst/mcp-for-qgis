# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Summaries and post-conditions for analysis outputs.

The benchmark's worst failures were results that looked fine: background jobs reporting success
after GDAL failed, empty outputs, all-no-data rasters, slope near 90 degrees everywhere. Every
output is therefore opened, measured and checked before the agent sees it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_for_qgis_host.describe import CrsInfo, Extent, crs_info, extent_of, layer_kind
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

RASTER_STATS_SAMPLE = 250_000  # pixels; enough for a stable mean on any size of raster
#: Rasters up to this many values (pixels x bands) get exact statistics: a sample can miss the
#: extremes that the value-range checks look for (audit 2026-12-12: max 100 reported, true 9000).
RASTER_STATS_EXACT = 30_000_000


@dataclass
class BandStats:
    """Statistics of one raster band, over valid (non-no-data) pixels.

    Exact unless ``sampled``: then min, max, mean and stddev come from a sample (extremes can
    be missed) and ``valid_pixels`` is an estimate from the sample's ``valid_fraction``.
    """

    band: int
    min: float | None
    max: float | None
    mean: float | None
    stddev: float | None
    valid_pixels: int
    sampled: bool
    valid_fraction: float | None = None
    """Share of the pixels looked at that hold data (not no-data)."""


@dataclass
class OutputSummary:
    """One algorithm output, measured after the run.

    Args:
        name: Output name (e.g. ``OUTPUT``).
        type: QGIS output type (``outputVector``, ``outputRaster``, ``outputNumber``, ...).
        value: Path, layer id or plain value returned by the algorithm.
        kind: ``vector``/``raster``/... for layer outputs.
        layer_id: Id of the layer added to the project, if any.
        layer_name: Its name.
        crs: CRS of a layer output.
        extent: Extent of a layer output.
        feature_count: Features in a vector output.
        geometry_type: Geometry type of a vector output.
        width: Raster width in pixels.
        height: Raster height in pixels.
        pixel_size: Raster pixel size in CRS units.
        bands: Per-band statistics of a raster output.
    """

    name: str
    type: str
    value: Any
    kind: str | None = None
    layer_id: str | None = None
    layer_name: str | None = None
    crs: CrsInfo | None = None
    extent: Extent | None = None
    feature_count: int | None = None
    geometry_type: str | None = None
    width: int | None = None
    height: int | None = None
    pixel_size: float | None = None
    bands: list[BandStats] = field(default_factory=list)


LAYER_OUTPUT_TYPES = {"outputVector", "outputRaster", "outputLayer", "outputPointCloud",
                      "outputVectorTile"}  # fmt: skip
FILE_OUTPUT_TYPES = {"outputFile", "outputHtml", "outputFolder"}


def _finite(v: float) -> float | None:
    return float(v) if v is not None and math.isfinite(v) else None


def band_stats(layer: Any) -> list[BandStats]:
    """Sampled statistics of every band (no-data excluded)."""
    provider = layer.dataProvider()
    # Keyword-only call: passing ``stats`` explicitly hits a deprecated overload in QGIS 3.40+;
    # the default is already "all statistics".
    total = int(layer.width()) * int(layer.height())
    sampled = total * max(1, layer.bandCount()) > RASTER_STATS_EXACT
    out = []
    for band in range(1, layer.bandCount() + 1):
        s = provider.bandStatistics(
            band, extent=layer.extent(), sampleSize=RASTER_STATS_SAMPLE if sampled else 0
        )
        count = int(s.elementCount)
        looked_at = int(s.width) * int(s.height) if sampled else total
        fraction = min(1.0, count / looked_at) if looked_at > 0 else None
        out.append(
            BandStats(
                band=band,
                min=_finite(s.minimumValue) if count else None,
                max=_finite(s.maximumValue) if count else None,
                mean=_finite(s.mean) if count else None,
                stddev=_finite(s.stdDev) if count else None,
                valid_pixels=round(fraction * total) if sampled and fraction is not None else count,
                sampled=sampled,
                valid_fraction=round(fraction, 6) if fraction is not None else None,
            )
        )
    return out


def summarise_layer(summary: OutputSummary, layer: Any, result: ToolResult[Any]) -> None:
    """Fill ``summary`` from a layer and warn about empty or all-no-data outputs."""
    from qgis.core import QgsWkbTypes

    summary.kind = layer_kind(layer)
    summary.crs = crs_info(layer.crs())
    summary.extent = extent_of(layer.extent(), layer.crs())
    if summary.kind == "vector":
        count = int(layer.featureCount())
        summary.feature_count = count if count >= 0 else None
        summary.geometry_type = QgsWkbTypes.displayString(layer.wkbType())
        if count == 0:
            result.warn(
                "empty_output",
                f"Output {summary.name} has no features. Check the inputs overlap, the "
                "expression or the distance before building on it.",
                Severity.WARNING,
                output=summary.name,
            )
    elif summary.kind == "raster":
        summary.width, summary.height = int(layer.width()), int(layer.height())
        if summary.width:
            summary.pixel_size = layer.rasterUnitsPerPixelX()
        summary.bands = band_stats(layer)
        if summary.bands and all(b.valid_pixels == 0 for b in summary.bands):
            sampled = any(b.sampled for b in summary.bands)
            what = (
                f"no valid pixel in a sample of {RASTER_STATS_SAMPLE:,}: it is empty or nearly "
                "empty"
                if sampled
                else "only no-data pixels"
            )
            result.warn(
                "all_nodata",
                f"Output {summary.name} has {what}. The inputs may not overlap, a CRS or "
                "extent may be wrong, or (for a catchment) the outlet is off the stream.",
                Severity.CRITICAL,
                output=summary.name,
            )
        elif any(b.sampled for b in summary.bands):
            result.warn(
                "statistics_sampled",
                f"Output {summary.name} is large, so its statistics come from a sample of about "
                f"{RASTER_STATS_SAMPLE:,} pixels: the mean is reliable, but min and max can "
                "miss extremes and valid_pixels is an estimate.",
                Severity.INFO,
                output=summary.name,
            )


def check_file_output(name: str, value: Any) -> None:
    """A declared file output must exist after a successful run (never report false success)."""
    if not isinstance(value, str) or not value or "://" in value:
        return
    path = Path(value.split("|", 1)[0])
    if path.is_absolute() and not path.exists():
        raise ToolError(
            f"The algorithm reported success but its output {name} was not written ('{path}').",
            code="output_missing",
            hint="See the log in details; the provider (often GDAL or GRASS) failed silently.",
            details={"output": name, "path": str(path)},
        )


# --- plausibility checks for well-known algorithms --------------------------------------

# algorithm id -> (output name, min, max, what) for values that cannot be outside a range.
VALUE_RANGES: dict[str, tuple[str, float, float, str]] = {
    "native:slope": ("OUTPUT", 0.0, 90.0, "slope in degrees"),
    "native:aspect": ("OUTPUT", 0.0, 360.0, "aspect in degrees"),
    "native:hillshade": ("OUTPUT", 0.0, 255.0, "hillshade"),
    "gdal:aspect": ("OUTPUT", -9999.0, 360.0, "aspect in degrees"),
    "gdal:hillshade": ("OUTPUT", 0.0, 255.0, "hillshade"),
}

TERRAIN_ALGORITHMS = {
    "native:slope", "native:aspect", "native:hillshade", "native:ruggednessindex",
    "qgis:slope", "qgis:aspect", "qgis:hillshade", "qgis:ruggednessindex", "qgis:relief",
    "native:relief", "gdal:slope", "gdal:aspect", "gdal:hillshade", "gdal:roughness",
    "gdal:triterrainruggednessindex", "gdal:tpitopographicpositionindex",
}  # fmt: skip


#: Share of an output raster allowed outside its inputs before it is flagged (edge slivers
#: from reprojection stay below this).
BEYOND_INPUT_SHARE = 0.02


def check_output_extent(
    inputs: list[Any], summaries: dict[str, OutputSummary], result: ToolResult[Any]
) -> None:
    """Flag raster outputs that reach beyond every input raster (real-data test 04).

    Clipping with a window wider than the data pads the output; without a no-data value the
    padding is 0, which reads as real data (a 0 m plateau that bends slope and hydrology).
    """
    from qgis.core import QgsCoordinateTransform, QgsProject, QgsRasterLayer, QgsRectangle

    rasters = [lyr for lyr in inputs if isinstance(lyr, QgsRasterLayer) and lyr.isValid()]
    if not rasters:
        return
    for summary in summaries.values():
        if summary.kind != "raster" or summary.extent is None or not summary.value:
            continue
        out = QgsRasterLayer(str(summary.value), "out", "gdal")
        if not out.isValid():
            continue
        out_rect = out.extent()
        union = QgsRectangle()
        for lyr in rasters:
            rect = lyr.extent()
            if lyr.crs().isValid() and out.crs().isValid() and lyr.crs() != out.crs():
                tr = QgsCoordinateTransform(lyr.crs(), out.crs(), QgsProject.instance())
                rect = tr.transformBoundingBox(rect)
            if union.isNull():
                union = QgsRectangle(rect)
            else:
                union.combineExtentWith(rect)
        area = out_rect.width() * out_rect.height()
        if area <= 0 or union.isNull():
            continue
        inside = out_rect.intersect(union)
        share = 1.0 - (inside.width() * inside.height()) / area
        if share <= BEYOND_INPUT_SHARE:
            continue
        has_nodata = out.dataProvider().sourceHasNoDataValue(1)
        detail = (
            "Those cells are no-data."
            if has_nodata
            else "The output has no no-data value, so those cells hold 0, which reads as real "
            "data (e.g. a 0 m plateau). Clip to the input's extent or set a no-data value."
        )
        result.warn(
            "output_beyond_input",
            f"{summary.name} reaches beyond its input raster(s): {share:.0%} of its area has no "
            f"source data. {detail}",
            Severity.WARNING if has_nodata else Severity.CRITICAL,
            output=summary.name,
            share_outside=round(share, 3),
        )


def check_value_ranges(
    algorithm: str, params: dict[str, Any], summaries: dict[str, OutputSummary],
    result: ToolResult[Any],
) -> None:  # fmt: skip
    """Flag raster outputs whose values are physically impossible for the algorithm."""
    rng = VALUE_RANGES.get(algorithm)
    if algorithm == "gdal:slope":
        upper = 1e9 if params.get("AS_PERCENT") else 90.0
        rng = ("OUTPUT", 0.0, upper, "slope")
    if rng is None:
        return
    out_name, lo, hi, what = rng
    summary = summaries.get(out_name)
    if summary is None or not summary.bands:
        return
    band = summary.bands[0]
    if band.min is None or band.max is None:
        return
    tol = 1e-6
    if band.min < lo - tol or band.max > hi + tol:
        result.warn(
            "implausible_values",
            f"{what.capitalize()} should lie in [{lo:g}, {hi:g}] but the output ranges "
            f"{band.min:g} to {band.max:g}. The result is wrong; check the no-data value and CRS.",
            Severity.CRITICAL,
            output=out_name,
            min=band.min,
            max=band.max,
        )
    slope_degrees = algorithm in ("native:slope", "gdal:slope") and not params.get("AS_PERCENT")
    if slope_degrees and band.mean is not None and band.mean > 80:
        result.warn(
            "slope_near_vertical",
            f"Mean slope is {band.mean:.1f} degrees: almost vertical everywhere. This is the "
            "classic sign of a DEM in degrees (geographic CRS) with elevations in metres. "
            "Reproject the DEM to a metric CRS and run again.",
            Severity.CRITICAL,
            output=out_name,
            mean=band.mean,
        )


# --- hydrology checks (real-data test on the Mandakini catchment, 2026-12-10) ------------

# algorithm id -> outputs that are catchment masks (non-zero, non-no-data cells = catchment)
CATCHMENT_OUTPUTS: dict[str, tuple[str, ...]] = {
    "grass:r.water.outlet": ("output",),
    "grass:r.watershed": ("basin", "half_basin"),
}
MIN_CATCHMENT_CELLS = 100


def _read_band(path: str) -> Any:
    """Whole first band as a masked numpy array, or ``None`` if it cannot be read."""
    try:
        import numpy as np
        from osgeo import gdal
    except ImportError:  # pragma: no cover - GDAL's numpy bindings missing
        return None
    try:
        ds = gdal.Open(path)  # raises when gdal.UseExceptions() is on (Processing enables it)
    except RuntimeError:
        return None
    if ds is None:
        return None
    band = ds.GetRasterBand(1)
    data = band.ReadAsArray()
    nodata = band.GetNoDataValue()
    mask = ~np.isfinite(data) if data.dtype.kind == "f" else np.zeros(data.shape, bool)
    if nodata is not None:
        mask |= data == nodata
    return np.ma.masked_array(data, mask=mask)  # type: ignore[no-untyped-call,unused-ignore]


def check_hydrology(
    algorithm: str, summaries: dict[str, OutputSummary], result: ToolResult[Any]
) -> None:
    """Catch the silent hydrology failures: truncated catchments and outlets off the stream."""
    for name in CATCHMENT_OUTPUTS.get(algorithm, ()):
        summary = summaries.get(name)
        if summary is None or not isinstance(summary.value, str):
            continue
        data = _read_band(summary.value)
        if data is None:
            continue
        inside = data.filled(0) != 0
        cells = int(inside.sum())
        if algorithm == "grass:r.water.outlet" and cells < MIN_CATCHMENT_CELLS:
            result.warn(
                "tiny_catchment",
                f"The catchment has only {cells} cell(s). The outlet is almost certainly not on "
                "the stream: snap it to the cell with the highest flow accumulation within a few "
                "hundred metres (and check it is the intended river, not a neighbour at a "
                "confluence), then run again.",
                Severity.CRITICAL,
                output=name,
                cells=cells,
            )
            continue
        if algorithm != "grass:r.water.outlet":
            # r.watershed basins tile the whole raster, so they always reach its edges: the
            # edge test means something only for one catchment (audit 2026-12-12). Flow from
            # outside the DEM is reported by flow_from_outside below.
            continue
        edges = {
            "north": int(inside[0, :].sum()),
            "south": int(inside[-1, :].sum()),
            "west": int(inside[:, 0].sum()),
            "east": int(inside[:, -1].sum()),
        }
        touching = {side: n for side, n in edges.items() if n}
        if touching:
            sides = ", ".join(f"{side} ({n} cells)" for side, n in touching.items())
            result.warn(
                "catchment_truncated",
                f"The catchment reaches the edge of the input raster on the {sides}. It "
                "continues beyond the DEM, so its area and statistics are too small. Extend the "
                "DEM well past the watershed divide on those sides and run again.",
                Severity.CRITICAL,
                output=name,
                edges=touching,
            )
    if algorithm == "grass:r.watershed":
        acc = summaries.get("accumulation")
        if acc is not None and acc.bands and acc.bands[0].min is not None and acc.bands[0].min < 0:
            result.warn(
                "flow_from_outside",
                "Flow accumulation has negative values: those cells receive water from outside "
                "the DEM (GRASS marks them negative). Any catchment that includes them is "
                "incomplete; extend the DEM beyond the divide.",
                Severity.WARNING,
                output="accumulation",
            )


def apply_mcp_for_qgis_report(
    algorithm: str, summaries: dict[str, OutputSummary], result: ToolResult[Any]
) -> None:
    """Turn the ``REPORT`` of an ``mcp_for_qgis:`` algorithm into warnings and plain data.

    The hydrology algorithms (ADR-0018) return a JSON report: warnings with severities, and the
    numbers that describe the result (areas, orders, morphometry, ...).
    """
    import json

    summary = summaries.get("REPORT")
    if (
        not algorithm.startswith("mcp_for_qgis:")
        or summary is None
        or not isinstance(summary.value, str)
    ):
        return
    try:
        report = json.loads(summary.value)
    except ValueError:
        return
    for w in report.get("warnings", []):
        try:
            severity = Severity(w.get("severity", "warning"))
        except ValueError:
            severity = Severity.WARNING
        result.warn(str(w.get("code")), str(w.get("message")), severity, **(w.get("details") or {}))
    summary.value = report.get("data", {})
