# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""STAC search and loading with physical values.

Measured on Earth Search, Planetary Computer and Copernicus Data Space
(docs/research/web-services-research.md):

- search results are paged and capped silently; Planetary Computer gives no total;
- the same acquisition appears more than once (reprocessing), so mosaics must de-duplicate;
- the DN -> reflectance rule differs by catalogue, and metadata alone gets it wrong:
  Earth Search ``sentinel-2-l2a`` pixels flagged ``earthsearch:boa_offset_applied`` already
  have the -1000 offset removed while ``raster:bands`` still says ``offset: -0.1``;
  Planetary Computer publishes no scale/offset at all and keeps the +1000 offset for
  processing baseline >= 04.00;
- ``eo:cloud_cover`` is per scene, not per AOI;
- Planetary Computer assets need a SAS token; some catalogues serve ``s3://`` assets that
  need credentials.
"""

from __future__ import annotations

import json
import math
import re
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mcp_for_qgis_host import waiting
from mcp_for_qgis_host.coverage import fetch, require_http
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

CATALOGS = {
    "earth_search": "https://earth-search.aws.element84.com/v1",
    "planetary_computer": "https://planetarycomputer.microsoft.com/api/stac/v1",
    "cdse": "https://stac.dataspace.copernicus.eu/v1",
}
#: Items per search page (Earth Search returned HTTP 502 for limit >= 300).
PAGE = 100
#: Most items fetched by one search.
MAX_ITEMS = 2000
#: Largest loaded raster, pixels per band.
MAX_PIXELS = 40_000_000
#: Sentinel-2 SCL classes treated as cloud: saturated/defective, shadow, cloud medium/high,
#: cirrus.
SCL_CLOUD = {1, 3, 8, 9, 10}
#: Landsat QA_PIXEL bits treated as cloud: fill, dilated cloud, cirrus, cloud, shadow.
QA_CLOUD_BITS = (0, 1, 2, 3, 4)
#: When the output grid is coarser than the cloud mask, a cell is masked when more than this
#: share of its observed mask pixels is cloud. The data are averages of every native pixel,
#: so a kept cell can hold up to this much cloud; 0.5 (the majority) would keep cells that
#: are half cloud.
CLOUD_FRACTION_MAX = 0.2
#: Most source pixels read per band (coarse grids average every native pixel).
MAX_SOURCE_PIXELS = 1_500_000_000
#: Surface reflectance above this is implausible (bright snow/cloud reach about 1.2).
REFLECTANCE_MAX = 1.6
#: Share of reflectance pixels below 0 that is suspicious / almost certainly a wrong offset.
NEGATIVE_WARNING = 0.02
NEGATIVE_CRITICAL = 0.25

Resampling = Literal["auto", "nearest", "bilinear", "average"]

_ITEMS: dict[tuple[str, str], dict[str, Any]] = {}
_TOKENS: dict[str, tuple[str, float]] = {}


def catalog_url(catalog: str) -> str:
    """A preset name or a STAC API URL -> the API root URL."""
    if catalog in CATALOGS:
        return CATALOGS[catalog]
    if not catalog.startswith(("http://", "https://")):
        raise ToolError(
            f"Unknown catalog '{catalog}'.",
            code="invalid_arguments",
            hint=f"Presets: {', '.join(CATALOGS)}; or a STAC API URL.",
        )
    return catalog.rstrip("/").removesuffix("/search")


def provider(url: str) -> str:
    """Which catalogue family a URL belongs to (rules differ per provider)."""
    host = urllib.parse.urlparse(url).netloc
    if "earth-search" in host:
        return "earth_search"
    if "planetarycomputer" in host:
        return "planetary_computer"
    if "dataspace.copernicus.eu" in host:
        return "cdse"
    return "other"


# ----------------------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------------------


def _post(url: str, body: dict[str, Any]) -> dict[str, Any]:
    # On a plain thread in QGIS Desktop, so a slow catalogue does not freeze the window.
    return waiting.in_thread("the catalogue search", lambda: _post_now(url, body), abandon=True)


def _post_now(url: str, body: dict[str, Any]) -> dict[str, Any]:
    data = json.dumps(body).encode()
    require_http(url)  # a "next" link comes from the server
    req = urllib.request.Request(  # noqa: S310 - http(s) catalogue URL
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "mcp-for-qgis-host"},
    )
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:  # noqa: S310
                return dict(json.loads(resp.read()))
        except urllib.error.HTTPError as e:
            text = e.read()[:500].decode("utf-8", "replace")
            if e.code >= 500 and attempt < 2:
                last = e
                time.sleep(2 * (attempt + 1))
                continue
            raise ToolError(f"The catalogue refused the search (HTTP {e.code}): {text}",
                            code="service_error") from e  # fmt: skip
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise ToolError(f"Could not reach the catalogue: {last}", code="network_error")


def _get_json(url: str) -> dict[str, Any]:
    data, _ = fetch(url, timeout=90)
    try:
        return dict(json.loads(data))
    except ValueError as e:
        raise ToolError(f"Not JSON: {url}", code="service_error") from e


# ----------------------------------------------------------------------------------------
# Item facts
# ----------------------------------------------------------------------------------------


def item_crs(item: dict[str, Any], asset: dict[str, Any] | None = None) -> str | None:
    """'EPSG:32644' from proj:code / proj:epsg (the asset, the item, then its data assets)."""
    # Copernicus Data Space states it only per asset.
    data = [a for a in item.get("assets", {}).values() if "data" in (a.get("roles") or [])]
    for src in (asset or {}, item.get("properties", {}), *data):
        code = src.get("proj:code")
        if code:
            return str(code)
        epsg = src.get("proj:epsg")
        if epsg:
            return f"EPSG:{epsg}"
    return None


def item_tile(item: dict[str, Any]) -> str:
    """The item's tile id (MGRS tile or Landsat path/row), '' if unknown."""
    p = item.get("properties", {})
    for key in ("s2:mgrs_tile", "grid:code", "mgrs:grid_square"):
        if p.get(key):
            if key == "mgrs:grid_square":
                return f"{p.get('mgrs:utm_zone', '')}{p.get('mgrs:latitude_band', '')}{p[key]}"
            return str(p[key]).removeprefix("MGRS-")
    if p.get("landsat:wrs_path"):
        return f"{p['landsat:wrs_path']}/{p.get('landsat:wrs_row', '')}"
    return ""


def baseline(item: dict[str, Any]) -> str:
    """The processing baseline / version ('05.10'), '' if unknown."""
    p = item.get("properties", {})
    return str(p.get("s2:processing_baseline") or p.get("processing:version") or "")


def _processed_at(item: dict[str, Any]) -> str:
    p = item.get("properties", {})
    for key in ("processing:datetime", "s2:generation_time", "landsat:product_generated",
                "updated", "created"):  # fmt: skip
        if p.get(key):
            return str(p[key])
    m = re.search(r"_(\d{8}T\d{6})$", item.get("id", ""))
    return m.group(1) if m else ""


