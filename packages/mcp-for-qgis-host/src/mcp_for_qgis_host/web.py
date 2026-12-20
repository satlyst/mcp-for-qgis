# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Web layers: XYZ tiles, WMS/WMTS, WFS, OGC API Features, WCS, ArcGIS and vector tiles.

The stress benchmark's worst silent failure was a WFS layer that returned 11.5 % of its
features while looking complete. WFS and OGC API Features layers here are paged to the end
and compared with the server's own count.

WCS, ArcGIS MapServer/ImageServer and vector-tile layers are for looking at: QGIS asks WCS
servers to resample to the view, decodes ArcGIS replies into colours, and vector tiles are
simplified and clipped per zoom. Their results say so (``display_only``) and point to
``web.download_coverage`` for values (docs/research/web-services-research.md).
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Literal

from mcp_for_qgis_host import waiting
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

Service = Literal[
    "xyz", "wms", "wmts", "wfs", "arcgis_feature", "oapif", "wcs", "arcgis_map", "vector_tiles"
]

#: Tile presets: url, attribution, max zoom.
XYZ_PRESETS = {
    "osm": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", "© OpenStreetMap contributors", 19),
    "opentopomap": (
        "https://tile.opentopomap.org/{z}/{x}/{y}.png",
        "© OpenStreetMap contributors, SRTM | style © OpenTopoMap (CC-BY-SA)",
        17,
    ),
    "esri_imagery": (
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "Esri, Maxar, Earthstar Geographics, and the GIS User Community",
        19,
    ),
    "esri_topo": (
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}",
        "Esri, HERE, Garmin, USGS, NGA, EPA, USDA, NPS",
        19,
    ),
}
#: Most features fetched to check a WFS layer is complete.
WFS_CHECK_LIMIT = 200_000
#: Seconds spent counting an OGC API Features layer (some servers page 10 features at a time).
OAPIF_CHECK_SECONDS = 60
_TIMEOUT = 30


@dataclass
class WebLayerPlan:
    """A provider URI for a web layer."""

    uri: str
    provider: str
    name: str
    attribution: str | None = None
    #: vector, raster or vector_tile.
    kind: str = "raster"
    #: CRS to set on the layer when the service's own code is unknown to PROJ.
    set_crs: str | None = None
    #: Display-only layer: the reason, for the result.
    display_only: str | None = None


def plan_web_layer(
    service: Service,
    url: str | None,
    *,
    layer: str | None,
    crs: str | None,
    image_format: str | None,
    page_size: int | None,
    max_features: int | None,
    style_url: str | None = None,
) -> WebLayerPlan:
    """Build the QGIS provider URI for a web layer (fetching capabilities when needed)."""
    if service == "xyz":
        return _xyz(url, layer)
    if not url or not url.startswith(("http://", "https://")):
        raise ToolError(f"{service} needs an http(s) url.", code="invalid_arguments")
    base = url.split("?", 1)[0]
    if service == "vector_tiles":
        return _vector_tiles(url, style_url)
    if service == "arcgis_map":
        return _arcgis_map(url, layer, crs)
    if service == "oapif":
        return _oapif(url, layer, crs, page_size)
    if service == "wcs":
        return _wcs(url, layer, crs)
    if service == "arcgis_feature":
        if not re.search(r"/(FeatureServer|MapServer)/\d+/?$", base):
            raise ToolError(
                "arcgis_feature needs the URL of one layer, ending in /FeatureServer/<n> or "
                "/MapServer/<n>.",
                code="invalid_arguments",
            )
        return WebLayerPlan(
            f"url='{base}'", "arcgisfeatureserver", _arcgis_name(base), kind="vector"
        )
    base = service_base(url)  # keeps the server's own parameters (map=, token=)
    names = _capability_layers(service, base)
    if not layer:
        shown = ", ".join(n for n, _ in names[:40]) + (" ..." if len(names) > 40 else "")
        raise ToolError(
            f"The {service.upper()} service has {len(names)} layers; pick one with layer.",
            code="invalid_arguments",
            hint=f"Layers: {shown}" if names else "The capabilities list no layers.",
            details={"layers": [{"name": n, "title": t} for n, t in names[:200]]},
        )
    known = {n for n, _ in names}
    if names and layer not in known:
        import difflib

        close = difflib.get_close_matches(layer, list(known), n=3, cutoff=0.5)
        raise ToolError(
            f"The service has no layer '{layer}'.",
            code="not_found",
            hint=(f"Did you mean {', '.join(close)}?" if close else "See details for the layers."),
            details={"layers": sorted(known)[:200]},
        )
    if service == "wms":
        params = {
            "url": _uri_value(base),
            "layers": layer,
            "styles": "",
            "format": image_format or "image/png",
            "crs": crs or "EPSG:3857",
        }
        return WebLayerPlan(_query(params), "wms", layer)
    if service == "wmts":
        tms = _wmts_matrix_set(base, layer, crs)
        params = {
            "url": _uri_value(base),
            "layers": layer,
            "styles": "default",
            "format": image_format or "image/png",
            "tileMatrixSet": tms,
            "crs": crs or "EPSG:3857",
            "SERVICE": "WMTS",
            "contextualWMSLegend": "0",
        }
        return WebLayerPlan(_query(params), "wms", layer)
    parts = [f"url='{base}'", f"typename='{layer}'", "version='auto'", "pagingEnabled='true'"]
    if page_size:
        parts.append(f"pageSize='{page_size}'")
    if max_features:
        parts.append(f"maxNumFeatures='{max_features}'")
    if crs:
        parts.append(f"srsname='{crs}'")
    return WebLayerPlan(" ".join(parts), "WFS", layer.split(":")[-1], kind="vector")


