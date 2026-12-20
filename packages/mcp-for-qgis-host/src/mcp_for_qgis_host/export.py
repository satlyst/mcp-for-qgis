# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Writing layers to files: vector formats and GeoTIFF / Cloud-Optimised GeoTIFF.

Every export is reopened and counted, so a partial or failed write is never reported as done.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp_for_qgis_host import waiting
from mcp_for_qgis_host.describe import layer_kind
from mcp_for_qgis_host.paths import writable_target
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

#: Vector formats by file suffix: (OGR driver, forced CRS or None).
VECTOR_FORMATS = {
    ".gpkg": ("GPKG", None),
    ".shp": ("ESRI Shapefile", None),
    ".geojson": ("GeoJSON", "EPSG:4326"),
    ".json": ("GeoJSON", "EPSG:4326"),
    ".fgb": ("FlatGeobuf", None),
    ".kml": ("KML", "EPSG:4326"),
    ".csv": ("CSV", None),
    ".gml": ("GML", None),
    ".parquet": ("Parquet", None),
}
RASTER_SUFFIXES = (".tif", ".tiff")
SHAPEFILE_FIELD_LIMIT = 10


@dataclass
class ExportResult:
    """A layer written to a file.

    Args:
        layer: Source layer name.
        path: File written.
        format: GDAL/OGR driver.
        layer_name: Layer inside the file (GeoPackage).
        crs: CRS of the written data.
        features: Features written (vectors).
        source_features: Features in the source that matched the filter.
        width: Raster width in pixels.
        height: Raster height in pixels.
        size_bytes: File size.
    """

    layer: str
    path: str
    format: str
    layer_name: str | None
    crs: str
    features: int | None = None
    source_features: int | None = None
    width: int | None = None
    height: int | None = None
    size_bytes: int = 0


def export_layer(
    layer: Any,
    path: str,
    *,
    crs: str | None,
    filter_expr: str | None,
    fields: list[str] | None,
    layer_name: str | None,
    cog: bool,
    overwrite: bool,
) -> ToolResult[ExportResult]:
    """Write ``layer`` to ``path`` (format from the suffix)."""
    from mcp_for_qgis_host.processing_params import refuse_if_open

    kind = layer_kind(layer)
    suffix = Path(path).suffix.lower()
    if kind == "raster":
        if suffix not in RASTER_SUFFIXES:
            raise ToolError(
                f"Rasters are exported as GeoTIFF; '{Path(path).name}' should end in .tif.",
                code="invalid_arguments",
            )
        if filter_expr or fields or layer_name:
            raise ToolError("filter, fields and layer_name apply to vector layers only.",
                            code="invalid_arguments")  # fmt: skip
        target = writable_target(path, suffixes=RASTER_SUFFIXES, overwrite=overwrite,
                                 what="export")  # fmt: skip
        refuse_if_open(target, "export")
        return _export_raster(layer, str(target), crs=crs, cog=cog)
    if kind not in ("vector", "table"):
        raise ToolError(f"Layers of kind '{kind}' cannot be exported yet.", code="unsupported")
    if suffix not in VECTOR_FORMATS:
        raise ToolError(
            f"Unknown vector format '{suffix or Path(path).name}'.",
            code="invalid_arguments",
            hint="Use one of " + ", ".join(sorted(VECTOR_FORMATS)),
        )
    if cog:
        raise ToolError("cog applies to rasters only.", code="invalid_arguments")
    appending = suffix == ".gpkg" and layer_name is not None and os.path.exists(path)
    target = writable_target(path, suffixes=tuple(VECTOR_FORMATS), overwrite=overwrite or appending,
                             what="export")  # fmt: skip
    refuse_if_open(target, "export")
    return _export_vector(layer, str(target), suffix=suffix, crs=crs, filter_expr=filter_expr,
                          fields=fields, layer_name=layer_name, appending=appending,
                          overwrite=overwrite)  # fmt: skip