def _version_key(item: dict[str, Any]) -> tuple[float, str]:
    try:
        b = float(baseline(item) or 0)
    except ValueError:
        b = 0.0
    return (b, _processed_at(item))


def dedupe(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Keep one item per acquisition (platform, tile, sensing time): the latest processing."""
    best: dict[tuple[str, ...], dict[str, Any]] = {}
    dropped: list[dict[str, str]] = []
    for it in items:
        p = it.get("properties", {})
        when = str(p.get("datetime") or "")[:19]
        key: tuple[str, ...] = (str(it.get("collection")), str(p.get("platform", "")).lower(),
                                item_tile(it), when)  # fmt: skip
        if not key[2] or not when:
            key = (*key, str(it["id"]))
        if key in best:
            old = best[key]
            keep, drop = (it, old) if _version_key(it) > _version_key(old) else (old, it)
            best[key] = keep
            version = baseline(keep) or _processed_at(keep)
            dropped.append({"dropped": drop["id"], "kept": keep["id"],
                            "reason": f"same acquisition; kept processing {version}"})  # fmt: skip
        else:
            best[key] = it
    kept_ids = {i["id"] for i in best.values()}
    return [i for i in items if i["id"] in kept_ids], dropped


# ----------------------------------------------------------------------------------------
# Values: DN -> physical
# ----------------------------------------------------------------------------------------

Kind = Literal["reflectance", "temperature", "classes", "other"]


@dataclass
class Rule:
    """How to turn an asset's stored numbers into physical values."""

    scale: float
    offset: float
    how: str
    kind: Kind = "other"
    known: bool = True
    note: str | None = None


_CATEGORICAL = re.compile(r"(?i)^(scl|scl_.*|qa|qa_.*|.*_qa|cloud_qa|cld_.*|snw_.*|mask.*)$")
_REFLECTANCE_KEYS = re.compile(
    r"(?i)^(b0?[1-9]|b1[0-2]|b8a)(_\d+m)?$|^(coastal|blue|green|red|rededge\d?|nir\d*|"
    r"nir08|nir09|swir\d*|swir16|swir22|cirrus)$"
)


def _metadata_scale(asset: dict[str, Any]) -> tuple[float, float] | None:
    rb = asset.get("raster:bands") or []
    if rb and isinstance(rb[0], dict) and ("scale" in rb[0] or "offset" in rb[0]):
        return float(rb[0].get("scale", 1.0)), float(rb[0].get("offset", 0.0))
    if "raster:scale" in asset or "raster:offset" in asset:
        return float(asset.get("raster:scale", 1.0)), float(asset.get("raster:offset", 0.0))
    bands = asset.get("bands") or []
    if bands and isinstance(bands[0], dict) and "raster:scale" in bands[0]:
        return float(bands[0]["raster:scale"]), float(bands[0].get("raster:offset", 0.0))
    return None


def asset_nodata(asset: dict[str, Any]) -> float | None:
    """The asset's nodata value as published (raster:bands, nodata, bands)."""
    rb = asset.get("raster:bands") or []
    if rb and isinstance(rb[0], dict) and rb[0].get("nodata") is not None:
        return float(rb[0]["nodata"])
    if asset.get("nodata") is not None:
        return float(asset["nodata"])
    bands = asset.get("bands") or []
    if bands and isinstance(bands[0], dict) and bands[0].get("nodata") is not None:
        return float(bands[0]["nodata"])
    return None


def value_rule(url: str, item: dict[str, Any], key: str, asset: dict[str, Any]) -> Rule:
    """The DN -> physical rule for one asset of one item (see the module docstring)."""
    coll = str(item.get("collection", "")).lower()
    landsat_l2 = "landsat" in coll and ("c2-l2" in coll or "c2l2" in coll)
    classified = "classification:classes" in asset or "classification:bitfields" in asset
    if landsat_l2 and key.lower() in ("qa", "st_qa") and not classified:
        # Not a class band: ST_QA is the surface-temperature uncertainty, kelvin x 0.01
        # (USGS Landsat 8-9 Collection 2 Level-2 Science Product Guide).
        return Rule(0.01, 0.0, "USGS Collection 2 Level-2 surface temperature uncertainty (K)")
    if (
        _CATEGORICAL.match(key)
        or "classification:classes" in asset
        or "classification:bitfields" in asset
    ):
        return Rule(1.0, 0.0, "classes or bit flags (not scaled)", "classes")
    props = item.get("properties", {})
    meta = _metadata_scale(asset)
    prov = provider(url)
    if coll.startswith("sentinel-2") and "l2a" in coll and _REFLECTANCE_KEYS.match(key):
        return _sentinel2_rule(prov, coll, item, props, meta)
    if landsat_l2:
        return _landsat_rule(key, meta)
    if meta:
        return Rule(meta[0], meta[1], "STAC raster scale/offset")
    return Rule(1.0, 0.0, "as stored (no scale/offset published)", known=False)


def _sentinel2_rule(
    prov: str,
    coll: str,
    item: dict[str, Any],
    props: dict[str, Any],
    meta: tuple[float, float] | None,
) -> Rule:
    if prov == "earth_search" and coll == "sentinel-2-l2a":
        if props.get("earthsearch:boa_offset_applied"):
            note = None
            if meta and meta[1] != 0:
                note = (
                    f"the catalogue says offset {meta[1]:g}, but these pixels already have the "
                    "-1000 offset removed (earthsearch:boa_offset_applied); applying it would "
                    "subtract it twice, so it was not applied"
                )
            return Rule(0.0001, 0.0, "DN x 0.0001 (offset already removed by the catalogue)",
                        "reflectance", note=note)  # fmt: skip
        if meta:
            return Rule(meta[0], meta[1], "raster:bands scale/offset", "reflectance")
        return Rule(0.0001, 0.0, "DN x 0.0001 (processing baseline < 04.00)", "reflectance")
    if prov == "planetary_computer":
        b = baseline(item)
        try:
            harmonise = float(b) >= 4.0
        except ValueError:
            harmonise = str(props.get("datetime", "")) >= "2022-01-25"
        if harmonise:
            how = f"(DN - 1000) x 0.0001 (processing baseline {b or '>= 04.00'})"
            return Rule(0.0001, -0.1, how, "reflectance")
        return Rule(0.0001, 0.0, f"DN x 0.0001 (processing baseline {b})", "reflectance")
    if meta:
        return Rule(meta[0], meta[1], "STAC raster scale/offset", "reflectance")
    return Rule(0.0001, 0.0, "DN x 0.0001 (assumed; no scale/offset published)", "reflectance",
                known=False)  # fmt: skip


def _landsat_rule(key: str, meta: tuple[float, float] | None) -> Rule:
    low = key.lower()
    if low.startswith(("lwir", "st_b")) or low == "lwir11":
        expected, kind, what = (0.00341802, 149.0), "temperature", "surface temperature (K)"
    elif _REFLECTANCE_KEYS.match(low) or low.startswith("sr_b"):
        expected, kind, what = (2.75e-05, -0.2), "reflectance", "surface reflectance"
    else:  # atmospheric/auxiliary layers (atran, cdist, drad, ...) have their own factors
        if meta:
            return Rule(meta[0], meta[1], "STAC raster scale/offset")
        return Rule(1.0, 0.0, "as stored (no scale/offset published)", known=False)
    note = None
    if meta and not (
        math.isclose(meta[0], expected[0], rel_tol=1e-6)
        and math.isclose(meta[1], expected[1], rel_tol=1e-6)
    ):
        note = f"catalogue scale/offset {meta} differ from USGS Collection 2 {expected}"
    return Rule(expected[0], expected[1], f"USGS Collection 2 Level-2 {what}", kind, note=note)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------------------
# Search
# ----------------------------------------------------------------------------------------


@dataclass
class ItemSummary:
    """One search result."""

    id: str
    collection: str
    datetime: str
    platform: str
    tile: str
    crs: str | None
    cloud_cover: float | None
    aoi_coverage: float
    processing: str


@dataclass
class DateGroup:
    """Items acquired on one date."""

    date: str
    items: list[str]
    crs: list[str]
    aoi_coverage: float
    max_cloud_cover: float | None


@dataclass
class AssetInfo:
    """An asset key present in the results."""

    key: str
    common_name: str | None
    resolution: float | None
    type: str
    values: str


@dataclass
class SearchResult:
    """Items found (de-duplicated) and how they cover the AOI."""

    catalog: str
    collections: list[str]
    matched: int | None
    fetched: int
    unique: int
    duplicates_removed: list[dict[str, str]]
    items: list[ItemSummary]
    dates: list[DateGroup]
    assets: list[AssetInfo]
    offset: int
    more: bool


def search(
    url: str,
    collections: list[str],
    aoi: Any,
    *,
    datetime: str | None,
    max_cloud: float | None,
    max_items: int,
    limit: int,
    offset: int,
) -> ToolResult[SearchResult]:
    """Search a STAC API, page to the end, de-duplicate, measure AOI coverage.

    ``aoi`` is a QgsGeometry in EPSG:4326.
    """
    result: ToolResult[SearchResult] = ToolResult()
    rect = aoi.boundingBox()
    body: dict[str, Any] = {
        "collections": collections,
        "bbox": [rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum()],
        "limit": PAGE,
    }
    if datetime:
        body["datetime"] = parse_datetime(datetime)
    if max_cloud is not None:
        body["query"] = {"eo:cloud_cover": {"lte": max_cloud}}
    items, matched, stopped = _page_all(url, body, max_items)
    if stopped:
        result.warn(
            "results_truncated",
            f"Stopped after {len(items)} items (max_items)"
            f"{f' of {matched}' if matched else ''}; narrow the dates, area or cloud limit.",
            Severity.WARNING,
        )
        result.complete = False
    elif matched is not None and len(items) < matched:
        result.warn(
            "search_incomplete",
            f"The catalogue reports {matched} matches but paging ended after {len(items)}.",
            Severity.CRITICAL,
        )
        result.complete = False
    if matched is None:
        result.warn(
            "total_unknown",
            "The catalogue does not report a total; all pages were followed to the end.",
            Severity.INFO,
        )
    for it in items:
        _ITEMS[(url, it["id"])] = it
    kept, dropped = dedupe(items)
    if dropped:
        result.warn(
            "duplicates_removed",
            f"{len(dropped)} items were other processings of an acquisition already listed "
            "(e.g. a reprocessing); the latest processing was kept so mosaics do not mix them.",
            Severity.INFO,
        )
    summaries = sorted((_summary(it, aoi) for it in kept), key=lambda s: (s.datetime, s.tile),
                       reverse=True)  # fmt: skip
    if summaries and summaries[0].cloud_cover is not None:
        result.warn(
            "scene_cloud_cover",
            "cloud_cover is for the whole scene, not your area; stac.load with cloud_mask=true "
            "measures cloud over the AOI.",
            Severity.INFO,
        )
    result.data = SearchResult(
        catalog=url,
        collections=collections,
        matched=matched,
        fetched=len(items),
        unique=len(kept),
        duplicates_removed=dropped[:50],
        items=summaries[offset : offset + limit],
        dates=_dates(kept, summaries, aoi),
        assets=_assets(url, kept),
        offset=offset,
        more=offset + limit < len(summaries),
    )
    return result


def _page_all(
    url: str, body: dict[str, Any], max_items: int
) -> tuple[list[dict[str, Any]], int | None, bool]:
    """Every page of a search: (items, numberMatched or None, stopped at max_items)."""
    items: list[dict[str, Any]] = []
    matched: int | None = None
    page = _post(url + "/search", body)
    while True:
        if matched is None:
            m = page.get("numberMatched")
            if m is None:
                m = (page.get("context") or {}).get("matched")
            matched = int(m) if isinstance(m, int) else None
        items.extend(page.get("features", []))
        nxt = next((ln for ln in page.get("links", []) if ln.get("rel") == "next"), None)
        if nxt is None or not page.get("features"):
            return items, matched, False
        if len(items) >= max_items:
            return items[:max_items], matched, True
        if str(nxt.get("method", "GET")).upper() == "POST":
            nbody = {**body, **nxt.get("body", {})} if nxt.get("merge") else nxt.get("body", body)
            page = _post(nxt["href"], nbody)
        else:
            page = _get_json(nxt["href"])


def parse_datetime(value: str) -> str:
    """'YYYY-MM-DD/YYYY-MM-DD' (whole days, UTC) or an RFC 3339 interval -> RFC 3339."""
    day = re.compile(r"\d{4}-\d{2}-\d{2}")

    def edge(v: str, end: bool) -> str:
        v = v.strip()
        if v in ("", ".."):
            return ".."
        if day.fullmatch(v):
            return f"{v}T23:59:59Z" if end else f"{v}T00:00:00Z"
        return v

    parts = value.split("/")
    if len(parts) == 1:
        return (
            f"{edge(parts[0], False)}/{edge(parts[0], True)}"
            if day.fullmatch(parts[0])
            else parts[0]
        )
    if len(parts) != 2:
        raise ToolError(f"datetime '{value}' is not a date or an interval 'start/end'.",
                        code="invalid_arguments")  # fmt: skip
    return f"{edge(parts[0], False)}/{edge(parts[1], True)}"


def _geometry(item: dict[str, Any]) -> Any:
    from qgis.core import QgsGeometry, QgsJsonUtils, QgsRectangle

    g = item.get("geometry")
    if g:
        geom = QgsJsonUtils.geometryFromGeoJson(json.dumps(g))
        if not geom.isNull():
            return geom.makeValid() if not geom.isGeosValid() else geom
    bb = item.get("bbox") or [0, 0, 0, 0]
    return QgsGeometry.fromRect(QgsRectangle(bb[0], bb[1], bb[2], bb[3]))


def _area(geom: Any) -> float:
    from qgis.core import QgsCoordinateReferenceSystem, QgsDistanceArea, QgsProject

    da = QgsDistanceArea()
    da.setSourceCrs(QgsCoordinateReferenceSystem("EPSG:4326"),
                    QgsProject.instance().transformContext())  # fmt: skip
    da.setEllipsoid("WGS84")
    return float(da.measureArea(geom))


def aoi_coverage(geom: Any, aoi: Any) -> float:
    """Share of the AOI's ellipsoidal area inside geom (both EPSG:4326)."""
    total = _area(aoi)
    if total <= 0:
        return 0.0
    return round(min(1.0, _area(geom.intersection(aoi)) / total), 4)


def _summary(it: dict[str, Any], aoi: Any) -> ItemSummary:
    p = it.get("properties", {})
    cc = p.get("eo:cloud_cover")
    return ItemSummary(
        id=it["id"],
        collection=str(it.get("collection", "")),
        datetime=str(p.get("datetime", "")),
        platform=str(p.get("platform", "")),
        tile=item_tile(it),
        crs=item_crs(it),
        cloud_cover=round(float(cc), 2) if cc is not None else None,
        aoi_coverage=aoi_coverage(_geometry(it), aoi),
        processing=baseline(it) or _processed_at(it),
    )


def _dates(items: list[dict[str, Any]], summaries: list[ItemSummary], aoi: Any) -> list[DateGroup]:
    by_date: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        by_date.setdefault(str(it["properties"].get("datetime", ""))[:10], []).append(it)
    cloud = {s.id: s.cloud_cover for s in summaries}
    groups = []
    for date, its in sorted(by_date.items(), reverse=True):
        union = _geometry(its[0])
        for it in its[1:]:
            union = union.combine(_geometry(it))
        ccs = [c for c in (cloud.get(i["id"]) for i in its) if c is not None]
        groups.append(
            DateGroup(
                date=date,
                items=[i["id"] for i in its],
                crs=sorted({c for c in (item_crs(i) for i in its) if c}),
                aoi_coverage=aoi_coverage(union, aoi),
                max_cloud_cover=max(ccs) if ccs else None,
            )
        )
    return groups


def _assets(url: str, items: list[dict[str, Any]]) -> list[AssetInfo]:
    if not items:
        return []
    first = items[0]
    out = []
    for key, a in first.get("assets", {}).items():
        roles = a.get("roles") or []
        if "data" not in roles and not a.get("raster:bands") and not a.get("bands"):
            continue
        if not str(a.get("type", "")).startswith("image/"):
            continue
        out.append(AssetInfo(key=key, common_name=_common_name(a), resolution=_resolution(a),
                             type=str(a.get("type", "")),
                             values=value_rule(url, first, key, a).how))  # fmt: skip
    return out


def _common_name(a: dict[str, Any]) -> str | None:
    for b in a.get("eo:bands") or a.get("bands") or []:
        name = b.get("common_name") or b.get("eo:common_name")
        if name:
            return str(name)
    return None


def _resolution(a: dict[str, Any]) -> float | None:
    """The asset's stated resolution (gsd first: the sensor's, not always the pixel size)."""
    if a.get("gsd"):
        return float(a["gsd"])
    rb = a.get("raster:bands") or []
    if rb and isinstance(rb[0], dict) and rb[0].get("spatial_resolution"):
        return float(rb[0]["spatial_resolution"])
    t = a.get("proj:transform")
    return abs(float(t[0])) if t else None


# ----------------------------------------------------------------------------------------
# Load
# ----------------------------------------------------------------------------------------


@dataclass
class LoadedBand:
    """One band of a loaded raster."""

    name: str
    asset: str
    values: str
    scale: float
    offset: float
    native_resolution: float | None
    resampling: str
    kind: str = "other"
    min: float | None = None
    mean: float | None = None
    max: float | None = None


@dataclass
class LoadResult:
    """Bands of one or more items, mosaicked on one grid with physical values."""

    path: str
    items: list[str]
    dates: list[str]
    crs: str
    resolution: float
    width: int
    height: int
    bands: list[LoadedBand]
    nodata: float
    aoi_valid: float
    cloud_percent: float | None = None
    layer: str | None = None


@dataclass
class _Grid:
    crs: Any
    authid: str
    x0: float
    y0: float
    x1: float
    y1: float
    res: float
    width: int
    height: int

    def warp_options(self) -> dict[str, Any]:
        return {
            "outputBounds": (self.x0, self.y0, self.x1, self.y1),
            "xRes": self.res,
            "yRes": self.res,
            "dstSRS": self.crs.toWkt(),
            "format": "GTiff",
            "multithread": True,
            # Never read overviews: their resampling is unknown, so coarse grids average
            # (or sample) the real pixels instead.
            "options": ["-ovr", "NONE"],
        }


def get_items(url: str, ids: list[str], collection: str | None) -> list[dict[str, Any]]:
    """Items by id (from the last search on this catalogue, else fetched)."""
    found: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for i in ids:
        it = _ITEMS.get((url, i))
        if it:
            found[i] = it
        else:
            missing.append(i)
    if missing:
        body: dict[str, Any] = {"ids": missing, "limit": len(missing)}
        if collection:
            body["collections"] = [collection]
        got = {f["id"]: f for f in _post(url + "/search", body).get("features", [])}
        lost = [i for i in missing if i not in got]
        if lost:
            raise ToolError(f"Items not found: {', '.join(lost[:10])}", code="not_found",
                            hint="Use ids from stac.search on the same catalog.")  # fmt: skip
        for i in missing:
            _ITEMS[(url, i)] = found[i] = got[i]
    return [found[i] for i in ids]


def pick_asset(item: dict[str, Any], band: str) -> tuple[str, dict[str, Any]]:
    """An asset by key or by common name (finest resolution first)."""
    assets = item.get("assets", {})
    if band in assets:
        return band, assets[band]
    low = band.lower()
    for k, a in assets.items():
        if k.lower() == low:
            return k, a
    named = [(k, a) for k, a in assets.items() if (_common_name(a) or "").lower() == low]
    if named:
        named.sort(key=lambda ka: _resolution(ka[1]) or 1e9)
        return named[0]
    raise ToolError(
        f"Item {item['id']} has no band '{band}'.",
        code="not_found",
        hint="Assets: "
        + ", ".join(k for k, a in assets.items() if str(a.get("type", "")).startswith("image/")),
    )


def _mask_asset(item: dict[str, Any]) -> tuple[str, str] | None:
    """(asset key, 'scl' | 'qa') of the item's cloud mask."""
    for k in item.get("assets", {}):
        if k.lower() == "scl" or k.lower().startswith("scl_"):
            return k, "scl"
    if "qa_pixel" in item.get("assets", {}):
        return "qa_pixel", "qa"
    return None


# Open-data S3 buckets that anyone can read over HTTPS, with their regions. Catalogues list
# their assets as s3:// links, which would otherwise look as if they needed credentials.
PUBLIC_S3_BUCKETS = {
    "copernicus-dem-30m": "eu-central-1",
    "copernicus-dem-90m": "eu-central-1",
    "sentinel-cogs": "us-west-2",
}


def gdal_path(url: str, item: dict[str, Any], href: str) -> str:
    """The GDAL path of an asset href: signed (Planetary Computer), /vsis3/ or /vsicurl/."""
    import os

    if href.startswith("s3://"):
        if not os.environ.get("AWS_ACCESS_KEY_ID") and not os.environ.get("AWS_PROFILE"):
            bucket, _, key = href[len("s3://") :].partition("/")
            if bucket in PUBLIC_S3_BUCKETS:
                region = PUBLIC_S3_BUCKETS[bucket]
                return f"/vsicurl/https://{bucket}.s3.{region}.amazonaws.com/{key}"
            raise ToolError(
                f"Item {item['id']} serves its data from the S3 bucket '{bucket}', which needs "
                "credentials (requester-pays or private).",
                code="credentials_required",
                hint="For Landsat use catalog='planetary_computer' (public). Otherwise set "
                "AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY before starting QGIS; for Copernicus "
                "Data Space also AWS_S3_ENDPOINT=eodata.dataspace.copernicus.eu and "
                "AWS_VIRTUAL_HOSTING=FALSE.",
            )
        return "/vsis3/" + href[len("s3://") :]
    if provider(url) == "planetary_computer" and ".blob.core.windows.net/" in href:
        token = _pc_token(str(item.get("collection", "")))
        return "/vsicurl/" + href + ("&" if "?" in href else "?") + token
    return "/vsicurl/" + href


def _pc_token(collection: str) -> str:
    cached = _TOKENS.get(collection)
    if cached and cached[1] - time.time() > 300:
        return cached[0]
    data = _get_json(f"https://planetarycomputer.microsoft.com/api/sas/v1/token/{collection}")
    try:
        from datetime import datetime as _dt

        exp = _dt.fromisoformat(str(data.get("msft:expiry", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        exp = time.time() + 600
    _TOKENS[collection] = (str(data["token"]), exp)
    return str(data["token"])


def load(
    url: str,
    items: list[dict[str, Any]],
    bands: list[str],
    out: str,
    aoi: Any,
    *,
    resolution: float | None,
    crs: str | None,
    resampling: Resampling,
    cloud_mask: bool,
    values: Literal["physical", "raw"],
) -> ToolResult[LoadResult]:
    """Warp the bands of items onto one grid over the AOI (EPSG:4326 geometry)."""
    import numpy as np

    result: ToolResult[LoadResult] = ToolResult()
    items, dropped = dedupe(items)
    if dropped:
        result.warn("duplicates_removed", f"{len(dropped)} duplicate processings were left out "
                    "of the mosaic.", Severity.INFO, dropped=dropped)  # fmt: skip
    dates = sorted({str(i["properties"].get("datetime", ""))[:10] for i in items})
    if len(dates) > 1:
        result.warn(
            "mixed_dates",
            f"The mosaic combines {len(dates)} dates ({', '.join(dates)}); each pixel comes from "
            "the first item in the order given that has (cloud-free) data there.",
            Severity.WARNING,
        )
    with _gdal_env(), tempfile.TemporaryDirectory(prefix="mcp-for-qgis-stac-") as tmp:
        grid = _grid(url, items, bands, aoi, resolution=resolution, crs=crs)
        masks, cloud = _cloud_masks(url, items, grid, tmp, result) if cloud_mask else ({}, {})
        stack, infos = [], []
        for band in bands:
            a, info = _band(
                url, items, band, grid, tmp=tmp, resampling=resampling, values=values,
                masks=masks, result=result,
            )  # fmt: skip
            stack.append(a)
            infos.append(info)
    observed: Any = np.zeros((grid.height, grid.width), bool)
    for a in stack:
        observed |= np.isfinite(a)
    cloud_pct = None
    if masks:
        seen = np.zeros_like(observed)
        clear = np.zeros_like(observed)
        least: Any = np.full(observed.shape, np.inf)  # cloud share of the clearest item
        for i, m in masks.items():
            seen |= m >= 0
            clear |= m == 0
            least = np.where(m >= 0, np.minimum(least, cloud[i]), least)
        if seen.any():
            cloud_pct = round(100.0 * float(least[seen].mean()), 2)
            masked = round(100.0 * float((seen & ~clear).sum() / seen.sum()), 2)
            text = (f"{cloud_pct} % of the observed AOI was cloud, shadow or defective in every "
                    "item and is nodata.")  # fmt: skip
            if any(((f > 0) & (f < 1)).any() for f in cloud.values()):
                text = (
                    f"{cloud_pct} % of the observed AOI was cloud, shadow or defective in every "
                    f"item. The cells are coarser than the cloud mask: those more than "
                    f"{100 * CLOUD_FRACTION_MAX:g} % cloud are nodata ({masked} % of the cells); "
                    f"the others can hold up to {100 * CLOUD_FRACTION_MAX:g} % cloud."
                )
            result.warn("cloud_masked", text, Severity.INFO, cloud_percent=cloud_pct,
                        masked_percent=masked)  # fmt: skip
    inside = _aoi_mask(aoi, grid)
    aoi_valid = float(observed[inside].mean()) if inside.any() else 0.0
    if aoi_valid < 0.99:
        result.warn("partial_coverage", f"{100 * aoi_valid:.1f} % of the AOI has data (the rest "
                    "is outside the items, nodata or masked).", Severity.WARNING)  # fmt: skip
    for info, a in zip(infos, stack, strict=True):
        v = a[np.isfinite(a)]
        if v.size:
            info.min, info.mean, info.max = (
                round(float(x), 6) for x in (v.min(), v.mean(), v.max())
            )
            if values == "physical" and info.kind == "reflectance":
                _plausible(info, v, result)
    nodata = -9999.0
    _write(out, stack, infos, grid, nodata)
    result.data = LoadResult(
        path=out, items=[i["id"] for i in items], dates=dates, crs=grid.authid, resolution=grid.res,
        width=grid.width, height=grid.height, bands=infos, nodata=nodata,
        aoi_valid=round(aoi_valid, 4), cloud_percent=cloud_pct,
    )  # fmt: skip
    return result


def _gdal_env() -> Any:
    """GDAL settings for remote COG reads, restored afterwards."""
    import contextlib

    from osgeo import gdal

    opts = {
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff,.TIF,.jp2,.JP2",
        "GDAL_HTTP_MAX_RETRY": "4",
        "GDAL_HTTP_RETRY_DELAY": "2",
        "VSI_CACHE": "TRUE",
    }

    @contextlib.contextmanager
    def env() -> Any:
        old = {k: gdal.GetConfigOption(k) for k in opts}
        for k, v in opts.items():
            gdal.SetConfigOption(k, v)
        try:
            yield
        finally:
            for k, v in old.items():
                gdal.SetConfigOption(k, v)

    return env()


def _grid(
    url: str,
    items: list[dict[str, Any]],
    bands: list[str],
    aoi: Any,
    *,
    resolution: float | None,
    crs: str | None,
) -> _Grid:
    """The output grid: one CRS, snapped to the items' own pixel grid when it matches."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject

    authid = _target_crs(items, crs, aoi)
    target = QgsCoordinateReferenceSystem(authid)
    if target.isGeographic() and resolution is None:
        raise ToolError(f"{authid} is geographic; give resolution in degrees.",
                        code="invalid_arguments")  # fmt: skip
    if resolution is not None and resolution <= 0:
        raise ToolError("resolution must be positive.", code="invalid_arguments")
    natives: list[float] = []
    if resolution is None or not target.isGeographic():
        src_crs = QgsCoordinateReferenceSystem(item_crs(items[0]) or authid)
        if src_crs.mapUnits() == target.mapUnits():
            natives = [_pixel_size(url, items[0], pick_asset(items[0], b)[1]) for b in bands]
    res = resolution or (min(natives) if natives else None)
    if not res:
        raise ToolError(f"Give resolution in {authid} units (the items' pixels are in other "
                        "units).", code="invalid_arguments")  # fmt: skip
    rect = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:4326"), target, QgsProject.instance()
    ).transformBoundingBox(aoi.boundingBox())
    ox, oy = 0.0, 0.0
    ref = next((i for i in items if item_crs(i) == authid), None)
    if ref is not None:
        t = pick_asset(ref, bands[0])[1].get("proj:transform") or ref["properties"].get(
            "proj:transform"
        )
        if t and len(t) >= 6:
            ox, oy = float(t[2]), float(t[5])
    x0 = ox + math.floor((rect.xMinimum() - ox) / res + 1e-9) * res
    x1 = ox + math.ceil((rect.xMaximum() - ox) / res - 1e-9) * res
    y0 = oy + math.floor((rect.yMinimum() - oy) / res + 1e-9) * res
    y1 = oy + math.ceil((rect.yMaximum() - oy) / res - 1e-9) * res
    width, height = round((x1 - x0) / res), round((y1 - y0) / res)
    if width * height > MAX_PIXELS:
        raise ToolError(f"The AOI is {width} x {height} pixels at {res:g} (limit {MAX_PIXELS:,} "
                        "per band).", code="too_large",
                        hint="Use a smaller AOI or a coarser resolution.")  # fmt: skip
    if natives and not target.isGeographic():
        src = width * height * (res / min(natives)) ** 2 * len(items)
        if src > MAX_SOURCE_PIXELS:
            raise ToolError(
                f"Averaging {res:g} m cells from {min(natives):g} m pixels over this AOI reads "
                f"about {src / 1e6:.0f} million source pixels per band (limit "
                f"{MAX_SOURCE_PIXELS / 1e6:.0f} million).",
                code="too_large",
                hint="Use a smaller AOI, or a coarser product (e.g. a monthly composite).",
            )
    return _Grid(target, authid, x0, y0, x1, y1, res, width, height)


def _pixel_size(url: str, item: dict[str, Any], asset: dict[str, Any]) -> float:
    """The asset's real pixel size: its own proj:transform, else the file's geotransform.

    Not gsd: Landsat thermal states 100 m (the sensor) but is delivered on a 30 m grid.
    """
    from osgeo import gdal

    t = asset.get("proj:transform")
    if t and len(t) >= 6 and t[0]:
        return abs(float(t[0]))
    gdal.UseExceptions()
    try:
        ds = gdal.Open(gdal_path(url, item, asset["href"]))
    except RuntimeError as e:
        raise ToolError(f"Could not open {asset['href'].split('?')[0]}: {e}",
                        code="read_failed") from e  # fmt: skip
    return abs(float(ds.GetGeoTransform()[1]))


def _target_crs(items: list[dict[str, Any]], crs: str | None, aoi: Any) -> str:
    """The given CRS, else the item CRS covering most of the AOI."""
    from qgis.core import QgsCoordinateReferenceSystem

    if crs:
        if not QgsCoordinateReferenceSystem(crs).isValid():
            raise ToolError(f"Unknown CRS '{crs}'.", code="invalid_arguments")
        return crs
    weight: dict[str, float] = {}
    for it in items:
        c = item_crs(it)
        if c:
            weight[c] = weight.get(c, 0.0) + aoi_coverage(_geometry(it), aoi)
    if not weight:
        raise ToolError("The items do not state their CRS; pass crs.", code="invalid_arguments")
    return max(weight, key=lambda c: weight[c])


def _open(src: str) -> Any:
    """Open an asset with GDAL; a failure names the asset without its signature."""
    from osgeo import gdal

    gdal.UseExceptions()
    try:
        # GDAL releases Python's lock while it reads: in QGIS Desktop a remote file is opened
        # and warped on a plain thread while the call waits in an event loop. The dataset
        # is used by one thread at a time.
        return waiting.in_thread("the scene download", lambda: gdal.Open(src))
    except RuntimeError as e:
        from mcp_for_qgis_host.describe import redact

        raise ToolError(
            f"Could not read {redact(src.split('?', maxsplit=1)[0])}: {e}",
            code="read_failed",
            hint="The asset may have moved, or a signed URL expired; search again.",
        ) from e


def _warp(
    src: Any, dst: str, grid: _Grid, alg: str, nodata: float | None, *, what: str = "", **opts: Any
) -> Any:
    """Warp a one-band asset (path or dataset) onto the grid: (float64 array, validity).

    Validity comes from the warp itself (an alpha band): a cell is valid only where a source
    pixel that is not nodata (``nodata`` if given, else the file's own value or mask) was
    written. So fill pixels and cells outside the file are invalid whatever the catalogue
    publishes.
    """
    import numpy as np
    from osgeo import gdal

    ds = _open(src) if isinstance(src, str) else src
    count = sum(
        ds.GetRasterBand(i).GetColorInterpretation() != gdal.GCI_AlphaBand
        for i in range(1, ds.RasterCount + 1)
    )
    if count != 1:
        raise ToolError(
            f"{what or 'The asset'} has {count} bands (e.g. an RGB picture); stac.load reads "
            "one-band assets.",
            code="invalid_arguments",
            hint="Load the single bands instead, e.g. red, green and blue.",
        )
    stop: list[bool] = []  # set when the wait is cancelled: GDAL then ends the warp
    try:
        out = waiting.in_thread(
            "the scene download",
            lambda: gdal.Warp(dst, ds, resampleAlg=alg, srcNodata=nodata, dstAlpha=True,
                              callback=lambda *_: 0 if stop else 1,
                              **{**grid.warp_options(), **opts}),
            cancel=lambda: stop.append(True),
        )  # fmt: skip
    except RuntimeError as e:
        from mcp_for_qgis_host.describe import redact

        name = src if isinstance(src, str) else ds.GetDescription()
        raise ToolError(
            f"Could not read {redact(name.split('?', maxsplit=1)[0])}: {e}",
            code="read_failed",
            hint="The asset may have moved, or a signed URL expired; search again.",
        ) from e
    a = out.GetRasterBand(1).ReadAsArray().astype(np.float64)
    valid = (out.GetRasterBand(out.RasterCount).ReadAsArray() > 0) & np.isfinite(a)
    return a, valid


def _source_nodata(item: dict[str, Any], asset: dict[str, Any], rule: Rule) -> float | None:
    """The nodata value to read an asset with; ``None`` leaves it to the file's own.

    Sentinel-2 and Landsat fill reflectance and temperature with 0. Planetary Computer does
    not publish that, so without it a file that lacks the tag would give fill as data.
    """
    nd = asset_nodata(asset)
    coll = str(item.get("collection", "")).lower()
    known = coll.startswith("sentinel-2") or "landsat" in coll
    if nd is None and known and rule.kind in ("reflectance", "temperature"):
        return 0.0
    return nd


def _bad_classes(m: Any, kind: str) -> Any:
    """True where mask values (SCL classes or QA_PIXEL bits) are cloud, shadow or defective."""
    import numpy as np

    isin: Any = np.isin  # typed in some numpy builds, untyped in others
    if kind == "scl":
        return isin(m, sorted(SCL_CLOUD))
    return (m.astype(np.uint32) & sum(1 << b for b in QA_CLOUD_BITS)) != 0


def _cloud_masks(
    url: str, items: list[dict[str, Any]], grid: _Grid, tmp: str, result: ToolResult[Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Per item: the mask and the cloud share of each cell.

    The mask is int8: -1 not observed, 0 clear, 1 cloud/shadow/defective. The share (0-1) is
    0 or 1 unless the grid is coarser than the mask asset: then it is the share of the cell's
    observed mask pixels that are bad (sampling one pixel per cell would miss the rest), and
    the cell is masked above ``CLOUD_FRACTION_MAX``.
    """
    import numpy as np

    masks: dict[str, Any] = {}
    shares: dict[str, Any] = {}
    for n, it in enumerate(items):
        found = _mask_asset(it)
        if found is None:
            result.warn("no_cloud_mask", f"{it['id']} has no SCL or QA_PIXEL asset; its pixels "
                        "were not cloud-masked.", Severity.WARNING)  # fmt: skip
            continue
        key, kind = found
        asset = it["assets"][key]
        nd = asset_nodata(asset)
        if nd is None:
            nd = 0.0 if kind == "scl" else 1.0
        src = _open(gdal_path(url, it, asset["href"]))
        gt = src.GetGeoTransform()
        coarser = grid.res > abs(gt[1]) * 1.5 and gt[2] == 0 and gt[4] == 0
        if coarser:
            share, valid = _cloud_share(src, grid, kind, nd, str(Path(tmp) / f"mask{n}"))
            bad = share > CLOUD_FRACTION_MAX
        else:
            m, valid = _warp(src, str(Path(tmp) / f"mask{n}.tif"), grid, "near", nd)
            bad = _bad_classes(m, kind)
            share = bad.astype(np.float32)
        masks[it["id"]] = np.where(valid, bad.astype(np.int8), np.int8(-1)).astype(np.int8)
        shares[it["id"]] = np.where(valid, share, np.nan)
    return masks, shares


def _cloud_share(src: Any, grid: _Grid, kind: str, nodata: float, stem: str) -> tuple[Any, Any]:
    """Share (0-1) of each grid cell's observed mask pixels that are bad, and where observed.

    The part of the mask under the grid is classified pixel by pixel (0 clear, 100 bad, 255
    not observed) in its own grid, then averaged onto the output grid.
    """
    import numpy as np
    from osgeo import gdal, osr

    gt = src.GetGeoTransform()
    target, native = osr.SpatialReference(), osr.SpatialReference()
    target.ImportFromWkt(grid.crs.toWkt())
    native.ImportFromWkt(src.GetProjection())
    for srs in (target, native):
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    to_native = osr.CoordinateTransformation(target, native)
    xs = [grid.x0 + k * (grid.x1 - grid.x0) / 20 for k in range(21)]
    ys = [grid.y0 + k * (grid.y1 - grid.y0) / 20 for k in range(21)]
    ring = [(x, y) for x in xs for y in (grid.y0, grid.y1)]
    ring += [(x, y) for y in ys for x in (grid.x0, grid.x1)]
    pts = np.array([p[:2] for p in to_native.TransformPoints(ring)])
    pts = pts[np.isfinite(pts).all(axis=1)]
    cols = (pts[:, 0] - gt[0]) / gt[1]
    rows = (pts[:, 1] - gt[3]) / gt[5]
    # one pixel of margin: the grid's edges are straight only in its own CRS
    c0 = max(0, math.floor(cols.min()) - 1) if pts.size else 0
    c1 = min(src.RasterXSize, math.ceil(cols.max()) + 1) if pts.size else 0
    r0 = max(0, math.floor(rows.min()) - 1) if pts.size else 0
    r1 = min(src.RasterYSize, math.ceil(rows.max()) + 1) if pts.size else 0
    if c1 <= c0 or r1 <= r0:
        nothing: Any = np.zeros((grid.height, grid.width), np.float32)
        return nothing, nothing.astype(bool)
    classed = gdal.GetDriverByName("GTiff").Create(
        stem + "_classes.tif", c1 - c0, r1 - r0, 1, gdal.GDT_Byte,
        ["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"],
    )  # fmt: skip
    classed.SetGeoTransform([gt[0] + c0 * gt[1], gt[1], 0, gt[3] + r0 * gt[5], 0, gt[5]])
    classed.SetProjection(src.GetProjection())
    band = src.GetRasterBand(1)
    step = max(1, 4_000_000 // (c1 - c0))  # rows per read: about 4 million pixels
    try:
        for r in range(r0, r1, step):
            n = min(step, r1 - r)
            m = band.ReadAsArray(c0, r, c1 - c0, n)
            out = np.where(_bad_classes(m, kind), 100, 0).astype(np.uint8)
            out[m == nodata] = 255
            classed.GetRasterBand(1).WriteArray(out, 0, r - r0)
    except RuntimeError as e:
        from mcp_for_qgis_host.describe import redact

        raise ToolError(
            f"Could not read {redact(src.GetDescription().split('?', maxsplit=1)[0])}: {e}",
            code="read_failed",
            hint="The asset may have moved, or a signed URL expired; search again.",
        ) from e
    classed.FlushCache()
    share, valid = _warp(classed, stem + ".tif", grid, "average", 255.0,
                         outputType=gdal.GDT_Float32)  # fmt: skip
    return (share / 100.0).astype(np.float32), valid


def _band(
    url: str,
    items: list[dict[str, Any]],
    band: str,
    grid: _Grid,
    *,
    tmp: str,
    resampling: Resampling,
    values: Literal["physical", "raw"],
    masks: dict[str, Any],
    result: ToolResult[Any],
) -> tuple[Any, LoadedBand]:
    """Mosaic one band of all items onto the grid: first valid, cloud-free pixel wins."""
    import numpy as np

    mosaic: Any = np.full((grid.height, grid.width), np.nan, np.float32)
    first: tuple[str, Rule] | None = None
    rules: dict[str, Rule] = {}
    native: float | None = None
    alg_used = ""
    for n, it in enumerate(items):
        key, asset = pick_asset(it, band)
        rule = value_rule(url, it, key, asset)
        first = first or (key, rule)
        rules[it["id"]] = rule
        px = _pixel_size(url, it, asset)
        native = native or px
        alg = _algorithm(resampling, rule, px, grid.res)
        alg_used = alg_used or alg
        a, valid = _warp(gdal_path(url, it, asset["href"]), str(Path(tmp) / f"{band}_{n}.tif"),
                         grid, alg, _source_nodata(it, asset, rule),
                         what=f"Asset '{key}' of {it['id']}")  # fmt: skip
        if it["id"] in masks:
            valid &= masks[it["id"]] == 0
        if values == "physical" and rule.kind != "classes":
            a = a * rule.scale + rule.offset
            if rule.note:
                result.warn("metadata_overridden", f"{it['id']} {key}: {rule.note}.",
                            Severity.WARNING)  # fmt: skip
            if not rule.known:
                result.warn("scale_unknown", f"{band} of {it['id']}: {rule.how}.", Severity.WARNING)
        take = np.isnan(mosaic) & valid
        mosaic[take] = a[take]
    assert first is not None
    key, rule = first
    info = LoadedBand(
        name=band,
        asset=key,
        values=rule.how if values == "physical" else "as stored",
        scale=rule.scale if values == "physical" and rule.kind != "classes" else 1.0,
        offset=rule.offset if values == "physical" and rule.kind != "classes" else 0.0,
        native_resolution=native,
        resampling=alg_used,
        kind=rule.kind,
    )
    _mixed_rules(info, rules, values, result)
    if native and not math.isclose(native, grid.res, rel_tol=1e-6):
        result.warn("resampled", f"{band}: native {native:g} -> {grid.res:g} ({alg_used}).",
                    Severity.INFO)  # fmt: skip
    stated = _resolution(pick_asset(items[0], band)[1])
    if native and stated and stated > native * 1.5:
        result.warn("sensor_resolution", f"{band}: the sensor resolves about {stated:g} although "
                    f"pixels are {native:g}; detail finer than {stated:g} is not real.",
                    Severity.INFO)  # fmt: skip
    return mosaic, info


def _mixed_rules(
    info: LoadedBand, rules: dict[str, Rule], values: str, result: ToolResult[Any]
) -> None:
    """Say so when the items of a mosaic use different DN -> physical rules.

    ``scale`` and ``offset`` of the band are the first item's; they do not describe the rest.
    """
    distinct = {(r.scale, r.offset) for r in rules.values() if r.kind != "classes"}
    if len(distinct) < 2:
        return
    per_item = {
        i: {"scale": r.scale, "offset": r.offset, "values": r.how} for i, r in rules.items()
    }
    listed = "; ".join(f"{i}: {r.how}" for i, r in rules.items())
    if values == "physical":
        info.values = f"per item ({listed})"
        result.warn(
            "mixed_value_rules",
            f"{info.name}: the items use different scale/offset rules ({listed}). Each item was "
            "converted with its own rule, so the values agree; the band's scale and offset are "
            "the first item's only.",
            Severity.INFO,
            band=info.name,
            rules=per_item,
        )
    else:
        result.warn(
            "mixed_value_rules",
            f"{info.name}: the items store values with different scale/offset rules ({listed}), "
            "so the raw numbers of this mosaic are not comparable between items. Use "
            "values='physical', or load the items separately.",
            Severity.WARNING,
            band=info.name,
            rules=per_item,
        )


def _algorithm(resampling: Resampling, rule: Rule, native: float | None, res: float) -> str:
    """GDAL resampling: nearest for classes; 'auto' averages only when coarsening."""
    if rule.kind == "classes":
        return "mode" if native and res > native * 1.5 else "near"
    if resampling == "auto":
        return "average" if native and res > native * 1.5 else "near"
    return {"nearest": "near", "bilinear": "bilinear", "average": "average"}[resampling]


def _aoi_mask(aoi: Any, grid: _Grid) -> Any:
    """Pixels whose centre is inside the AOI polygon."""
    import numpy as np
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsGeometry,
        QgsPointXY,
        QgsProject,
    )

    geom = QgsGeometry(aoi)
    geom.transform(QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"), grid.crs,
                                          QgsProject.instance()))  # fmt: skip
    if geom.isEmpty():
        return np.zeros((grid.height, grid.width), bool)
    if abs(geom.area() - geom.boundingBox().area()) < 1e-6 * max(geom.area(), 1e-12):
        return np.ones((grid.height, grid.width), bool)
    engine = QgsGeometry.createGeometryEngine(geom.constGet())
    engine.prepareGeometry()
    step = max(1, max(grid.width, grid.height) // 400)
    rows = np.arange(0, grid.height, step)
    cols = np.arange(0, grid.width, step)
    small: Any = np.zeros((len(rows), len(cols)), bool)
    for i, r in enumerate(rows):
        y = grid.y1 - (r + 0.5) * grid.res
        for j, c in enumerate(cols):
            pt = QgsGeometry.fromPointXY(QgsPointXY(grid.x0 + (c + 0.5) * grid.res, y))
            small[i, j] = engine.contains(pt.constGet())
    return np.repeat(np.repeat(small, step, 0), step, 1)[: grid.height, : grid.width]


def _plausible(b: LoadedBand, v: Any, result: ToolResult[Any]) -> None:
    """Reflectance should be mostly within [0, 1]: catch a wrong scale or offset."""
    import numpy as np

    neg = float(np.mean(v < -0.02))
    high = float(np.mean(v > REFLECTANCE_MAX))
    if neg > NEGATIVE_CRITICAL or high > 0.01:
        what = (f"{100 * neg:.0f} % are below 0" if neg > NEGATIVE_CRITICAL
                else f"{100 * high:.1f} % are above {REFLECTANCE_MAX}")  # fmt: skip
        result.warn(
            "implausible_values",
            f"{b.name}: {what} (min {float(v.min()):.3f}, max {float(v.max()):.3f}); the "
            f"scale/offset ({b.values}) is probably wrong for this catalogue. Compare with "
            "values='raw'.",
            Severity.CRITICAL,
            band=b.name,
        )
        result.complete = False
    elif neg > NEGATIVE_WARNING:
        result.warn(
            "negative_reflectance",
            f"{b.name}: {100 * neg:.1f} % of pixels are below 0 (dark water or shadow can do "
            "this; many more would mean a wrong offset).",
            Severity.WARNING,
            band=b.name,
        )


def _write(out: str, stack: list[Any], infos: list[LoadedBand], grid: _Grid, nodata: float) -> None:
    import numpy as np
    from osgeo import gdal

    Path(out).parent.mkdir(parents=True, exist_ok=True)
    ds = gdal.GetDriverByName("GTiff").Create(
        out, grid.width, grid.height, len(stack), gdal.GDT_Float32,
        ["COMPRESS=DEFLATE", "PREDICTOR=3", "TILED=YES", "BIGTIFF=IF_SAFER"],
    )  # fmt: skip
    ds.SetGeoTransform([grid.x0, grid.res, 0, grid.y1, 0, -grid.res])
    ds.SetProjection(grid.crs.toWkt())
    for i, (a, info) in enumerate(zip(stack, infos, strict=True), start=1):
        band = ds.GetRasterBand(i)
        band.SetNoDataValue(nodata)
        band.SetDescription(info.name)
        band.WriteArray(np.where(np.isfinite(a), a, nodata).astype(np.float32))
    ds.FlushCache()
    ds = None