def check_wfs_complete(layer: Any, base_url: str, typename: str, result: ToolResult[Any]) -> None:
    """Fetch every feature and compare with the server's own count (numberMatched)."""
    from qgis.core import QgsFeatureRequest

    request = QgsFeatureRequest().setNoAttributes()
    fetched = 0
    for _ in layer.getFeatures(request):
        fetched += 1
        if fetched >= WFS_CHECK_LIMIT:
            result.warn(
                "wfs_not_checked",
                f"Stopped counting after {WFS_CHECK_LIMIT:,} features; completeness was not "
                "verified. Filter the request (bbox) for analysis.",
                Severity.WARNING,
            )
            return
    matched = _wfs_hits(base_url, typename)
    if matched is None:
        result.warn(
            "wfs_count_unknown",
            f"The server does not report how many features '{typename}' has, so {fetched} "
            "fetched features could not be checked for completeness.",
            Severity.WARNING,
            fetched=fetched,
        )
        return
    if fetched < matched:
        result.warn(
            "wfs_incomplete",
            f"Only {fetched} of {matched} features were fetched (server limit or paging "
            "problem). Analysis on this layer would silently miss "
            f"{100 * (1 - fetched / matched):.1f} % of the data.",
            Severity.CRITICAL,
            fetched=fetched,
            matched=matched,
        )
    else:
        result.warn(
            "wfs_complete",
            f"All {matched} features were fetched (checked against the server's count).",
            Severity.INFO,
            fetched=fetched,
        )


def _xyz(url: str | None, preset: str | None) -> WebLayerPlan:
    attribution = None
    zmax = 19
    name = "tiles"
    if preset and not url:
        if preset not in XYZ_PRESETS:
            raise ToolError(
                f"No tile preset '{preset}'.",
                code="not_found",
                hint=f"Presets: {', '.join(XYZ_PRESETS)}; or give a url with {{z}}/{{x}}/{{y}}.",
            )
        url, attribution, zmax = XYZ_PRESETS[preset]
        name = preset
    if not url or not all(t in url for t in ("{z}", "{x}", "{y}")):
        raise ToolError(
            "xyz needs a url with {z}, {x} and {y}, or a preset in layer.",
            code="invalid_arguments",
            hint=f"Presets: {', '.join(XYZ_PRESETS)}",
        )
    from qgis.core import QgsDataSourceUri

    uri = QgsDataSourceUri()  # QGIS's own encoding: braces escaped, ':' and '/' kept
    uri.setParam("type", "xyz")
    uri.setParam("url", url)
    uri.setParam("zmin", "0")
    uri.setParam("zmax", str(zmax))
    return WebLayerPlan(bytes(uri.encodedUri()).decode(), "wms", name, attribution)


#: Request parameters of WMS, WMTS and WFS calls (lower case): not part of a service's address.
_REQUEST_PARAMS = {
    "layers", "layer", "styles", "style", "transparent", "bgcolor", "exceptions", "dpi", "srs",
    "tilematrixset", "tilematrix", "tilerow", "tilecol", "typename", "typenames", "srsname",
    "outputformat", "count", "maxfeatures", "startindex", "resulttype",
}  # fmt: skip


