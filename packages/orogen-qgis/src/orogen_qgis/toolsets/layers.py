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
from orogen_qgis.delimited import is_delimited, plan_delimited
from orogen_qgis.describe import LayerInfo, describe_layer, layer_kind, redact
from orogen_qgis.export import ExportResult, export_layer
from orogen_qgis.paths import existing_file, is_remote
from orogen_qgis.web import check_oapif_complete, check_wfs_complete, plan_web_layer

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
        *,
        sublayer: str | None = None,
        crs: str | None = None,
        x_field: str | None = None,
        y_field: str | None = None,
        wkt_field: str | None = None,
    ) -> ToolResult[LayerInfo]:
        """Add a layer from a file, a GDAL/OGR data source, or a provider URI.

        Local paths are checked before anything changes. Remote sources (``https://``,
        ``/vsicurl/``) are opened directly without downloading. CSV/TSV files become point
        layers when they have coordinate columns (lon/lat, x/y, easting/northing) or a WKT
        column, otherwise tables. Files with several layers (GeoPackage, KML folders, NetCDF
        variables) need ``sublayer``.

        Args:
            source: Absolute file path, GDAL/OGR source string, or provider URI.
            name: Layer name in the project. Defaults to the file name (or sublayer name).
            kind: Layer type. ``auto`` guesses from the source.
            provider: QGIS data provider (``ogr``, ``gdal``, ``delimitedtext``, ``wms``,
                ``wfs``, ``copc``, ...). Defaults to the usual provider for the kind.
            sublayer: Which layer of a multi-layer file: its name (GeoPackage table, KML
                folder, NetCDF variable).
            crs: CRS of the coordinates when the source does not say (CSV, shapefile without
                .prj). Ignored when the source has its own CRS.
            x_field: CSV column with x / longitude (default: detected).
            y_field: CSV column with y / latitude (default: detected).
            wkt_field: CSV column with WKT geometry (default: detected).
        """
        from qgis.core import QgsPointCloudLayer, QgsRasterLayer, QgsVectorLayer

        pre: ToolResult[LayerInfo] = ToolResult()
        path_part = source.split("|", 1)[0]
        if not is_remote(path_part) and provider in (None, "ogr", "gdal", "pdal", "copc",
                                                     "delimitedtext"):  # fmt: skip
            existing_file(path_part, "data file")
        resolved = _guess_kind(path_part) if kind == "auto" else kind
        default_name = _default_name(path_part)
        if is_delimited(path_part) and not is_remote(path_part) and provider in (
            None, "delimitedtext"
        ) and resolved == "vector":  # fmt: skip
            plan = plan_delimited(path_part, x_field=x_field, y_field=y_field,
                                  wkt_field=wkt_field, crs=crs, result=pre)  # fmt: skip
            source, provider = plan.uri, "delimitedtext"
        elif "|" not in source and provider in (None, "ogr", "gdal"):
            chosen = _choose_sublayer(source, resolved, sublayer)
            if chosen is not None:
                source, sub_name, provider = chosen
                default_name = sub_name or default_name
        elif sublayer:
            raise ToolError(
                "sublayer applies to plain file paths only.",
                code="invalid_arguments",
                hint="Remove sublayer, or give the bare file path.",
            )
        project = _project()
        display = unique_layer_name(project, name or default_name)

        attempts: list[str] = []
        layer: Any = None
        for k in _kind_order(resolved):
            if k == "vector":
                layer = QgsVectorLayer(source, display, provider or "ogr")
            elif k == "raster":
                if provider == "delimitedtext":
                    break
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
        if crs and not layer.crs().isValid():
            from orogen_qgis.toolsets.project import parse_crs

            layer.setCrs(parse_crs(crs))
        elif crs and provider != "delimitedtext" and layer.crs().authid() != crs:
            pre.warn(
                "crs_ignored",
                f"The source declares its own CRS ({layer.crs().authid() or 'custom'}); the "
                f"crs argument ({crs}) was ignored. Use layers.set_crs only if the file is wrong.",
                Severity.INFO,
            )
        project.addMapLayer(layer)
        project.setDirty(True)  # headless QGIS does not mark the project dirty on its own
        result = describe_layer(layer)
        result.warnings[:0] = pre.warnings
        if layer_kind(layer) == "vector" and provider == "delimitedtext":
            _count_unplaced(layer, result)
        if name and display != name:
            result.warn(
                "renamed",
                f"A layer named '{name}' already exists, so this one is called '{display}'.",
                Severity.INFO,
                name=display,
            )
        return result

    @tool(destructive=False, open_world=True)
    def add_web(
        self,
        service: Literal[
            "xyz",
            "wms",
            "wmts",
            "wfs",
            "arcgis_feature",
            "oapif",
            "wcs",
            "arcgis_map",
            "vector_tiles",
        ],
        url: str | None = None,
        *,
        layer: str | None = None,
        name: str | None = None,
        crs: str | None = None,
        image_format: str | None = None,
        page_size: int | None = None,
        max_features: int | None = None,
        style_url: str | None = None,
        check_complete: bool = True,
    ) -> ToolResult[LayerInfo]:
        """Add a web layer: tiles, WMS/WMTS, WFS, OGC API Features, WCS, ArcGIS or vector tiles.

        Without ``layer``, WMS/WMTS/WFS/OGC API Features/WCS list the service's layers. WFS and
        OGC API Features layers are fetched to the end and compared with the server's count
        (``wfs_incomplete`` / ``oapif_incomplete`` are critical). WCS, ArcGIS map/image and
        vector-tile layers are for display only (``display_only``): use
        ``web.download_coverage`` for values. Basemaps carry an attribution that must appear
        on maps.

        Args:
            service: xyz, wms, wmts, wfs, arcgis_feature (a FeatureServer/MapServer layer),
                oapif (OGC API Features), wcs, arcgis_map (MapServer/ImageServer, rendered)
                or vector_tiles ({z}/{x}/{y}.pbf template or ArcGIS VectorTileServer).
            url: Service URL (the GetCapabilities base, OGC API landing page, or a template
                with {z}/{x}/{y}).
            layer: Layer, collection or coverage name in the service; for xyz a preset: osm,
                opentopomap, esri_imagery, esri_topo; for arcgis_map a sublayer id.
            name: Layer name in the project.
            crs: CRS to request (WMS/WMTS/WFS/OGC API Features/ArcGIS), or for WCS the
                coverage's real CRS when the service's code is unknown to PROJ.
            image_format: Image format for WMS/WMTS, e.g. image/png or image/jpeg.
            page_size: WFS / OGC API features per request (default: the server's).
            max_features: Fetch at most this many WFS features (the result is then partial).
            style_url: vector_tiles: a MapLibre/Mapbox GL style JSON URL.
            check_complete: Count every WFS / OGC API feature against the server's total.
        """
        from qgis.core import (
            QgsCoordinateReferenceSystem,
            QgsRasterLayer,
            QgsVectorLayer,
            QgsVectorTileLayer,
        )

        plan = plan_web_layer(service, url, layer=layer, crs=crs, image_format=image_format,
                              page_size=page_size, max_features=max_features,
                              style_url=style_url)  # fmt: skip
        project = _project()
        display = unique_layer_name(project, name or plan.name)
        if plan.kind == "vector":
            lyr: Any = QgsVectorLayer(plan.uri, display, plan.provider)
        elif plan.kind == "vector_tile":
            lyr = QgsVectorTileLayer(plan.uri, display)
        else:
            lyr = QgsRasterLayer(plan.uri, display, plan.provider)
        if not lyr.isValid():
            err = lyr.error().summary() if lyr.error() else ""
            raise ToolError(
                f"QGIS could not open the {service} layer: {err.strip() or 'no reason given'}",
                code="open_failed",
                hint="Check the URL, layer name and CRS the service supports.",
            )
        if plan.set_crs:
            lyr.setCrs(QgsCoordinateReferenceSystem(plan.set_crs))
        style_failed = (
            plan.kind == "vector_tile" and bool(style_url) and not lyr.loadDefaultStyle()[1]
        )
        project.addMapLayer(lyr)
        project.setDirty(True)
        result = describe_layer(lyr)
        if plan.set_crs:
            result.warn(
                "crs_alias",
                f"The service's CRS code is unknown to PROJ; the layer uses {plan.set_crs}.",
                Severity.INFO,
            )
        if style_failed:
            result.warn("style_not_applied", f"The style at {style_url} could not be applied; "
                        "QGIS's default style is used.", Severity.WARNING)  # fmt: skip
        if plan.display_only:
            if plan.provider == "arcgismapserver":  # colours: nodata does not apply
                result.warnings = [w for w in result.warnings if w.code != "no_nodata"]
            result.warn("display_only", plan.display_only, Severity.INFO)
        if plan.attribution:
            _set_attribution(lyr, plan.attribution)
            result.warn(
                "attribution_required",
                f"Maps using this basemap must credit: {plan.attribution}",
                Severity.INFO,
                attribution=plan.attribution,
            )
        if service == "wfs" and check_complete and url and layer:
            check_wfs_complete(lyr, url.split("?", 1)[0], layer, result)
            if max_features and any(w.code == "wfs_incomplete" for w in result.warnings):
                result.complete = False
        if service == "oapif" and check_complete and url:
            check_oapif_complete(lyr, url, plan.name, result)
        return result

    @tool(destructive=False)
    def export(
        self,
        layer: str,
        path: str,
        *,
        crs: str | None = None,
        filter: str | None = None,
        fields: list[str] | None = None,
        layer_name: str | None = None,
        cog: bool = False,
        overwrite: bool = False,
    ) -> ToolResult[ExportResult]:
        """Write a layer to a file; the format comes from the suffix.

        Vectors: .gpkg, .shp, .geojson, .fgb, .kml, .csv (WKT geometry), .gml, .parquet.
        GeoJSON and KML are always written in EPSG:4326. Rasters: .tif (GeoTIFF, or a
        Cloud-Optimised GeoTIFF with ``cog``). The written file is reopened and counted.

        Args:
            layer: Layer id or name.
            path: Absolute output path.
            crs: Reproject to this CRS while writing (default: the layer's CRS).
            filter: Write only features matching this QGIS expression (vectors).
            fields: Write only these fields (vectors).
            layer_name: Layer name inside a GeoPackage; with an existing .gpkg the layer is
                added to it, other layers are kept.
            cog: Write a Cloud-Optimised GeoTIFF (rasters).
            overwrite: Replace an existing file (or GeoPackage layer).
        """
        return export_layer(
            resolve_layer(layer),
            path,
            crs=crs,
            filter_expr=filter,
            fields=fields,
            layer_name=layer_name,
            cog=cog,
            overwrite=overwrite,
        )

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

    @tool(destructive=False, idempotent=True)
    def rename(self, layer: str, name: str) -> dict[str, str]:
        """Rename a layer: the name shown in legends and used to refer to it.

        Args:
            layer: Layer id or current name.
            name: New name, e.g. "Catchment boundary" for a map legend.
        """
        lyr = resolve_layer(layer)
        new = name.strip()
        if not new:
            raise ToolError("The new name is empty.", code="invalid_arguments")
        project = _project()
        if any(o.name() == new and o.id() != lyr.id() for o in project.mapLayers().values()):
            raise ToolError(
                f"Another layer is already called '{new}'.",
                code="already_exists",
                hint="Layer names must stay unique so tools can refer to them.",
            )
        old = lyr.name()
        lyr.setName(new)
        project.setDirty(True)
        return {"id": lyr.id(), "old_name": old, "name": new}


