# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""``layers`` toolset: add, inspect and remove layers in the current project."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from orogen_protocol import Severity, ToolError, ToolResult, Toolset, tool
from orogen_qgis.attributes import (
    FeaturePage,
    FieldStats,
    GeometryMode,
    field_statistics,
    read_features,
)
from orogen_qgis.describe import LayerInfo, describe_layer, layer_kind, redact
from orogen_qgis.paths import existing_file, is_remote

RASTER_SUFFIXES = {
    ".tif", ".tiff", ".vrt", ".img", ".jp2", ".asc", ".nc", ".hdf", ".h5", ".dem", ".bil",
    ".png", ".jpg", ".jpeg", ".sdat", ".grd", ".ecw", ".sid", ".hgt", ".dt2", ".kea",
}  # fmt: skip
POINT_CLOUD_SUFFIXES = {".las", ".laz", ".copc", ".ept"}


@dataclass
class LayerSummary:
    """One line per layer."""

    id: str
    name: str
    kind: str
    crs: str
    visible: bool


def _project() -> Any:
    from qgis.core import QgsProject

    return QgsProject.instance()


def resolve_layer(ref: str) -> Any:
    """Find a layer by id, exact name, or case-insensitive name.

    Raises:
        ToolError: ``not_found`` listing the layers, or ``ambiguous_layer`` listing the ids.
    """
    project = _project()
    layer = project.mapLayer(ref)
    if layer is not None:
        return layer
    exact = project.mapLayersByName(ref)
    candidates = exact or [
        lyr for lyr in project.mapLayers().values() if lyr.name().lower() == ref.lower()
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        ids = [lyr.id() for lyr in candidates]
        raise ToolError(
            f"{len(candidates)} layers are named '{ref}'.",
            code="ambiguous_layer",
            hint=f"Use a layer id instead: {', '.join(ids)}",
            details={"ids": ids},
        )
    names = sorted(lyr.name() for lyr in project.mapLayers().values())
    shown = ", ".join(names[:25]) + (" ..." if len(names) > 25 else "")
    raise ToolError(
        f"No layer with id or name '{ref}'.",
        code="not_found",
        hint=f"Layers in the project: {shown}" if names else "The project has no layers.",
        details={"layers": names[:100]},
    )


class LayersToolset(Toolset):
    """Tools for individual layers."""

    name = "layers"
    description = "Add, list, describe and remove layers. Descriptions state CRS units and flag \
problems (geographic CRS, scaled rasters, missing no-data, unknown feature counts)."
    version = "0.1.0"

    @tool(name="list", read_only=True, idempotent=True)
    def list_layers(self) -> list[LayerSummary]:
        """List the layers in the project, top of the layer tree first."""
        project = _project()
        root = project.layerTreeRoot()
        out = []
        for node in root.findLayers():
            lyr = node.layer()
            if lyr is None:
                continue
            out.append(
                LayerSummary(
                    lyr.id(), lyr.name(), layer_kind(lyr), lyr.crs().authid(), node.isVisible()
                )
            )
        return out

    @tool(read_only=True, idempotent=True)
    def info(self, layer: str) -> ToolResult[LayerInfo]:
        """Describe a layer: CRS and units, extent, fields and feature count, or raster bands.

        Raster bands include data type, no-data, and GDAL scale/offset.

        Args:
            layer: Layer id or name.
        """
        return describe_layer(resolve_layer(layer))

    @tool(read_only=True, idempotent=True)
    def features(
        self,
        layer: str,
        *,
        filter: str | None = None,
        fields: list[str] | None = None,
        limit: int = 50,
        offset: int = 0,
        order_by: str | None = None,
        descending: bool = False,
        geometry: GeometryMode = "none",
    ) -> ToolResult[FeaturePage]:
        """Read features of a vector layer: attributes, optionally geometry, a page at a time.

        A partial page says so (``more`` true, ``complete`` false); continue with ``offset``.

        Args:
            layer: Vector layer id or name.
            filter: QGIS expression, e.g. ``"waterway" = 'river' AND "length" > 1000``.
            fields: Fields to return (default: all).
            limit: Features per page (1 to 500).
            offset: Features to skip (for the next page).
            order_by: Field name or expression to sort by.
            descending: Sort largest first.
            geometry: none, wkt (in the layer CRS), centroid ([x, y]) or bbox.
        """
        return read_features(
            resolve_layer(layer),
            filter_expr=filter,
            fields=fields,
            limit=limit,
            offset=offset,
            order_by=order_by,
            descending=descending,
            geometry=geometry,
        )

    @tool(read_only=True, idempotent=True)
    def field_stats(
        self,
        layer: str,
        field: str,
        *,
        filter: str | None = None,
    ) -> ToolResult[FieldStats]:
        """Statistics of one field: count, nulls, distinct, min/max, mean, median, sum, top values.

        Args:
            layer: Vector layer id or name.
            field: Field name.
            filter: QGIS expression to restrict the features.
        """
        return field_statistics(resolve_layer(layer), field, filter)

    @tool(destructive=False)
    def add(
        self,
        source: str,
        name: str | None = None,
        kind: Literal["auto", "vector", "raster", "point_cloud"] = "auto",
        provider: str | None = None,
    ) -> ToolResult[LayerInfo]:
        """Add a layer from a file, a GDAL/OGR data source, or a provider URI.

        Local paths are checked before anything changes. Remote sources (``https://``,
        ``/vsicurl/``) are opened directly without downloading.

        Args:
            source: Absolute file path, GDAL/OGR source string, or provider URI.
            name: Layer name in the project. Defaults to the file name.
            kind: Layer type. ``auto`` guesses from the source.
            provider: QGIS data provider (``ogr``, ``gdal``, ``wms``, ``wfs``, ``copc``, ...).
                Defaults to the usual provider for the kind.
        """
        from qgis.core import QgsPointCloudLayer, QgsRasterLayer, QgsVectorLayer

        path_part = source.split("|", 1)[0]
        if not is_remote(path_part) and provider in (None, "ogr", "gdal", "pdal", "copc"):
            existing_file(path_part, "data file")
        if "|" not in source and provider in (None, "ogr", "gdal"):
            _refuse_multilayer(source)
        project = _project()
        display = unique_layer_name(project, name or _default_name(path_part))
        resolved = _guess_kind(path_part) if kind == "auto" else kind

        attempts: list[str] = []
        layer: Any = None
        for k in _kind_order(resolved):
            if k == "vector":
                layer = QgsVectorLayer(source, display, provider or "ogr")
            elif k == "raster":
                layer = QgsRasterLayer(source, display, provider or "gdal")
            else:
                layer = QgsPointCloudLayer(source, display, provider or _pc_provider(path_part))
            if layer.isValid():
                break
            err = layer.error().summary() if layer.error() else ""
            attempts.append(f"{k}: {err.strip() or _gdal_reason(path_part) or 'not readable'}")
            layer = None
        if layer is None:
            raise ToolError(
                f"QGIS could not open '{redact(source)}'.",
                code="open_failed",
                hint="Check the path or URI and the kind/provider. Tried " + "; ".join(attempts),
                details={"attempts": attempts},
            )
        project.addMapLayer(layer)
        project.setDirty(True)  # headless QGIS does not mark the project dirty on its own
        result = describe_layer(layer)
        if name and display != name:
            result.warn(
                "renamed",
                f"A layer named '{name}' already exists, so this one is called '{display}'.",
                Severity.INFO,
                name=display,
            )
        return result

    @tool(destructive=True, idempotent=True)
    def remove(self, layer: str) -> dict[str, str]:
        """Remove a layer from the project. The data source on disk is not touched.

        Args:
            layer: Layer id or name.
        """
        lyr = resolve_layer(layer)
        layer_id, layer_name = lyr.id(), lyr.name()
        project = _project()
        project.removeMapLayer(layer_id)
        project.setDirty(True)
        return {"removed_id": layer_id, "removed_name": layer_name}


def unique_layer_name(project: Any, name: str) -> str:
    """``name``, or ``name_2``, ``name_3``... so every layer stays addressable by name."""
    taken = {lyr.name() for lyr in project.mapLayers().values()}
    if name not in taken:
        return name
    n = 2
    while f"{name}_{n}" in taken:
        n += 1
    return f"{name}_{n}"


def _refuse_multilayer(source: str) -> None:
    """A file with several layers (OSM, GeoPackage, KML...) must say which one it wants.

    Real-data test 01: an .osm file silently opened its *points* layer under the name "rivers".
    """
    from qgis.core import QgsProviderRegistry

    try:
        subs = QgsProviderRegistry.instance().querySublayers(source)
    except (AttributeError, RuntimeError):  # pragma: no cover - very old QGIS
        return
    if len(subs) <= 1:
        return
    from qgis.core import QgsWkbTypes

    options = []
    for sub in subs[:50]:
        geom = QgsWkbTypes.displayString(sub.wkbType()) if sub.wkbType() else ""
        options.append({"name": sub.name(), "source": sub.uri(), "geometry": geom})
    listing = "; ".join(f"{o['name']} ({o['geometry'] or 'table'})" for o in options)
    raise ToolError(
        f"'{redact(source)}' contains {len(subs)} layers: {listing}.",
        code="multiple_layers",
        hint="Pick one by passing its source, e.g. "
        f"'{redact(options[0]['source'])}' (see details for all of them).",
        details={"layers": options},
    )


def _gdal_reason(path: str) -> str:
    """GDAL's own explanation of why a source does not open (QGIS often gives none)."""
    try:
        from osgeo import gdal
    except ImportError:  # pragma: no cover
        return ""
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        gdal.ErrorReset()
        ds = gdal.OpenEx(path)  # raises instead when something enabled gdal.UseExceptions()
    except RuntimeError as exc:
        return str(exc).strip()
    finally:
        gdal.PopErrorHandler()
    return "" if ds is not None else (gdal.GetLastErrorMsg() or "").strip()


def _default_name(path: str) -> str:
    stem = Path(path.rstrip("/")).stem
    return stem or "layer"


def _guess_kind(path: str) -> str:
    suffix = Path(path.split("?", 1)[0]).suffix.lower()
    if suffix in POINT_CLOUD_SUFFIXES or path.lower().endswith(".copc.laz"):
        return "point_cloud"
    if suffix in RASTER_SUFFIXES:
        return "raster"
    return "vector"


def _kind_order(kind: str) -> tuple[str, ...]:
    # Try the guess first, then the other common kind, so odd extensions still open.
    if kind == "vector":
        return ("vector", "raster")
    if kind == "raster":
        return ("raster", "vector")
    return ("point_cloud",)


def _pc_provider(path: str) -> str:
    return "copc" if path.lower().endswith(".copc.laz") else "pdal"