def service_base(url: str) -> str:
    """The service's address: the URL without OGC request parameters.

    Parameters that belong to the server stay (MapServer's ``map=``, access tokens); without
    them the capabilities and every later request go to the wrong service or are refused.
    """
    from mcp_for_qgis_host import coverage

    base = coverage._strip_ows_params(url)
    if "?" not in base:
        return base
    path, query = base.split("?", 1)
    keep = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True)
        if k.lower() not in _REQUEST_PARAMS
    ]
    return path + ("?" + urllib.parse.urlencode(keep, safe="/:") if keep else "")


def _uri_value(base: str) -> str:
    """A service URL as a value of a QGIS ``key=value&...`` URI: its own query is escaped."""
    if "?" not in base:
        return base
    path, query = base.split("?", 1)
    return f"{path}?{urllib.parse.quote(query, safe='/:,')}"


def _query(params: dict[str, str]) -> str:
    return "&".join(f"{k}={v}" for k, v in params.items())


def _fetch(url: str) -> bytes:
    # On a plain thread in QGIS Desktop, so a slow service does not freeze the window.
    return waiting.in_thread("the download", lambda: _fetch_now(url), abandon=True)


def _fetch_now(url: str) -> bytes:
    from mcp_for_qgis_host.coverage import require_http

    require_http(url)
    req = urllib.request.Request(url, headers={"User-Agent": "mcp-for-qgis-host"})  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:  # noqa: S310 - http(s) only
            return bytes(resp.read())
    except Exception as exc:
        raise ToolError(
            f"Could not reach the service: {exc}",
            code="network_error",
            hint="Check the URL and the network (system.diagnose network=true).",
        ) from exc


def _capability_layers(service: str, base: str) -> list[tuple[str, str]]:
    kind = {"wms": "WMS", "wmts": "WMTS", "wfs": "WFS"}[service]
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}SERVICE={kind}&REQUEST=GetCapabilities"
    if kind == "WMTS" and base.split("?", 1)[0].lower().endswith(".xml"):
        url = base
    root = _parse(_fetch(url), kind)
    out: list[tuple[str, str]] = []
    if kind == "WMS":
        for el in root.iter():
            if _local(el.tag) == "Layer":
                name = _child_text(el, "Name")
                if name:
                    out.append((name, _child_text(el, "Title")))
    elif kind == "WFS":
        for el in root.iter():
            if _local(el.tag) == "FeatureType":
                name = _child_text(el, "Name")
                if name:
                    out.append((name, _child_text(el, "Title")))
    else:
        for el in root.iter():
            if _local(el.tag) == "Layer":
                ident = _child_text(el, "Identifier")
                if ident:
                    out.append((ident, _child_text(el, "Title")))
    return out


def _wmts_matrix_set(base: str, layer: str, crs: str | None) -> str:
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}SERVICE=WMTS&REQUEST=GetCapabilities"
    if base.split("?", 1)[0].lower().endswith(".xml"):
        url = base
    root = _parse(_fetch(url), "WMTS")
    sets: list[str] = []
    for el in root.iter():
        if _local(el.tag) == "Layer" and _child_text(el, "Identifier") == layer:
            for link in el.iter():
                if _local(link.tag) == "TileMatrixSet" and link.text:
                    sets.append(link.text.strip())
    if not sets:
        raise ToolError(f"No tile matrix set found for '{layer}'.", code="not_found")
    if crs:
        code = crs.split(":")[-1]
        for s in sets:
            if code in s:
                return s
    return sets[0]


def _wfs_hits(base: str, typename: str) -> int | None:
    sep = "&" if "?" in base else "?"
    url = (f"{base}{sep}SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&RESULTTYPE=hits"
           f"&TYPENAMES={urllib.parse.quote(typename)}")  # fmt: skip
    try:
        text = _fetch(url).decode("utf-8", "replace")
    except ToolError:
        return None
    match = re.search(r'numberMatched="(\d+)"', text) or re.search(
        r'numberOfFeatures="(\d+)"', text
    )
    return int(match.group(1)) if match else None


