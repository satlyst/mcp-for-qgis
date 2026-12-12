# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""``layers`` toolset: add, inspect and remove layers in the current project."""

from __future__ import annotations

import re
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
from orogen_qgis.compat import enum_int
from orogen_qgis.delimited import is_delimited, plan_delimited
from orogen_qgis.describe import LayerInfo, describe_layer, layer_kind, redact
from orogen_qgis.export import ExportResult, export_layer
from orogen_qgis.new_layer import FieldSpec, GeometryKind, create_layer
from orogen_qgis.paths import existing_file, is_remote
from orogen_qgis.web import (
    check_oapif_complete,
    check_wfs_complete,
    plan_web_layer,
    service_base,
)

RASTER_SUFFIXES = {
    ".tif", ".tiff", ".vrt", ".img", ".jp2", ".asc", ".nc", ".hdf", ".h5", ".dem", ".bil",
    ".png", ".jpg", ".jpeg", ".sdat", ".grd", ".ecw", ".sid", ".hgt", ".dt2", ".kea",
}  # fmt: skip
POINT_CLOUD_SUFFIXES = {".las", ".laz", ".copc", ".ept", ".e57", ".bpf", ".vpc"}
#: Mesh formats only MDAL reads (NetCDF/GRIB meshes need kind="mesh").
MESH_SUFFIXES = {".2dm", ".sww", ".slf", ".xmdf", ".msh", ".mesh", ".3dm", ".adf"}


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
        kind: Literal["auto", "vector", "raster", "mesh", "point_cloud"] = "auto",
        provider: str | None = None,
        *,
        sublayer: str | None = None,
        crs: str | None = None,
        x_field: str | None = None,
        y_field: str | None = None,
        wkt_field: str | None = None,
        datasets: list[str] | None = None,
        index_dir: str | None = None,
        wait_s: float = 120.0,
    ) -> ToolResult[LayerInfo]:
        """Add a vector, raster, mesh or point-cloud layer from a file, data source or URI.

        Local paths are checked before anything changes. Remote sources (``https://``,
        ``/vsicurl/``) are opened directly without downloading. CSV/TSV files become point
        layers when they have coordinate columns (lon/lat, x/y, easting/northing) or a WKT
        column, otherwise tables. Files with several layers (GeoPackage, KML folders, NetCDF
        variables) need ``sublayer``.

        Meshes (2DM, SWW, SELAFIN, XMDF; NetCDF UGRID and GRIB with ``kind='mesh'``) report
        their dataset groups, time steps and value ranges; attach result files with
        ``datasets``. Point clouds (LAS/LAZ, COPC, EPT, E57) are indexed before they can be
        drawn or summarised: LAS/LAZ get a ``.copc.laz`` index written next to them (or in
        ``index_dir`` when that folder is read-only); the call waits up to ``wait_s`` for the
        index and statistics (Z range, classes with counts).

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
            datasets: Mesh only: result files to attach (DAT, XMDF, NetCDF...).
            index_dir: Point clouds only: folder for the .copc.laz index when the source
                folder is not writable (default: a cache in the QGIS profile).
            wait_s: Point clouds only: seconds to wait for indexing and statistics.
        """
        from qgis.core import QgsMeshLayer, QgsPointCloudLayer, QgsRasterLayer, QgsVectorLayer

        from orogen_qgis.layerkinds import point_cloud_source

        pre: ToolResult[LayerInfo] = ToolResult()
        path_part, resolved = _precheck(source, kind, provider, datasets)
        default_name = _default_name(path_part)
        if is_delimited(path_part) and not is_remote(path_part) and provider in (
            None, "delimitedtext"
        ) and resolved == "vector":  # fmt: skip
            plan = plan_delimited(path_part, x_field=x_field, y_field=y_field,
                                  wkt_field=wkt_field, crs=crs, result=pre)  # fmt: skip
            source, provider = plan.uri, "delimitedtext"
        elif (
            "|" not in source
            and provider in (None, "ogr", "gdal")
            and resolved in ("vector", "raster")
        ):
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
        index_file: str | None = None
        if resolved == "point_cloud":
            source, index_file = point_cloud_source(source, provider or _pc_provider(path_part),
                                                    index_dir)  # fmt: skip
        for k in _kind_order(resolved):
            if k == "vector":
                layer = QgsVectorLayer(source, display, provider or "ogr")
            elif k == "raster":
                if provider == "delimitedtext":
                    break
                layer = QgsRasterLayer(source, display, provider or "gdal")
            elif k == "mesh":
                layer = QgsMeshLayer(source, display, provider or "mdal")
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
        if resolved == "mesh" or layer_kind(layer) == "mesh":
            _attach_datasets(layer, datasets or [])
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
        if layer_kind(layer) == "point_cloud":
            _finish_point_cloud(layer, index_file=index_file, source=source,
                                path_part=path_part, wait_s=wait_s, pre=pre)  # fmt: skip
        project.addMapLayer(layer)
        project.setDirty(True)  # headless QGIS does not mark the project dirty on its own
        result = describe_layer(layer)
        if result.data and result.data.point_cloud and index_file:
            result.data.point_cloud.index_file = index_file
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
            check_wfs_complete(lyr, service_base(url), layer, result)
            if max_features and any(w.code == "wfs_incomplete" for w in result.warnings):
                result.complete = False
        if service == "oapif" and check_complete and url:
            check_oapif_complete(lyr, url, plan.name, result)
        return result

    @tool(destructive=False)
    def add_virtual(
        self,
        sql: str,
        name: str = "virtual",
        *,
        uid: str | None = None,
        geometry: str | None = None,
        geometry_type: str | None = None,
        crs: str | None = None,
    ) -> ToolResult[LayerInfo]:
        """Add a virtual layer: a live SQL view (SQLite/SpatiaLite) over project layers.

        Refer to layers by name in double quotes (``"towns 4326"``); they are bound by layer
        id, so renaming them later is safe. The result updates when the sources change.
        Virtual layers do NOT reproject: comparing geometries from layers in different CRSs
        without ``ST_Transform(geometry, <srid>)`` gives wrong results (``mixed_crs``, critical),
        and ``ST_Area``/``ST_Length`` on a geographic CRS give degrees (``degrees_in_sql``).
        For a one-off answer instead of a layer, use processing ``qgis:executesql`` or
        db.execute_sql.

        Args:
            sql: One SELECT (or WITH ... SELECT) statement.
            name: Layer name.
            uid: Column with unique integer ids (otherwise ids are row numbers, which change
                with the data and do not match the sources).
            geometry: The geometry column (default: detected; give it for computed columns).
            geometry_type: Point, LineString, Polygon, MultiPoint, ... for a computed column.
            crs: CRS of a computed geometry column (default: detected).
        """
        from qgis.core import QgsVectorLayer, QgsVirtualLayerDefinition, QgsWkbTypes

        from orogen_qgis import sqltext
        from orogen_qgis.layerkinds import (
            match_sources,
            null_columns,
            strip_html,
            virtual_checks,
        )

        statements = sqltext.split_statements(sql)
        if len(statements) != 1:
            raise ToolError("Give exactly one SELECT statement.", code="invalid_arguments")
        try:
            stmt = sqltext.classify(statements[0])
        except (sqltext.SqlLexError, ValueError) as e:
            raise ToolError(f"Cannot read the SQL: {e}", code="invalid_arguments") from e
        if stmt.verb not in ("select", "with") or not stmt.reads_only:
            raise ToolError("A virtual layer is a SELECT query; it cannot change data.",
                            code="invalid_arguments")  # fmt: skip
        ctes = {m.lower() for m in re.findall(r'(?i)(?:with|,)\s*"?(\w+)"?\s+as\s*\(', sql)}
        tables = [t for t in stmt.tables if t[1].lower() not in ctes]
        sources = match_sources(tables)
        result: ToolResult[LayerInfo] = ToolResult()
        mixed = virtual_checks(stmt, sources, result)

        d = QgsVirtualLayerDefinition()
        d.setQuery(stmt.text)
        for ref, lyr in sources.items():
            d.addSource(ref, lyr.id())
        if uid:
            d.setUid(uid)
        if geometry:
            d.setGeometryField(geometry)
        if geometry_type:
            from qgis.core import Qgis

            wkb = QgsWkbTypes.parseType(geometry_type)
            if wkb in (Qgis.WkbType.Unknown, Qgis.WkbType.NoGeometry):
                raise ToolError(f"Unknown geometry type '{geometry_type}'.",
                                code="invalid_arguments")  # fmt: skip
            d.setGeometryWkbType(wkb)
        if crs:
            from orogen_qgis.toolsets.project import parse_crs

            c = parse_crs(crs)
            if not c.postgisSrid():
                raise ToolError(f"{crs} has no SRID a virtual layer can use.",
                                code="invalid_arguments")  # fmt: skip
            d.setGeometrySrid(c.postgisSrid())
        project = _project()
        display = unique_layer_name(project, name)
        layer = QgsVectorLayer(d.toString(), display, "virtual")
        if not layer.isValid():
            provider_error = layer.dataProvider().error().message() if layer.dataProvider() else ""
            reason = strip_html(provider_error) or layer.error().summary() or "no reason given"
            raise ToolError(f"The query failed: {reason}", code="sql_error",
                            hint="Virtual layers use SQLite/SpatiaLite SQL; layer names in "
                            'double quotes, e.g. SELECT * FROM "my layer".')  # fmt: skip
        project.addMapLayer(layer)
        project.setDirty(True)
        described = describe_layer(layer)
        described.warnings[:0] = result.warnings
        described.complete = described.complete and result.complete
        empty = layer.featureCount() == 0
        if mixed and empty:
            described.warn(
                "empty_result",
                "The query returned no rows; with layers in different CRSs that is the usual "
                "symptom.",
                Severity.WARNING,
            )
        nulls = null_columns(layer)
        if nulls:
            described.warn(
                "null_column",
                f"Column(s) {', '.join(nulls)} are NULL in every row checked. SQLite returns "
                "NULL for unsupported calls (e.g. ST_Area(geom, 1)) instead of failing.",
                Severity.WARNING,
                columns=nulls,
            )
        if not uid:
            described.warn("no_uid", "Feature ids are row numbers (pass uid to keep the "
                           "source ids).", Severity.INFO)  # fmt: skip
        if name != display:
            described.warn("renamed", f"A layer named '{name}' already exists, so this one is "
                           f"called '{display}'.", Severity.INFO, name=display)  # fmt: skip
        return described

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

    @tool(destructive=False)
    def create(
        self,
        name: str,
        geometry: GeometryKind,
        *,
        crs: str = "EPSG:4326",
        fields: list[FieldSpec] | None = None,
        path: str | None = None,
        z: bool = False,
        overwrite: bool = False,
    ) -> ToolResult[LayerInfo]:
        """Create an empty vector layer to add features to (features_add).

        Args:
            name: Layer name.
            geometry: point, multipoint, line, multiline, polygon, multipolygon, or none (a
                table).
            crs: CRS of the layer, e.g. EPSG:32633 (ignored for a table).
            fields: ``[{"name": "height", "type": "double"}]``; types: integer, integer64,
                double, string, date, datetime, boolean.
            path: Absolute .gpkg path to store it in a new GeoPackage; default: a temporary
                memory layer (lost when the project closes unless exported).
            z: Geometries carry heights (Z).
            overwrite: Replace an existing GeoPackage at path.
        """
        layer = create_layer(name, geometry, crs=crs, fields=fields, path=path, z=z,
                             overwrite=overwrite)  # fmt: skip
        result = describe_layer(layer)
        if path is None:
            result.warn(
                "memory_layer",
                "This is a memory layer: it is lost when the project closes. Pass path= or use "
                "layers_export to keep it.",
                Severity.INFO,
            )
        return result

    @tool(destructive=True, idempotent=True)
    def remove(self, layer: str, *, discard_edits: bool = False) -> dict[str, str]:
        """Remove a layer from the project. The data source on disk is not touched.

        Args:
            layer: Layer id or name.
            discard_edits: Remove it even if it has unsaved edits, which are then lost.
        """
        lyr = resolve_layer(layer)
        if getattr(lyr, "isModified", lambda: False)() and not discard_edits:
            raise ToolError(
                f"'{lyr.name()}' has unsaved edits; removing it would lose them.",
                code="unsaved_changes",
                hint="Save them with edits_commit, drop them with edits_rollback, or pass "
                "discard_edits=true.",
            )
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
    if (suffix in POINT_CLOUD_SUFFIXES or path.lower().endswith(".copc.laz")
            or Path(path).name.lower() == "ept.json"):  # fmt: skip
        return "point_cloud"
    if suffix in MESH_SUFFIXES:
        return "mesh"
    if suffix in RASTER_SUFFIXES:
        return "raster"
    return "vector"


