# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Web toolset: analysis-grade downloads from coverage services."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from mcp_for_qgis_host import coverage
from mcp_for_qgis_host.coverage import CoverageDownload
from mcp_for_qgis_host.paths import guard_write
from mcp_for_qgis_host.refs import CrsRef, FileOut
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool


def resolve_aoi(aoi: str | None, bbox: list[float] | None, aoi_crs: CrsRef | None) -> tuple[
    tuple[float, float, float, float], Any
]:  # fmt: skip
    """An AOI rectangle and its CRS, from a layer's extent or a bbox."""
    from mcp_for_qgis_host.toolsets.layers import resolve_layer
    from mcp_for_qgis_host.toolsets.project import parse_crs

    if (aoi is None) == (bbox is None):
        raise ToolError("Give aoi (a layer) or bbox (one of them).", code="invalid_arguments")
    if aoi is not None:
        layer = resolve_layer(aoi)
        e = layer.extent()
        if e.isEmpty() or e.isNull():
            raise ToolError(f"Layer '{aoi}' has an empty extent.", code="invalid_arguments")
        return (e.xMinimum(), e.yMinimum(), e.xMaximum(), e.yMaximum()), layer.crs()
    assert bbox is not None
    if len(bbox) != 4 or not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
        raise ToolError(
            "bbox must be [xmin, ymin, xmax, ymax] with xmin < xmax and ymin < ymax.",
            code="invalid_arguments",
        )
    crs = parse_crs(aoi_crs or "EPSG:4326")
    if crs.isGeographic() and not (-180 <= bbox[0] <= 180 and -90 <= bbox[1] <= 90):
        raise ToolError(
            f"bbox {bbox} is not longitude/latitude, but aoi_crs is {crs.authid()}.",
            code="invalid_arguments",
            hint="Pass aoi_crs with the bbox's CRS.",
        )
    return (bbox[0], bbox[1], bbox[2], bbox[3]), crs


class WebToolset(Toolset):
    """Analysis-grade data from web services."""

    name = "web"
    description = (
        "Download measurement-grade rasters from web services (WCS, ArcGIS ImageServer) on "
        "the service's native grid, with nodata, CRS and units checked."
    )

    @tool(destructive=False, open_world=True)
    def download_coverage(
        self,
        service: Literal["wcs", "arcgis_image"],
        url: str,
        path: FileOut,
        *,
        coverage_id: str | None = None,
        aoi: str | None = None,
        bbox: list[float] | None = None,
        aoi_crs: CrsRef | None = None,
        version: Literal["auto", "2.0.1", "1.0.0"] = "auto",
        crs: CrsRef | None = None,
        nodata: float | None = None,
        values: Literal["physical", "raw"] = "physical",
        bands: list[int] | None = None,
        mosaic_rule: dict[str, Any] | None = None,
        pixel_size: float | None = None,
        overwrite: bool = False,
        add_to_project: bool = True,
        name: str | None = None,
    ) -> ToolResult[CoverageDownload]:
        """Download the values of a WCS coverage or ArcGIS ImageServer for an area.

        Use this, not a WCS/ImageServer map layer, for any number: map layers are resampled by
        the server to the view, and ArcGIS layers are rendered colours. The AOI is snapped
        outward to the service's native grid and requested in its native CRS without
        resampling; every tile is checked against that grid (``resampled_by_server`` if not).
        Nodata is written explicitly; ``nodata_suspect`` / ``nodata_unknown`` flag zeros that
        may be missing data. Known units are applied (SoilGrids: divided into conventional
        units with ``values='physical'``).

        Args:
            service: wcs or arcgis_image (an ImageServer URL).
            url: Service URL (WCS base URL, keeping parameters such as map=; or
                .../ImageServer).
            path: Output GeoTIFF.
            coverage_id: WCS coverage id (omit to list the coverages).
            aoi: Layer whose extent is the area of interest.
            bbox: Area of interest [xmin, ymin, xmax, ymax] in aoi_crs.
            aoi_crs: CRS of bbox (default EPSG:4326).
            version: WCS version; auto picks 2.0.1 unless only 1.0 declares nodata.
            crs: The coverage's real CRS, when the service's code is unknown to PROJ.
            nodata: Nodata value to write (overrides the service's).
            values: physical (convert known scaled units) or raw (as stored).
            bands: ImageServer band ids (0-based) to fetch (default all).
            mosaic_rule: ImageServer mosaic rule (JSON object) to pin which images are used.
            pixel_size: ImageServer only: a coarser pixel size in the service's units (values
                are then nearest-neighbour samples, flagged ``sampled_coarser``).
            overwrite: Replace an existing file at path.
            add_to_project: Add the raster to the project.
            name: Layer name in the project.
        """
        out = Path(path).expanduser()
        if not out.is_absolute():
            raise ToolError("path must be absolute.", code="invalid_arguments")
        if out.suffix.lower() not in (".tif", ".tiff"):
            raise ToolError("path must end in .tif.", code="invalid_arguments")
        if out.exists() and not overwrite:
            raise ToolError(f"'{out}' exists.", code="already_exists",
                            hint="Pass overwrite=true or another path.")  # fmt: skip
        guard_write(out)
        if service == "wcs" and not coverage_id:
            listed = coverage.list_coverages(coverage._strip_ows_params(url))
            shown = ", ".join(c for c, _ in listed[:40]) + (" ..." if len(listed) > 40 else "")
            raise ToolError(
                f"The service has {len(listed)} coverages; pick one with coverage_id.",
                code="invalid_arguments",
                hint=f"Coverages: {shown}" if listed else "The capabilities list no coverages.",
                details={"coverages": [{"id": c, "title": t} for c, t in listed[:300]]},
            )
        if pixel_size is not None and service != "arcgis_image":
            raise ToolError("pixel_size is for arcgis_image only; WCS downloads keep the "
                            "native grid.", code="invalid_arguments")  # fmt: skip
        rect, rect_crs = resolve_aoi(aoi, bbox, aoi_crs)
        tmp = out.with_name(out.stem + ".part.tif")
        try:
            if service == "wcs":
                assert coverage_id is not None
                result = coverage.download_wcs(
                    url, coverage_id, rect, rect_crs, str(tmp), version=version, crs=crs,
                    nodata=nodata, values=values,
                )  # fmt: skip
            else:
                result = coverage.download_image(
                    url, rect, rect_crs, str(tmp), bands=bands, nodata=nodata,
                    mosaic_rule=mosaic_rule, pixel_size=pixel_size,
                )  # fmt: skip
            tmp.replace(out)
        finally:
            tmp.unlink(missing_ok=True)
        data = result.data
        assert data is not None
        data.path = str(out)
        if add_to_project:
            data.layer = _add_raster(str(out), name or out.stem, result)
        return result


def _add_raster(path: str, name: str, result: ToolResult[Any]) -> str:
    from qgis.core import QgsProject, QgsRasterLayer

    from mcp_for_qgis_host.toolsets.layers import unique_layer_name

    project = QgsProject.instance()
    layer = QgsRasterLayer(path, unique_layer_name(project, name), "gdal")
    if not layer.isValid():
        result.warn("not_added", f"QGIS could not open {path}.", Severity.WARNING)
        return ""
    project.addMapLayer(layer)
    project.setDirty(True)
    return str(layer.name())