def write_vector(layer: Any, path: str, options: Any, *, uses: Any = ()) -> tuple[Any, str]:
    """Write a vector layer to a file: ``(error, message)`` as ``QgsVectorFileWriter`` gives.

    In QGIS Desktop the features are written by a ``QgsVectorFileWriterTask`` on a background
    thread (as "Save Features As" does) while the call waits in an event loop
    (:mod:`mcp_for_qgis_host.waiting`); elsewhere by ``writeAsVectorFormatV3``. Both prepare the
    same snapshot of the layer on the calling thread, so they write the same file.

    Args:
        layer: The layer to write (a project layer or a private copy).
        path: The file to write.
        options: ``QgsVectorFileWriter.SaveVectorOptions``.
        uses: Project layers the export is about; removing one while it is written fails
            the call.

    Raises:
        ToolError: In QGIS Desktop, ``cancelled``, ``layer_removed`` or ``project_closed``.
    """
    from qgis.core import QgsApplication, QgsProject, QgsVectorFileWriter, QgsVectorFileWriterTask

    context = QgsProject.instance().transformContext()
    if not waiting.responsive():
        error, message, *_ = QgsVectorFileWriter.writeAsVectorFormatV3(
            layer, path, context, options
        )
        return error, str(message or "")
    layer.setTransformContext(context)  # the task takes it from the layer
    task = QgsVectorFileWriterTask(layer, path, options)
    outcome: dict[str, Any] = {"error": QgsVectorFileWriter.NoError, "message": ""}
    with waiting.Wait(
        f"the export to {Path(path).name}",
        layers=uses,
        cancel=task.cancel,
        block=lambda: task.waitForFinished(0),
    ) as wait:

        def failed(error: Any, message: str) -> None:
            outcome.update(error=error, message=message)

        task.errorOccurred.connect(failed)
        task.taskCompleted.connect(wait.done)
        task.taskTerminated.connect(wait.done)
        QgsApplication.taskManager().addTask(task)
        wait.run()
    return outcome["error"], str(outcome["message"] or "")


def _export_vector(
    layer: Any,
    path: str,
    *,
    suffix: str,
    crs: str | None,
    filter_expr: str | None,
    fields: list[str] | None,
    layer_name: str | None,
    appending: bool,
    overwrite: bool,
) -> ToolResult[ExportResult]:
    from qgis.core import (
        QgsCoordinateTransform,
        QgsProject,
        QgsVectorFileWriter,
        QgsVectorLayer,
    )

    from mcp_for_qgis_host.attributes import canonical_fields, prepared_request
    from mcp_for_qgis_host.toolsets.project import parse_crs

    result: ToolResult[ExportResult] = ToolResult()
    driver, forced = VECTOR_FORMATS[suffix]
    spatial = layer.isSpatial()
    target_crs = parse_crs(crs) if crs else layer.crs()
    if forced and spatial and target_crs.authid() != forced:
        if crs:
            result.warn(
                "crs_forced",
                f"{driver} files are always in {forced}; the data is written in {forced}, not "
                f"{crs}.",
                Severity.WARNING,
            )
        target_crs = parse_crs(forced)
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = driver
    options.fileEncoding = "UTF-8"
    stem = layer_name or Path(path).stem
    if suffix == ".gpkg":
        options.layerName = stem
        if appending:
            existing = _gpkg_layers(path)
            if stem in existing and not overwrite:
                raise ToolError(
                    f"'{path}' already has a layer '{stem}'.",
                    code="already_exists",
                    hint="Pass another layer_name, or overwrite=true to replace that layer.",
                )
            options.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteLayer
    if suffix == ".csv" and spatial:
        options.layerOptions = ["GEOMETRY=AS_WKT", "CREATE_CSVT=YES", "STRING_QUOTING=IF_NEEDED"]
    elif suffix == ".csv":
        options.layerOptions = ["CREATE_CSVT=YES", "STRING_QUOTING=IF_NEEDED"]
    if spatial and target_crs.isValid() and target_crs != layer.crs():
        options.ct = QgsCoordinateTransform(layer.crs(), target_crs, QgsProject.instance())
    names = (
        canonical_fields(layer, fields, result) if fields else [f.name() for f in layer.fields()]
    )
    options.attributes = [layer.fields().indexOf(n) for n in names]
    source = layer
    if filter_expr:
        # SaveVectorOptions has no filter: write a materialised copy of the matching features.
        source = layer.materialize(prepared_request(layer, filter_expr, result))
    if suffix == ".shp":
        long_names = [n for n in names if len(n.encode()) > SHAPEFILE_FIELD_LIMIT]
        if long_names:
            result.warn(
                "field_names_truncated",
                f"Shapefiles allow {SHAPEFILE_FIELD_LIMIT}-character field names; "
                f"{', '.join(long_names[:10])} will be cut short. Use .gpkg to keep them.",
                Severity.WARNING,
            )
    error, message = write_vector(source, path, options, uses=[layer])
    if error != QgsVectorFileWriter.NoError:
        raise ToolError(f"Writing {path} failed: {message or error}", code="io_error")
    uri = f"{path}|layername={stem}" if suffix == ".gpkg" else path
    written = QgsVectorLayer(uri, "check", "ogr")
    if not written.isValid():
        raise ToolError(f"{path} was written but cannot be reopened.", code="io_error")
    count = int(written.featureCount())
    expected = _matching(layer, filter_expr)
    if expected is not None and count != expected:
        result.warn(
            "export_incomplete",
            f"{count} features were written but {expected} match in the source.",
            Severity.CRITICAL,
            written=count,
            expected=expected,
        )
    result.data = ExportResult(
        layer=layer.name(),
        path=path,
        format=driver,
        layer_name=stem if suffix == ".gpkg" else None,
        crs=written.crs().authid() if spatial else "",
        features=count,
        source_features=expected,
        size_bytes=os.path.getsize(path),
    )
    return result


