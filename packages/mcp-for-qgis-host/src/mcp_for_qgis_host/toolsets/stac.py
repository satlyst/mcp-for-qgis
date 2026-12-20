# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""STAC toolset: find satellite scenes for an area and load their bands as physical values."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mcp_for_qgis_host import stac
from mcp_for_qgis_host.paths import guard_write
from mcp_for_qgis_host.refs import CrsRef, FileOut
from mcp_for_qgis_host.stac import LoadResult, Resampling, SearchResult
from mcp_for_qgis_host.toolsets.web import _add_raster, resolve_aoi
from mcp_for_qgis_protocol import ToolError, ToolResult, Toolset, tool

#: Most item ids one stac.load call takes.
MAX_LOAD_ITEMS = 50


@dataclass
class CollectionInfo:
    """A collection of a STAC catalogue."""

    id: str
    title: str
    temporal: list[str | None]
    license: str | None


@dataclass
class CollectionList:
    """Collections of a catalogue, filtered."""

    catalog: str
    total: int
    collections: list[CollectionInfo]


def _aoi_4326(aoi: str | None, bbox: list[float] | None, aoi_crs: CrsRef | None) -> Any:
    """The AOI as an EPSG:4326 polygon (densified before transforming)."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsGeometry,
        QgsProject,
        QgsRectangle,
    )

    (x0, y0, x1, y1), crs = resolve_aoi(aoi, bbox, aoi_crs)
    geom = QgsGeometry.fromRect(QgsRectangle(x0, y0, x1, y1))
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    if crs.authid() != "EPSG:4326":
        geom = geom.densifyByCount(32)
        geom.transform(QgsCoordinateTransform(crs, wgs84, QgsProject.instance()))
    r = geom.boundingBox()
    if r.xMinimum() < -180 or r.xMaximum() > 180 or r.yMinimum() < -90 or r.yMaximum() > 90:
        raise ToolError(f"The AOI {r.toString(4)} is outside longitude/latitude bounds.",
                        code="invalid_arguments")  # fmt: skip
    return geom


class StacToolset(Toolset):
    """Satellite imagery from STAC catalogues."""

    name = "stac"
    description = (
        "Search STAC catalogues (Earth Search, Planetary Computer, Copernicus Data Space or any "
        "STAC API) for scenes over an area and load their bands as physical values "
        "(reflectance, kelvin) on one grid, with cloud masking."
    )

    @tool(read_only=True, open_world=True)
    def collections(
        self, catalog: str = "earth_search", query: str | None = None
    ) -> ToolResult[CollectionList]:
        """List the collections of a STAC catalogue.

        Args:
            catalog: earth_search, planetary_computer, cdse or a STAC API URL.
            query: Only collections whose id or title contains this (case ignored).
        """
        url = stac.catalog_url(catalog)
        data = stac._get_json(url + "/collections")
        cols = list(data.get("collections", []))
        nxt = next((ln for ln in data.get("links", []) if ln.get("rel") == "next"), None)
        while nxt is not None and len(cols) < 5000:
            page = stac._get_json(nxt["href"])
            cols.extend(page.get("collections", []))
            nxt = next((ln for ln in page.get("links", []) if ln.get("rel") == "next"), None)
        q = (query or "").lower()
        out = []
        for c in cols:
            if q and q not in c.get("id", "").lower() and q not in str(c.get("title", "")).lower():
                continue
            temporal = (c.get("extent") or {}).get("temporal") or {}
            interval = (temporal.get("interval") or [[None, None]])[0]
            out.append(
                CollectionInfo(
                    id=c["id"],
                    title=str(c.get("title", "")),
                    temporal=list(interval),
                    license=c.get("license"),
                )
            )
        return ToolResult(data=CollectionList(catalog=url, total=len(cols), collections=out))

    @tool(read_only=True, open_world=True)
    def search(
        self,
        collections: list[str],
        *,
        catalog: str = "earth_search",
        aoi: str | None = None,
        bbox: list[float] | None = None,
        aoi_crs: CrsRef | None = None,
        datetime: str | None = None,
        max_cloud: float | None = None,
        max_items: int = 1000,
        limit: int = 50,
        offset: int = 0,
    ) -> ToolResult[SearchResult]:
        """Find scenes over an area: every page, duplicates removed, AOI coverage measured.

        Results are grouped by date with the share of the AOI each date covers and its CRSs.
        Reprocessed copies of one acquisition (Planetary Computer keeps both) are removed,
        keeping the latest processing. ``cloud_cover`` is per scene, not per AOI. ``assets``
        lists the bands and how stac.load turns them into physical values.

        Args:
            collections: Collection ids, e.g. ["sentinel-2-l2a"] or ["landsat-c2-l2"]
                (stac.collections lists them).
            catalog: earth_search (default), planetary_computer, cdse or a STAC API URL.
            aoi: Layer whose extent is the area of interest.
            bbox: Area of interest [xmin, ymin, xmax, ymax] in aoi_crs.
            aoi_crs: CRS of bbox (default EPSG:4326).
            datetime: '2023-11-01/2023-11-30' (whole days, UTC), one day, or an RFC 3339
                interval ('../2020-01-01' for open ends).
            max_cloud: Largest scene cloud cover in percent.
            max_items: Most items to fetch from the catalogue.
            limit: Items listed in this answer (dates cover all of them).
            offset: Skip this many items in the list (paging).
        """
        if not collections:
            raise ToolError("Give at least one collection.", code="invalid_arguments",
                            hint="stac.collections lists the catalogue's collections.")  # fmt: skip
        if max_cloud is not None and not 0 <= max_cloud <= 100:
            raise ToolError("max_cloud is a percentage (0-100).", code="invalid_arguments")
        if not 1 <= max_items <= stac.MAX_ITEMS:
            raise ToolError(f"max_items must be 1-{stac.MAX_ITEMS}.", code="invalid_arguments")
        url = stac.catalog_url(catalog)
        geom = _aoi_4326(aoi, bbox, aoi_crs)
        return stac.search(url, collections, geom, datetime=datetime, max_cloud=max_cloud,
                           max_items=max_items, limit=max(1, min(limit, 500)),
                           offset=max(0, offset))  # fmt: skip

    @tool(destructive=False, open_world=True)
    def load(
        self,
        items: list[str],
        bands: list[str],
        path: FileOut,
        *,
        catalog: str = "earth_search",
        collection: str | None = None,
        aoi: str | None = None,
        bbox: list[float] | None = None,
        aoi_crs: CrsRef | None = None,
        resolution: float | None = None,
        crs: CrsRef | None = None,
        resampling: Resampling = "auto",
        cloud_mask: bool = False,
        values: Literal["physical", "raw"] = "physical",
        overwrite: bool = False,
        add_to_project: bool = True,
        name: str | None = None,
    ) -> ToolResult[LoadResult]:
        """Load bands of STAC items over an area as one GeoTIFF of physical values.

        Items are mosaicked on one grid (one CRS; snapped to the items' own pixel grid):
        each pixel comes from the first item, in the order given, with valid (and with
        cloud_mask, cloud-free) data. Values are converted per catalogue, not just from
        metadata, because metadata is wrong on major catalogues: Sentinel-2 reflectance
        (DN to 0-1, the -1000 offset handled per catalogue and processing baseline),
        Landsat Collection 2 reflectance and surface temperature in kelvin; class bands
        (SCL, QA) are left as classes. ``implausible_values`` (critical) flags reflectance
        that a wrong scale/offset would produce. Planetary Computer assets are signed
        automatically; S3 assets need credentials (``credentials_required``).

        Args:
            items: Item ids from stac.search (one date for a scene; several to mosaic).
            bands: Asset keys or common names, e.g. ["red", "nir"], ["B04", "B08"],
                ["lwir11"], ["scl"]. One-band assets only (not RGB pictures like visual).
            path: Output GeoTIFF (Float32, nodata -9999).
            catalog: The catalogue the items came from.
            collection: The items' collection (needed only when they were not just searched).
            aoi: Layer whose extent is the area of interest.
            bbox: Area of interest [xmin, ymin, xmax, ymax] in aoi_crs.
            aoi_crs: CRS of bbox (default EPSG:4326).
            resolution: Pixel size in the output CRS units (default: the finest band's).
            crs: Output CRS (default: the items' CRS covering most of the AOI).
            resampling: auto (nearest at native or finer size, average when coarser),
                nearest, bilinear or average. Class bands always use nearest/mode.
            cloud_mask: Mask cloud, shadow and defective pixels with each item's SCL
                (Sentinel-2) or QA_PIXEL (Landsat). On a grid coarser than the mask, cells
                more than 20 % cloud are masked.
            values: physical (reflectance, kelvin) or raw (as stored).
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
        if not items or not bands:
            raise ToolError("Give items and bands.", code="invalid_arguments")
        if len(items) > MAX_LOAD_ITEMS:
            raise ToolError(f"At most {MAX_LOAD_ITEMS} items per load.", code="invalid_arguments",
                            hint="Load one date at a time.")  # fmt: skip
        if len(set(items)) != len(items):
            raise ToolError("items has repeated ids.", code="invalid_arguments")
        url = stac.catalog_url(catalog)
        geom = _aoi_4326(aoi, bbox, aoi_crs)
        found = stac.get_items(url, items, collection)
        tmp = out.with_name(out.stem + ".part.tif")
        try:
            result = stac.load(
                url,
                found,
                bands,
                str(tmp),
                geom,
                resolution=resolution,
                crs=crs,
                resampling=resampling,
                cloud_mask=cloud_mask,
                values=values,
            )
            tmp.replace(out)
        finally:
            tmp.unlink(missing_ok=True)
            Path(str(tmp) + ".aux.xml").unlink(missing_ok=True)
        data = result.data
        assert data is not None
        data.path = str(out)
        if add_to_project:
            data.layer = _add_raster(str(out), name or out.stem, result)
        return result