def _parse(data: bytes, kind: str) -> Any:
    try:
        return ET.fromstring(data)  # noqa: S314 - capabilities from a URL the user chose
    except ET.ParseError as exc:
        raise ToolError(
            f"The {kind} capabilities are not valid XML: {exc}", code="network_error"
        ) from exc


def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _child_text(el: Any, name: str) -> str:
    for child in el:
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _arcgis_name(base: str) -> str:
    """The layer's own name from the service (``.../MapServer/0?f=json``), else service_index."""
    import json

    parts = base.rstrip("/").split("/")
    fallback = f"{parts[-3]}_{parts[-1]}" if len(parts) >= 3 else "arcgis"
    try:
        info = json.loads(_fetch(base.rstrip("/") + "?f=json"))
    except (ToolError, ValueError):
        return fallback
    return str(info.get("name") or fallback)


# --- OGC API Features, WCS, ArcGIS MapServer/ImageServer, vector tiles ----------------------


def _pick(kind: str, names: list[tuple[str, str]], layer: str | None) -> str:
    """The chosen layer, or an error listing them (with close matches)."""
    if not layer:
        shown = ", ".join(n for n, _ in names[:40]) + (" ..." if len(names) > 40 else "")
        raise ToolError(
            f"The service has {len(names)} {kind}; pick one with layer.",
            code="invalid_arguments",
            hint=f"Choices: {shown}" if names else f"The service lists no {kind}.",
            details={kind: [{"name": n, "title": t} for n, t in names[:300]]},
        )
    known = [n for n, _ in names]
    if names and layer not in known:
        import difflib

        close = difflib.get_close_matches(layer, known, n=3, cutoff=0.5)
        raise ToolError(
            f"The service has no {kind[:-1] if kind.endswith('s') else kind} '{layer}'.",
            code="not_found",
            hint=f"Did you mean {', '.join(close)}?" if close else "See details for the list.",
            details={kind: known[:300]},
        )
    return layer


def _oapif(url: str, layer: str | None, crs: str | None, page_size: int | None) -> WebLayerPlan:
    import json

    base = url.split("?", 1)[0].rstrip("/")
    base = re.sub(r"/collections(/[^/]+(/items)?)?$", "", base)
    try:
        listing = json.loads(_fetch(f"{base}/collections?f=json"))
    except ValueError as e:
        raise ToolError("The service did not return a JSON collection list.",
                        code="network_error") from e  # fmt: skip
    names = [(str(c.get("id")), str(c.get("title") or "")) for c in listing.get("collections", [])
             if c.get("id") and c.get("itemType", "feature") == "feature"]  # fmt: skip
    chosen = _pick("collections", names, layer)
    from qgis.core import QgsDataSourceUri

    uri = QgsDataSourceUri()
    uri.setParam("url", base)
    uri.setParam("typename", chosen)
    if page_size:
        uri.setParam("pageSize", str(page_size))
    if crs:
        uri.setParam("srsname", crs)
    return WebLayerPlan(uri.uri(False), "OAPIF", chosen, kind="vector")


def check_oapif_complete(layer: Any, base_url: str, collection: str, result: ToolResult[Any],
                         budget_s: float = OAPIF_CHECK_SECONDS) -> None:  # fmt: skip
    """Fetch every feature (within a time budget) and compare with numberMatched."""
    import json
    import time

    from qgis.core import QgsFeatureRequest

    base = re.sub(r"/collections(/[^/]+(/items)?)?$", "", base_url.split("?", 1)[0].rstrip("/"))
    t0 = time.monotonic()
    fetched = 0
    for _ in layer.getFeatures(QgsFeatureRequest().setNoAttributes()):
        fetched += 1
        if fetched % 50 == 0 and time.monotonic() - t0 > budget_s:
            rate = fetched / (time.monotonic() - t0)
            result.warn(
                "oapif_not_checked",
                f"Counted {fetched} features in {budget_s:.0f} s ({rate:.0f}/s) without reaching "
                "the end, so completeness was not verified. Filter by area (bbox) for analysis.",
                Severity.WARNING,
                fetched=fetched,
            )
            return
    matched = None
    try:
        page = json.loads(
            _fetch(f"{base}/collections/{urllib.parse.quote(collection)}/items?f=json&limit=1")
        )
        matched = page.get("numberMatched")
    except (ToolError, ValueError):
        pass
    if not isinstance(matched, int):
        result.warn(
            "count_unverified",
            f"{fetched} features were fetched to the last page, but the server does not report "
            "a total (numberMatched), so completeness cannot be confirmed.",
            Severity.INFO,
            fetched=fetched,
        )
    elif fetched < matched:
        result.warn(
            "oapif_incomplete",
            f"Only {fetched} of {matched} features were fetched. Analysis on this layer would "
            f"silently miss {100 * (1 - fetched / matched):.1f} % of the data.",
            Severity.CRITICAL,
            fetched=fetched,
            matched=matched,
        )
    else:
        result.warn("oapif_complete", f"All {matched} features were fetched (checked against "
                    "the server's count).", Severity.INFO, fetched=fetched)  # fmt: skip