def _export_raster(
    layer: Any, path: str, *, crs: str | None, cog: bool
) -> ToolResult[ExportResult]:
    from osgeo import gdal

    from mcp_for_qgis_host.toolsets.project import parse_crs

    result: ToolResult[ExportResult] = ToolResult()
    source = layer.source()
    driver = "COG" if cog else "GTiff"
    if cog and gdal.GetDriverByName("COG") is None:
        raise ToolError("This GDAL has no COG driver (needs GDAL 3.1+).", code="unsupported")
    creation = ["COMPRESS=DEFLATE", "BIGTIFF=IF_SAFER"]
    if not cog:
        creation += ["TILED=YES"]
    gdal.UseExceptions()
    # The layer's CRS, not the file's: it may have been set in the project (a file without
    # one). Audit 2026-12-12: such an export had no CRS, or relabelled UTM coordinates as WGS 84.
    provider_crs = layer.dataProvider().crs()
    source_srs = layer.crs().toWkt() if layer.crs().isValid() else None
    try:
        if crs and parse_crs(crs) != layer.crs():
            if source_srs is None:
                raise ToolError(
                    f"'{layer.name()}' has no CRS, so it cannot be reprojected to {crs}.",
                    code="invalid_arguments",
                    hint="Set the layer's CRS first (layers.add with crs=...), then export.",
                )
            dst = parse_crs(crs)
            gdal.Warp(path, source, format=driver, srcSRS=source_srs, dstSRS=dst.toWkt(),
                      creationOptions=creation, resampleAlg="bilinear",
                      multithread=True)  # fmt: skip
            result.warn(
                "resampled",
                f"Reprojecting to {crs} resampled the raster (bilinear). For categorical data "
                "(land cover, classes) reproject with nearest neighbour via processing instead.",
                Severity.INFO,
            )
        else:
            override = source_srs if source_srs and layer.crs() != provider_crs else None
            gdal.Translate(path, source, format=driver, creationOptions=creation,
                           **({"outputSRS": override} if override else {}))  # fmt: skip
        ds = gdal.Open(path)
        width, height = ds.RasterXSize, ds.RasterYSize
        ds = None
    except RuntimeError as exc:
        if os.path.exists(path):
            os.remove(path)
        raise ToolError(f"Writing {path} failed: {exc}", code="io_error") from exc
    from qgis.core import QgsRasterLayer

    written = QgsRasterLayer(path, "check", "gdal")
    result.data = ExportResult(
        layer=layer.name(),
        path=path,
        format=driver,
        layer_name=None,
        crs=written.crs().authid(),
        width=width,
        height=height,
        size_bytes=os.path.getsize(path),
    )
    return result


def _gpkg_layers(path: str) -> list[str]:
    from osgeo import ogr

    ds = ogr.Open(path)
    if ds is None:
        return []
    return [ds.GetLayer(i).GetName() for i in range(ds.GetLayerCount())]


def _matching(layer: Any, filter_expr: str | None) -> int | None:
    from qgis.core import QgsFeatureRequest

    if not filter_expr:
        n = int(layer.featureCount())
        return n if n >= 0 else None
    request = QgsFeatureRequest().setFilterExpression(filter_expr).setNoAttributes()
    return sum(1 for _ in layer.getFeatures(request))
