# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Web layers: XYZ tiles, WMS/WMTS, WFS and ArcGIS feature services.

The stress benchmark's worst silent failure was a WFS layer that returned 11.5 % of its
features while looking complete. WFS layers here are paged to the end and compared with the
server's own count.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Literal

from orogen_protocol import Severity, ToolError, ToolResult

Service = Literal["xyz", "wms", "wmts", "wfs", "arcgis_feature"]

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
_TIMEOUT = 30


@dataclass
class WebLayerPlan:
    """A provider URI for a web layer."""

    uri: str
    provider: str
    name: str
    attribution: str | None = None


def plan_web_layer(
    service: Service,
    url: str | None,
    *,
    layer: str | None,
    crs: str | None,
    image_format: str | None,
    page_size: int | None,
    max_features: int | None,
) -> WebLayerPlan:
    """Build the QGIS provider URI for a web layer (fetching capabilities when needed)."""
    if service == "xyz":
        return _xyz(url, layer)
    if not url or not url.startswith(("http://", "https://")):
        raise ToolError(f"{service} needs an http(s) url.", code="invalid_arguments")
    base = url.split("?", 1)[0]
    if service == "arcgis_feature":
        if not re.search(r"/(FeatureServer|MapServer)/\d+/?$", base):
            raise ToolError(
                "arcgis_feature needs the URL of one layer, ending in /FeatureServer/<n> or "
                "/MapServer/<n>.",
                code="invalid_arguments",
            )
        return WebLayerPlan(f"url='{base}'", "arcgisfeatureserver", _arcgis_name(base))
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
            "url": base,
            "layers": layer,
            "styles": "",
            "format": image_format or "image/png",
            "crs": crs or "EPSG:3857",
        }
        return WebLayerPlan(_query(params), "wms", layer)
    if service == "wmts":
        tms = _wmts_matrix_set(base, layer, crs)
        params = {
            "url": base,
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
    return WebLayerPlan(" ".join(parts), "WFS", layer.split(":")[-1])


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


def _query(params: dict[str, str]) -> str:
    return "&".join(f"{k}={v}" for k, v in params.items())


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "orogen-qgis"})  # noqa: S310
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
    if kind == "WMTS" and base.lower().endswith(".xml"):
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
    url = base if base.lower().endswith(".xml") else f"{base}?SERVICE=WMTS&REQUEST=GetCapabilities"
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