def _wcs(url: str, layer: str | None, crs: str | None) -> WebLayerPlan:
    from mcp_for_qgis_host import coverage

    base = coverage._strip_ows_params(url)
    names = coverage.list_coverages(base)
    chosen = _pick("coverages", names, layer)
    info = coverage.describe_coverage(base, chosen, "1.0.0")  # QGIS speaks WCS 1.0 / 1.1
    native, how = coverage.resolve_crs(info.crs_advertised, crs)
    from qgis.core import QgsDataSourceUri

    uri = QgsDataSourceUri()
    uri.setParam("url", base)
    uri.setParam("identifier", chosen)
    uri.setParam("crs", info.crs_advertised)
    fmt = next(
        (f for f in info.formats if "tif" in f.lower()), info.formats[0] if info.formats else ""
    )
    if fmt:
        uri.setParam("format", fmt)
    return WebLayerPlan(
        bytes(uri.encodedUri()).decode(), "wcs", chosen,
        set_crs=native.authid() if how != "advertised" else None,
        display_only="QGIS asks the WCS server to resample the coverage to each view, so "
        "pixel values here are not the coverage's values. For analysis use "
        "web.download_coverage (native grid, nodata and units checked).",
    )  # fmt: skip


def _arcgis_map(url: str, layer: str | None, crs: str | None) -> WebLayerPlan:
    base = url.split("?", 1)[0].rstrip("/")
    m = re.search(r"/(MapServer|ImageServer)(?:/(\d+))?$", base)
    if not m:
        raise ToolError(
            "arcgis_map needs a URL ending in /MapServer, /MapServer/<n> or /ImageServer.",
            code="invalid_arguments",
        )
    sub = layer or m.group(2)
    service_url = base[: m.start(2) - 1] if m.group(2) else base
    from qgis.core import QgsDataSourceUri

    uri = QgsDataSourceUri()
    uri.setParam("url", service_url)
    if sub:
        uri.setParam("layer", sub)
    if crs:
        uri.setParam("crs", crs)
    parts = service_url.split("/")
    name = parts[-2] if len(parts) > 1 else "arcgis"
    return WebLayerPlan(
        uri.uri(False), "arcgismapserver", name,
        display_only="ArcGIS map and image services arrive as rendered colours (RGBA), not "
        "values. For an ImageServer's values use web.download_coverage service=arcgis_image.",
    )  # fmt: skip


def _vector_tiles(url: str | None, style_url: str | None) -> WebLayerPlan:
    if not url or not url.startswith(("http://", "https://")):
        raise ToolError("vector_tiles needs an http(s) url.", code="invalid_arguments")
    from qgis.core import QgsDataSourceUri

    uri = QgsDataSourceUri()
    uri.setParam("type", "xyz")
    base = url.split("?", 1)[0].rstrip("/")
    if base.endswith("/VectorTileServer"):
        uri.setParam("serviceType", "arcgis")
        uri.setParam("url", base)
        name = base.split("/")[-2]
    elif all(t in url for t in ("{z}", "{x}", "{y}")):
        uri.setParam("url", url)
        name = "vector_tiles"
    else:
        raise ToolError(
            "vector_tiles needs a tile URL with {z}/{x}/{y} (.pbf/.mvt) or an ArcGIS "
            ".../VectorTileServer URL.",
            code="invalid_arguments",
        )
    if style_url:
        uri.setParam("styleUrl", style_url)
    return WebLayerPlan(
        bytes(uri.encodedUri()).decode(), "vectortile", name, kind="vector_tile",
        display_only="Vector tiles are simplified, quantised and clipped per zoom level, and "
        "small features may be dropped: measure (area, length, counts) on the source features "
        "(WFS, OGC API Features or a FeatureServer) instead.",
    )  # fmt: skip