def _kind_order(kind: str) -> tuple[str, ...]:
    # Try the guess first, then the other common kinds, so odd extensions still open.
    if kind == "vector":
        return ("vector", "raster")
    if kind == "raster":
        return ("raster", "vector", "mesh")
    return (kind,)


def _precheck(source: str, kind: str, provider: str | None,
              datasets: list[str] | None) -> tuple[str, str]:  # fmt: skip
    """Check local files exist before anything changes; returns (path, resolved kind)."""
    path_part = source.split("|", 1)[0]
    if not is_remote(path_part) and provider in (None, "ogr", "gdal", "pdal", "copc", "ept",
                                                 "mdal", "delimitedtext"):  # fmt: skip
        existing_file(path_part, "data file")
    resolved = _guess_kind(path_part) if kind == "auto" else kind
    if datasets and resolved != "mesh":
        raise ToolError("datasets applies to meshes only.", code="invalid_arguments",
                        hint="Pass kind='mesh' for a NetCDF/GRIB mesh.")  # fmt: skip
    for ds in datasets or []:
        existing_file(ds, "mesh result file")
    return path_part, resolved


def _finish_point_cloud(layer: Any, *, index_file: str | None, source: str, path_part: str,
                        wait_s: float, pre: ToolResult[Any]) -> None:  # fmt: skip
    """Wait for the index and statistics; fail when the index could not be written."""
    from orogen_qgis.layerkinds import wait_point_cloud

    existed = bool(index_file and Path(index_file).exists())
    wait_point_cloud(layer, wait_s)
    if enum_int(layer.dataProvider().indexingState()) == 0 and index_file:
        raise ToolError(
            f"QGIS could not index '{path_part}' (it writes {index_file}).",
            code="index_failed",
            hint="Pass index_dir with a writable folder that has room for a copy of "
            "the points, or convert to COPC first.",
        )
    if index_file and not existed and Path(index_file).exists():
        size = Path(index_file).stat().st_size / 1e6
        pre.warn("index_written", f"Indexed into {index_file} ({size:.1f} MB); later "
                 "loads reuse it.", Severity.INFO, path=index_file)  # fmt: skip
    if index_file and Path(source) != Path(path_part):
        pre.warn("index_elsewhere", f"The source folder is not writable, so the index "
                 f"is in {Path(index_file).parent}.", Severity.INFO)  # fmt: skip


def _attach_datasets(layer: Any, paths: list[str]) -> None:
    """Attach mesh result files; addDatasets only says False, so check the groups appear.

    Through the layer, not the provider: the layer keeps the list of result files, which
    it needs to re-attach them when it reloads (mesh.show, project save and load).
    """
    for path in paths:
        before = layer.datasetGroupCount()
        if not layer.addDatasets(path) or layer.datasetGroupCount() == before:
            raise ToolError(
                f"QGIS could not attach '{path}' to the mesh.",
                code="dataset_failed",
                hint="Check that the file belongs to this mesh (same vertex/face count) and is "
                "a format MDAL reads (DAT, XMDF, NetCDF, ...).",
            )


def _pc_provider(path: str) -> str:
    low = path.lower()
    if low.endswith(".copc.laz"):
        return "copc"
    if Path(low).name == "ept.json":
        return "ept"
    if low.endswith(".vpc"):
        return "vpc"
    return "pdal"


def _set_attribution(layer: Any, text: str) -> None:
    """Store the basemap credit in the layer metadata, where layouts can find it."""
    try:
        meta = layer.metadata()
        meta.setRights([text])
        layer.setMetadata(meta)
    except AttributeError:  # pragma: no cover - very old QGIS
        pass