def unique_layer_name(project: Any, name: str) -> str:
    """``name``, or ``name_2``, ``name_3``... so every layer stays addressable by name."""
    taken = {lyr.name() for lyr in project.mapLayers().values()}
    if name not in taken:
        return name
    n = 2
    while f"{name}_{n}" in taken:
        n += 1
    return f"{name}_{n}"


def _choose_sublayer(source: str, kind: str, wanted: str | None) -> tuple[str, str, str] | None:
    """The one layer of ``source`` to open, as (uri, name, provider); None to open as given.

    A file with several layers (OSM, GeoPackage, KML folders, NetCDF variables) must say which
    one it wants: real-data test 01 opened an .osm file's *points* under the name "rivers".
    Other readings of the same data (a NetCDF raster also listed as an MDAL mesh) do not count.
    """
    from qgis.core import Qgis, QgsProviderRegistry, QgsWkbTypes

    try:
        subs = QgsProviderRegistry.instance().querySublayers(source)
    except (AttributeError, RuntimeError):  # pragma: no cover - very old QGIS
        return None
    types = {"vector": Qgis.LayerType.Vector, "raster": Qgis.LayerType.Raster}
    wanted_type = types.get(kind)
    same = [s for s in subs if wanted_type is None or s.type() == wanted_type]
    candidates = same or [s for s in subs if s.type() in types.values()]
    if wanted:
        match = [s for s in candidates if s.name() == wanted] or [
            s for s in candidates if s.name().lower() == wanted.lower()
        ]
        if not match:
            names = [s.name() for s in candidates]
            raise ToolError(
                f"'{redact(source)}' has no layer '{wanted}'.",
                code="not_found",
                hint=f"Layers: {', '.join(names) or 'none'}",
                details={"layers": names},
            )
        sub = match[0]
        return sub.uri(), sub.name(), sub.providerKey()
    if len(candidates) <= 1:
        return None
    options = []
    for sub in candidates[:50]:
        if sub.type() == Qgis.LayerType.Raster:
            what = sub.description() or "raster"
        else:
            wkb = sub.wkbType()
            what = QgsWkbTypes.displayString(wkb) if wkb else "geometry not yet known"
        options.append({"name": sub.name(), "source": sub.uri(), "type": what})
    listing = "; ".join(f"{o['name']} ({o['type']})" for o in options)
    raise ToolError(
        f"'{redact(source)}' contains {len(candidates)} layers: {listing}.",
        code="multiple_layers",
        hint=f"Pass sublayer='{options[0]['name']}' (or another name from the list).",
        details={"layers": options},
    )


def _count_unplaced(layer: Any, result: ToolResult[LayerInfo]) -> None:
    """Rows of a CSV point layer that got no geometry (bad or empty coordinates)."""
    from qgis.core import QgsFeatureRequest

    if not layer.isSpatial():
        return
    request = QgsFeatureRequest().setNoAttributes()
    total = missing = 0
    for feat in layer.getFeatures(request):
        total += 1
        if not feat.hasGeometry():
            missing += 1
        if total >= 1_000_000:
            break
    if missing:
        result.warn(
            "rows_without_geometry",
            f"{missing} of {total} rows have no usable coordinates and will not be drawn or "
            "used in spatial analysis.",
            Severity.WARNING,
            count=missing,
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


def _set_attribution(layer: Any, text: str) -> None:
    """Store the basemap credit in the layer metadata, where layouts can find it."""
    try:
        meta = layer.metadata()
        meta.setRights([text])
        layer.setMetadata(meta)
    except AttributeError:  # pragma: no cover - very old QGIS
        pass
