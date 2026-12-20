# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Analysis-grade raster downloads from web services: WCS and ArcGIS ImageServer.

A WCS or ImageServer layer in QGIS is a picture of the data. The server resamples it to
whatever extent and size the map asks for, and ArcGIS layers arrive as rendered colours.
Values for analysis come from requests on the service's own grid, checked on return:

- the AOI is snapped outward to the native grid and requested in the native CRS, with no
  scaling (WCS 2.0.1: trim subsets; WCS 1.0: a BBOX and size at the native pixel size;
  ImageServer: ``exportImage`` with nearest neighbour and no raster function);
- every tile is verified against the grid it was asked for (pixel size, alignment, extent);
- nodata is set explicitly, because servers drop the tag (SoilGrids over WCS 2.0 writes
  nodata as 0);
- CRS pseudo-codes are resolved, because PROJ does not know them (``EPSG:152160``).

Measurements: ``docs/research/web-services-research.md``.
"""

from __future__ import annotations

import json
import math
import re
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from mcp_for_qgis_host import waiting
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

#: CRS codes some services advertise that PROJ does not know, and what they mean.
#: ISRIC documents EPSG:152160 as its pseudo-code for Homolosine (ESRI:54052).
CRS_ALIASES = {"EPSG:152160": "ESRI:54052"}

#: SoilGrids 2.0: mapped units, conversion factor (divide by it), conventional units.
#: Source: https://docs.isric.org/globaldata/soilgrids/SoilGrids_faqs_01.html
SOILGRIDS_UNITS = {
    "bdod": ("cg/cm³", 100, "kg/dm³"),
    "cec": ("mmol(c)/kg", 10, "cmol(c)/kg"),
    "cfvo": ("cm³/dm³ (vol‰)", 10, "cm³/100cm³ (vol%)"),
    "clay": ("g/kg", 10, "g/100g (%)"),
    "nitrogen": ("cg/kg", 100, "g/kg"),
    "ocd": ("hg/m³", 10, "kg/m³"),
    "ocs": ("t/ha", 10, "kg/m²"),
    "soc": ("dg/kg", 10, "g/kg"),
    "phh2o": ("pHx10", 10, "pH"),
    "sand": ("g/kg", 10, "g/100g (%)"),
    "silt": ("g/kg", 10, "g/100g (%)"),
    "wv0010": ("10⁻³ cm³/cm³", 10, "vol%"),
    "wv0033": ("10⁻³ cm³/cm³", 10, "vol%"),
    "wv1500": ("10⁻³ cm³/cm³", 10, "vol%"),
}

#: Largest tile requested at once (pixels per side); servers cap requests at 2000-5000.
MAX_TILE = 2000
#: Largest download (pixels per band).
MAX_PIXELS = 100_000_000
_TIMEOUT = 120
_UA = {"User-Agent": "mcp-for-qgis-host"}

Version = Literal["auto", "2.0.1", "1.0.0"]
Values = Literal["physical", "raw"]


# ----------------------------------------------------------------------------------------
# Grid geometry
# ----------------------------------------------------------------------------------------


@dataclass
class Grid:
    """A north-up raster grid: top-left corner, pixel size and size in pixels."""

    x0: float
    y0: float
    dx: float
    dy: float
    width: int
    height: int

    def window(
        self, xmin: float, ymin: float, xmax: float, ymax: float
    ) -> tuple[int, int, int, int]:
        """Columns and rows covering a rectangle, snapped outward and clipped to the grid.

        Returns (col0, row0, col1, row1), end-exclusive.
        """
        eps = 1e-6
        c0 = math.floor((xmin - self.x0) / self.dx + eps)
        c1 = math.ceil((xmax - self.x0) / self.dx - eps)
        r0 = math.floor((self.y0 - ymax) / self.dy + eps)
        r1 = math.ceil((self.y0 - ymin) / self.dy - eps)
        c0, r0 = max(c0, 0), max(r0, 0)
        c1, r1 = min(c1, self.width), min(r1, self.height)
        if c1 <= c0 or r1 <= r0:
            raise ToolError(
                "The area of interest does not overlap the coverage.",
                code="no_overlap",
                hint="Check the AOI and its CRS (aoi_crs).",
            )
        return c0, r0, c1, r1

    def bounds(self, c0: int, r0: int, c1: int, r1: int) -> tuple[float, float, float, float]:
        """(xmin, ymin, xmax, ymax) of a pixel window."""
        return (
            self.x0 + c0 * self.dx,
            self.y0 - r1 * self.dy,
            self.x0 + c1 * self.dx,
            self.y0 - r0 * self.dy,
        )


def tiles(c0: int, r0: int, c1: int, r1: int, size: int) -> list[tuple[int, int, int, int]]:
    """Split a window into tiles of at most ``size`` pixels per side."""
    return [
        (c, r, min(c + size, c1), min(r + size, r1))
        for r in range(r0, r1, size)
        for c in range(c0, c1, size)
    ]


def check_tile(path: str, grid: Grid, win: tuple[int, int, int, int]) -> str | None:
    """Why a returned tile is not the grid window asked for, or None if it is."""
    from osgeo import gdal

    ds = gdal.Open(path)
    if ds is None:
        return "the server's reply is not a raster GDAL can read"
    gt = ds.GetGeoTransform(can_return_null=True)
    if gt is None:
        return "the reply has no georeferencing"
    if abs(gt[2]) > 1e-12 or abs(gt[4]) > 1e-12:
        return "the reply is rotated"
    c0, r0, c1, r1 = win
    if not (
        math.isclose(gt[1], grid.dx, rel_tol=1e-6) and math.isclose(-gt[5], grid.dy, rel_tol=1e-6)
    ):
        return (
            f"pixel size {gt[1]:g} x {-gt[5]:g} instead of the native {grid.dx:g} x {grid.dy:g} "
            "(the server resampled)"
        )
    xmin, _ymin, _xmax, ymax = grid.bounds(*win)
    if abs(gt[0] - xmin) > grid.dx * 1e-3 or abs(gt[3] - ymax) > grid.dy * 1e-3:
        shift = ((gt[0] - xmin) / grid.dx, (ymax - gt[3]) / grid.dy)
        return (
            f"the reply is shifted by {shift[0]:.3f}, {shift[1]:.3f} pixels from the native grid "
            "(axis order or grid convention)"
        )
    if (ds.RasterXSize, ds.RasterYSize) != (c1 - c0, r1 - r0):
        return f"size {ds.RasterXSize} x {ds.RasterYSize} instead of {c1 - c0} x {r1 - r0}"
    return None


def resolve_crs(code: str, override: str | None) -> tuple[Any, str]:
    """A valid QGIS CRS for an advertised code: (crs, how it was resolved)."""
    from qgis.core import QgsCoordinateReferenceSystem

    if override:
        crs = QgsCoordinateReferenceSystem(override)
        if not crs.isValid():
            crs = QgsCoordinateReferenceSystem.fromWkt(override)
        if not crs.isValid():
            raise ToolError(f"Unknown CRS '{override}'.", code="invalid_arguments")
        return crs, "given"
    crs = QgsCoordinateReferenceSystem(code)
    if crs.isValid():
        return crs, "advertised"
    alias = CRS_ALIASES.get(code)
    if alias:
        return QgsCoordinateReferenceSystem(alias), f"alias {alias} for {code}"
    raise ToolError(
        f"The service's native CRS '{code}' is unknown to PROJ, so the data cannot be placed "
        "correctly.",
        code="unknown_crs",
        hint="Pass crs with the right definition (EPSG/ESRI code, WKT or PROJ string) from the "
        "data provider's documentation.",
    )


def crs_code(srs: str) -> str:
    """'EPSG:4326' from an OGC CRS URI or URN, else the string itself."""
    m = re.search(r"(EPSG|ESRI|OGC)(?:/[^/]*)?/(\w+)$", srs) or re.search(
        r"(EPSG|ESRI|OGC):(?:[\d.]*:)?(\w+)$", srs
    )
    if not m:
        return srs
    auth, code = m.group(1), m.group(2)
    if auth == "OGC" and code.upper() == "CRS84":
        return "OGC:CRS84"
    return f"{auth}:{code}"


# ----------------------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------------------


def require_http(url: str) -> str:
    """Refuse URLs that are not http(s).

    urllib also opens ``file:`` and ``ftp:``, and some URLs come from a server's reply (a STAC
    ``next`` link, an exportImage ``href``): those must not reach local files.
    """
    scheme = urllib.parse.urlsplit(str(url)).scheme.lower()
    if scheme not in ("http", "https"):
        raise ToolError(
            f"Refused to open a '{scheme or 'relative'}' URL; only http and https are allowed.",
            code="invalid_arguments",
            details={"url": str(url)[:200]},
        )
    return str(url)


def fetch(url: str, *, timeout: float = _TIMEOUT) -> tuple[bytes, str]:
    """GET an http(s) URL: (body, content type). Server exceptions become ToolErrors.

    In QGIS Desktop the request runs on a plain thread while the call waits in an event loop
    (:func:`mcp_for_qgis_host.waiting.in_thread`), so a slow service does not freeze the window.
    """
    return waiting.in_thread("the download", lambda: _fetch_now(url, timeout), abandon=True)


def _fetch_now(url: str, timeout: float) -> tuple[bytes, str]:
    from mcp_for_qgis_host.describe import redact

    require_http(url)
    req = urllib.request.Request(url, headers=_UA)  # noqa: S310 - http(s) URLs only
    last: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return bytes(resp.read()), str(resp.headers.get("Content-Type", ""))
        except urllib.error.HTTPError as e:
            body = e.read()[:2000].decode("utf-8", "replace")
            if e.code >= 500 and attempt < 2:
                last = e
                time.sleep(2 * (attempt + 1))
                continue
            raise ToolError(
                f"The service refused the request (HTTP {e.code}): {_exception_text(body)}",
                code="service_error",
                details={"url": redact(url)},
            ) from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
    raise ToolError(
        f"Could not reach the service: {last}",
        code="network_error",
        hint="Check the URL and the network (system.diagnose network=true).",
        details={"url": redact(url)},
    )


def _exception_text(body: str) -> str:
    texts = re.findall(r"<(?:\w+:)?ExceptionText>(.*?)</", body, re.S) or re.findall(
        r"<ServiceException[^>]*>(.*?)</", body, re.S
    )
    if texts:
        return " ".join(t.strip() for t in texts)[:500]
    try:
        err = json.loads(body).get("error", {})
        return f"{err.get('message', '')} {' '.join(err.get('details', []))}".strip()[:500]
    except (ValueError, AttributeError):
        return body.strip()[:300]


def _xml(data: bytes) -> Any:
    try:
        return ET.fromstring(data)  # noqa: S314 - service metadata from a URL the user chose
    except ET.ParseError as e:
        raise ToolError(f"The service's reply is not valid XML: {e}", code="service_error") from e


def _local(tag: Any) -> str:
    return str(tag).rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _find(el: Any, name: str) -> Any:
    for child in el.iter():
        if _local(child.tag) == name:
            return child
    return None


def _findall(el: Any, name: str) -> list[Any]:
    return [c for c in el.iter() if _local(c.tag) == name]


def _text(el: Any) -> str:
    return (el.text or "").strip() if el is not None else ""


def _nums(s: str) -> list[float]:
    return [float(v) for v in s.split()]


def _url(base: str, params: dict[str, str]) -> str:
    sep = "&" if "?" in base else "?"
    return base + sep + urllib.parse.urlencode(params, safe=",:()/")


# ----------------------------------------------------------------------------------------
# WCS
# ----------------------------------------------------------------------------------------


@dataclass
class CoverageInfo:
    """What a WCS says about one coverage."""

    coverage: str
    version: str
    crs_advertised: str
    grid: Grid
    axis_labels: list[str]
    swap: bool
    nodata: float | None
    bands: list[str]
    uom: list[str]
    formats: list[str]
    extra_axes: list[str] = field(default_factory=list)


def wcs_versions(base: str) -> list[str]:
    """Versions the service offers (from GetCapabilities without a version)."""
    try:
        data, _ = fetch(_url(base, {"SERVICE": "WCS", "REQUEST": "GetCapabilities"}), timeout=60)
    except ToolError:
        return []
    root = _xml(data)
    found = {_text(e) for e in _findall(root, "ServiceTypeVersion")}
    found |= {v for v in [root.get("version")] if v}
    return sorted(found, reverse=True)


def list_coverages(base: str) -> list[tuple[str, str]]:
    """(id, title) of each coverage, from WCS 2.0.1 capabilities or else 1.0.0."""
    for version, tag, title_tag in (("2.0.1", "CoverageId", "Title"), ("1.0.0", "name", "label")):
        try:
            data, _ = fetch(
                _url(base, {"SERVICE": "WCS", "VERSION": version, "REQUEST": "GetCapabilities"})
            )
        except ToolError:
            continue
        root = _xml(data)
        out = []
        for summary in _findall(root, "CoverageSummary") or _findall(root, "CoverageOfferingBrief"):
            ident = _text(_find(summary, tag))
            if ident:
                out.append((ident, _text(_find(summary, title_tag))))
        if out:
            return out
    return []


def describe_coverage(base: str, coverage: str, version: Version = "auto") -> CoverageInfo:
    """Native grid, CRS, nodata and bands of a coverage.

    ``auto`` prefers WCS 2.0.1 (trim subsets never resample), but uses WCS 1.0.0 when only
    1.0 declares a nodata value: some servers then write nodata as 0 without a tag in 2.0
    replies (measured on SoilGrids), while their 1.0 replies carry it.
    """
    if version != "auto":
        return _describe_20(base, coverage) if version == "2.0.1" else _describe_10(base, coverage)
    found: dict[str, CoverageInfo] = {}
    errors = []
    for v, describe in (("2.0.1", _describe_20), ("1.0.0", _describe_10)):
        try:
            found[v] = describe(base, coverage)
        except ToolError as e:
            errors.append(f"{v}: {e.message}")
    v20, v10 = found.get("2.0.1"), found.get("1.0.0")
    if v20 is not None and (v20.nodata is not None or v10 is None or v10.nodata is None):
        return v20
    if v10 is not None:
        return v10
    raise ToolError(
        f"Could not describe coverage '{coverage}': {'; '.join(errors)}",
        code="service_error",
        hint="Check the coverage id (call without coverage to list them) and the service URL.",
    )


def _describe_20(base: str, coverage: str) -> CoverageInfo:
    data, _ = fetch(
        _url(
            base,
            {
                "SERVICE": "WCS",
                "VERSION": "2.0.1",
                "REQUEST": "DescribeCoverage",
                "COVERAGEID": coverage,
            },
        )
    )
    root = _xml(data)
    desc = _find(root, "CoverageDescription")
    if desc is None:
        raise ToolError(
            f"No description for '{coverage}': {_exception_text(data.decode('utf-8', 'replace'))}",
            code="not_found",
        )
    env = _find(desc, "Envelope")
    srs = env.get("srsName", "") if env is not None else ""
    labels = (env.get("axisLabels", "") if env is not None else "").split()
    rg = _find(desc, "RectifiedGrid")
    if rg is None:
        raise ToolError("The coverage has no rectified grid (not supported).", code="unsupported")
    lower = _nums(_text(_find(env, "lowerCorner")))
    upper = _nums(_text(_find(env, "upperCorner")))
    origin = _nums(_text(_find(_find(rg, "origin"), "pos")))
    offsets = [_nums(_text(o)) for o in _findall(rg, "offsetVector")]
    low = [int(v) for v in _nums(_text(_find(rg, "low")))]
    high = [int(v) for v in _nums(_text(_find(rg, "high")))]
    code = crs_code(srs)
    if len(labels) > 2:
        return CoverageInfo(
            coverage=coverage,
            version="2.0.1",
            crs_advertised=code,
            grid=Grid(0, 0, 1, 1, 1, 1),
            axis_labels=labels,
            swap=False,
            nodata=None,
            bands=[],
            uom=[],
            formats=[],
            extra_axes=labels,
        )
    swap = _axis_swapped(code, labels)
    grid = _grid(lower, upper, origin=origin, offsets=offsets, low=low, high=high, swap=swap)
    nil = [_text(n) for n in _findall(desc, "nilValue")]
    fields = _findall(desc, "field")
    uoms = [u.get("code", "") for u in _findall(desc, "uom")]
    native = _text(_find(desc, "nativeFormat"))
    return CoverageInfo(
        coverage=coverage,
        version="2.0.1",
        crs_advertised=code,
        grid=grid,
        axis_labels=labels,
        swap=swap,
        nodata=_float(nil[0]) if nil else None,
        bands=[f.get("name", f"band{i + 1}") for i, f in enumerate(fields)],
        uom=uoms,
        formats=[native] if native else ["image/tiff"],
    )


def _describe_10(base: str, coverage: str) -> CoverageInfo:
    data, _ = fetch(
        _url(
            base,
            {
                "SERVICE": "WCS",
                "VERSION": "1.0.0",
                "REQUEST": "DescribeCoverage",
                "COVERAGE": coverage,
            },
        )
    )
    root = _xml(data)
    off = _find(root, "CoverageOffering")
    if off is None:
        raise ToolError(
            f"No description for '{coverage}': {_exception_text(data.decode('utf-8', 'replace'))}",
            code="not_found",
        )
    native = [_text(e) for e in _findall(off, "nativeCRSs")]
    native_codes = [c for n in native for c in n.split()]
    rg = _find(off, "RectifiedGrid")
    if rg is None:
        raise ToolError("The coverage has no rectified grid (not supported).", code="unsupported")
    code = native_codes[0] if native_codes else (rg.get("srsName") or "")
    env = next(
        (e for e in _findall(_find(off, "spatialDomain"), "Envelope") if e.get("srsName") == code),
        None,
    )
    if env is None:
        raise ToolError("The description has no envelope in the native CRS.", code="unsupported")
    pos = [_nums(_text(p)) for p in _findall(env, "pos")]
    origin = _nums(_text(_find(_find(rg, "origin"), "pos")))
    offsets = [_nums(_text(o)) for o in _findall(rg, "offsetVector")]
    low = [int(v) for v in _nums(_text(_find(rg, "low")))]
    high = [int(v) for v in _nums(_text(_find(rg, "high")))]
    # WCS 1.0 coordinates are always x/y.
    grid = _grid(pos[0], pos[1], origin=origin, offsets=offsets, low=low, high=high, swap=False)
    null_el = _find(off, "nullValues")
    nulls = [_text(e) for e in _findall(null_el if null_el is not None else off, "singleValue")]
    formats = [_text(e) for e in _findall(off, "formats")]
    return CoverageInfo(
        coverage=coverage,
        version="1.0.0",
        crs_advertised=crs_code(code),
        grid=grid,
        axis_labels=["x", "y"],
        swap=False,
        nodata=_float(nulls[0]) if nulls else None,
        bands=["band1"],
        uom=[],
        formats=formats,
    )


def _float(s: str) -> float | None:
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


_NORTH = {"lat", "latitude", "n", "northing", "north", "y"}
_EAST = {"long", "lon", "longitude", "e", "easting", "east", "x"}


def _axis_swapped(code: str, labels: list[str]) -> bool:
    """Whether the first axis is northing (EPSG:4326 and other lat/lon CRSs in WCS 2.0)."""
    low = [a.lower() for a in labels]
    if len(low) >= 2 and low[0] in _NORTH and low[1] in _EAST:
        return True
    if low and low[0] in _EAST:
        return False
    from qgis.core import QgsCoordinateReferenceSystem

    crs = QgsCoordinateReferenceSystem(code)
    return bool(crs.isValid() and crs.hasAxisInverted())


def _grid(
    lower: list[float],
    upper: list[float],
    *,
    origin: list[float],
    offsets: list[list[float]],
    low: list[int],
    high: list[int],
    swap: bool,
) -> Grid:
    """A north-up Grid from a GML RectifiedGrid given in the CRS's axis order.

    GML origins are pixel centres for most servers and pixel corners for some (MapServer's
    WCS 1.0 description): the reading that matches the envelope is used.
    """

    def en(v: list[float]) -> tuple[float, float]:
        return (v[1], v[0]) if swap else (v[0], v[1])

    if len(offsets) != 2 or len(low) != 2 or len(high) != 2:
        raise ToolError("Only two-dimensional grids are supported.", code="unsupported")
    vecs = [en(o) for o in offsets]
    sizes = [h - lo + 1 for lo, h in zip(low, high, strict=True)]
    east = [i for i, (a, b) in enumerate(vecs) if a != 0 and b == 0]
    north = [i for i, (a, b) in enumerate(vecs) if a == 0 and b != 0]
    if len(east) != 1 or len(north) != 1:
        raise ToolError(
            "The coverage grid is rotated or skewed (not supported).", code="unsupported"
        )
    dx, dy = vecs[east[0]][0], vecs[north[0]][1]
    if dx <= 0:
        raise ToolError("The coverage grid runs west (not supported).", code="unsupported")
    width, height = sizes[east[0]], sizes[north[0]]
    ox, oy = en(origin)
    (exmin, eymin), (exmax, eymax) = en(lower), en(upper)
    half_x, half_y = dx / 2, abs(dy) / 2
    if dy < 0:  # origin on the top row
        centre = abs(ox - half_x - exmin) + abs(oy + half_y - eymax)
        corner = abs(ox - exmin) + abs(oy - eymax)
        x0, top = (ox - half_x, oy + half_y) if centre <= corner else (ox, oy)
    else:  # origin on the bottom row (south-up storage)
        centre = abs(ox - half_x - exmin) + abs(oy - half_y - eymin)
        corner = abs(ox - exmin) + abs(oy - eymin)
        x0, bottom = (ox - half_x, oy - half_y) if centre <= corner else (ox, oy)
        top = bottom + dy * height
    del exmax
    return Grid(x0=x0, y0=top, dx=dx, dy=abs(dy), width=width, height=height)


def _wcs_tile(
    base: str, info: CoverageInfo, win: tuple[int, int, int, int], *, fmt: str, out: str
) -> str:
    """Request one native-grid tile; returns the request URL (with secrets redacted)."""
    from mcp_for_qgis_host.describe import redact

    xmin, ymin, xmax, ymax = info.grid.bounds(*win)
    if info.version == "2.0.1":
        first, second = info.axis_labels[0], info.axis_labels[1]
        lx, ly = (second, first) if info.swap else (first, second)
        params = {
            "SERVICE": "WCS",
            "VERSION": "2.0.1",
            "REQUEST": "GetCoverage",
            "COVERAGEID": info.coverage,
            "FORMAT": fmt,
        }
        url = _url(base, params) + (
            f"&SUBSET={lx}({_n(xmin)},{_n(xmax)})&SUBSET={ly}({_n(ymin)},{_n(ymax)})"
        )
    else:
        c0, r0, c1, r1 = win
        params = {
            "SERVICE": "WCS",
            "VERSION": "1.0.0",
            "REQUEST": "GetCoverage",
            "COVERAGE": info.coverage,
            "CRS": info.crs_advertised,
            "BBOX": f"{_n(xmin)},{_n(ymin)},{_n(xmax)},{_n(ymax)}",
            "WIDTH": str(c1 - c0),
            "HEIGHT": str(r1 - r0),
            "FORMAT": fmt,
        }
        url = _url(base, params)
    data, ctype = fetch(url)
    if "xml" in ctype or data[:1] == b"<":
        text = _exception_text(data.decode("utf-8", "replace"))
        raise ToolError(
            f"The service returned an error instead of data: {text}",
            code="service_error",
            details={"url": redact(url)},
        )
    Path(out).write_bytes(data)
    return redact(url)


def _n(v: float) -> str:
    """A coordinate without float noise: 8000750.0 -> '8000750', 0.1+0.2 -> '0.3'."""
    text = f"{round(v, 9):.9f}".rstrip("0").rstrip(".")
    return text if text not in ("-0", "") else "0"


def _pick_format(info: CoverageInfo) -> str:
    for f in info.formats:
        if "tif" in f.lower():
            return f
    return (
        "image/tiff"
        if info.version == "2.0.1"
        else (info.formats[0] if info.formats else "GeoTIFF")
    )


@dataclass
class BandInfo:
    """One band of a download."""

    name: str
    nodata: float | None
    units: str | None = None
    raw_units: str | None = None
    divided_by: float | None = None


@dataclass
class CoverageDownload:
    """A raster fetched on the service's native grid."""

    path: str
    service: str
    coverage: str
    version: str
    crs: str
    crs_resolved: str
    pixel_size: list[float]
    width: int
    height: int
    extent: list[float]
    bands: list[BandInfo]
    values: str
    requests: int
    native_grid: bool
    layer: str | None = None
    size_bytes: int = 0


def download_wcs(
    url: str,
    coverage: str,
    aoi: tuple[float, float, float, float],
    aoi_crs: Any,
    out: str,
    *,
    version: Version = "auto",
    crs: str | None = None,
    nodata: float | None = None,
    values: Values = "physical",
    max_tile: int = MAX_TILE,
) -> ToolResult[CoverageDownload]:
    """Download the AOI from a WCS coverage on its native grid (see ``web.download_coverage``)."""
    from qgis.core import QgsCoordinateTransform, QgsProject, QgsRectangle

    base = _strip_ows_params(url)
    result: ToolResult[CoverageDownload] = ToolResult()
    info = describe_coverage(base, coverage, version)
    if info.extra_axes:
        raise ToolError(
            f"Coverage '{coverage}' has more than two dimensions ({', '.join(info.axis_labels)}); "
            "slicing time or elevation is not supported yet.",
            code="unsupported",
        )
    native, how = resolve_crs(info.crs_advertised, crs)
    if how.startswith("alias"):
        result.warn(
            "crs_alias",
            f"The service advertises {info.crs_advertised}, which PROJ does not know; it is "
            f"documented as {native.authid()} ({native.description()}).",
            Severity.INFO,
        )
    xf = QgsCoordinateTransform(aoi_crs, native, QgsProject.instance())
    rect = xf.transformBoundingBox(QgsRectangle(*aoi))
    grid = info.grid
    win = grid.window(rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
    npix = (win[2] - win[0]) * (win[3] - win[1])
    if npix > MAX_PIXELS:
        raise ToolError(
            f"The AOI covers {npix:,} native pixels (limit {MAX_PIXELS:,}).",
            code="too_large",
            hint="Use a smaller AOI.",
        )
    fmt = _pick_format(info)
    parts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="mcp-for-qgis-wcs-") as tmp:
        for i, t in enumerate(tiles(*win, max_tile)):
            part = str(Path(tmp) / f"t{i}.tif")
            _wcs_tile(base, info, t, fmt=fmt, out=part)
            problem = check_tile(part, grid, t)
            if problem:
                raise ToolError(
                    f"The service did not return its native grid: {problem}.",
                    code="resampled_by_server",
                    hint="Try version='1.0.0' or '2.0.1'; values that were resampled by the "
                    "server are not the coverage's values.",
                    details={"version": info.version, "tile": list(t)},
                )
            parts.append(part)
        declared = nodata if nodata is not None else info.nodata
        bands = _merge(parts, out, native, declared)
    band_infos = _nodata_checks(out, given=nodata is not None, info=info, result=result)
    value_checks(out, result)
    _units(base, coverage, band_infos, values=values, out=out, result=result)
    from osgeo import gdal

    ds = gdal.Open(out)
    gt = ds.GetGeoTransform()
    data = CoverageDownload(
        path=out,
        service="wcs",
        coverage=coverage,
        version=info.version,
        crs=info.crs_advertised,
        crs_resolved=native.authid() or native.description(),
        pixel_size=[grid.dx, grid.dy],
        width=ds.RasterXSize,
        height=ds.RasterYSize,
        extent=[gt[0], gt[3] + gt[5] * ds.RasterYSize, gt[0] + gt[1] * ds.RasterXSize, gt[3]],
        bands=band_infos if band_infos else bands,
        values=values,
        requests=len(parts),
        native_grid=True,
        size_bytes=Path(out).stat().st_size,
    )
    ds = None
    result.data = data
    return result


def _strip_ows_params(url: str) -> str:
    """The URL without SERVICE/REQUEST/VERSION/COVERAGE... parameters (keeps map= etc.)."""
    if "?" not in url:
        return url
    base, query = url.split("?", 1)
    keep = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True)
        if k.lower()
        not in {
            "service",
            "request",
            "version",
            "coverage",
            "coverageid",
            "identifier",
            "format",
            "subset",
            "bbox",
            "crs",
            "width",
            "height",
        }
    ]
    return base + ("?" + urllib.parse.urlencode(keep, safe="/:") if keep else "")


def _merge(parts: list[str], out: str, crs: Any, nodata: float | None) -> list[BandInfo]:
    """Mosaic tiles into one GeoTIFF with the resolved CRS and nodata."""
    from osgeo import gdal

    gdal.UseExceptions()
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    vrt = gdal.BuildVRT("", parts)
    opts = ["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"]
    kwargs: dict[str, Any] = {
        "format": "GTiff",
        "creationOptions": opts,
        "outputSRS": crs.toWkt(crs.WktVariant.WKT_PREFERRED),
    }
    if nodata is not None:
        kwargs["noData"] = nodata
    gdal.Translate(out, vrt, **kwargs)
    vrt = None
    ds = gdal.Open(out)
    return [
        BandInfo(name=f"band{i + 1}", nodata=ds.GetRasterBand(i + 1).GetNoDataValue())
        for i in range(ds.RasterCount)
    ]


def _nodata_checks(
    out: str, *, given: bool, info: CoverageInfo, result: ToolResult[Any]
) -> list[BandInfo]:
    """Report nodata, and zeros that look like an undeclared nodata."""
    import numpy as np
    from osgeo import gdal

    ds = gdal.Open(out)
    bands = []
    for i in range(ds.RasterCount):
        b = ds.GetRasterBand(i + 1)
        a = b.ReadAsArray()
        nd = b.GetNoDataValue()
        name = info.bands[i] if i < len(info.bands) else f"band{i + 1}"
        bands.append(BandInfo(name=name, nodata=nd))
        if given:
            continue
        zeros = float(np.count_nonzero(a == 0)) / a.size
        has_declared = nd is not None and bool(np.any(a == nd))
        if zeros > 0.001 and nd is not None and nd != 0 and not has_declared:
            result.warn(
                "nodata_suspect",
                f"{name}: {100 * zeros:.1f} % of pixels are 0 while the declared nodata ({nd:g}) "
                "never occurs. The server probably wrote nodata as 0 (seen on WCS 2.0). If 0 "
                "is not a real value here, pass nodata=0.",
                Severity.WARNING,
                zero_fraction=round(zeros, 4),
            )
        elif nd is None and zeros > 0.001:
            result.warn(
                "nodata_unknown",
                f"{name}: no nodata value is declared and {100 * zeros:.1f} % of pixels are 0. "
                "If 0 means no data, pass nodata=0; otherwise statistics include those pixels.",
                Severity.WARNING,
                zero_fraction=round(zeros, 4),
            )
    return bands


def _units(
    base: str,
    coverage: str,
    bands: list[BandInfo],
    *,
    values: Values,
    out: str,
    result: ToolResult[Any],
) -> None:
    """Known units (SoilGrids); with values='physical', divide into conventional units."""
    if "isric.org" not in base:
        result.warn(
            "units_unknown",
            "The service does not state reliable units or scale factors (WCS range types are "
            "often defaults); check the provider's documentation before using these values.",
            Severity.INFO,
        )
        return
    prop = coverage.split("_", 1)[0].lower()
    known = SOILGRIDS_UNITS.get(prop)
    if known is None:
        return
    if coverage.lower().endswith("_uncertainty"):
        # Not the property itself: its factor and units do not apply. ISRIC's FAQ (read
        # 2026-12-12) defines the layer shown on soilgrids.org as (Q0.95 - Q0.05) / Q0.50,
        # multiplied by 10 to store integers; it does not say that the served files use the
        # same factor, so nothing is converted or labelled.
        result.warn(
            "units_uncertain",
            f"{coverage} is an uncertainty layer, not {prop} itself: the values are as stored "
            f"and were not divided by {prop}'s factor ({factor_of(prop)}). ISRIC defines the "
            "uncertainty as the 90% prediction interval width over the median, (Q0.95 - Q0.05) "
            "/ Q0.50, a ratio without units, shown on soilgrids.org multiplied by 10. Whether "
            "this file is multiplied by 10 too is not documented: compare a few cells with "
            "the Q0.05, Q0.50 and Q0.95 layers before using the numbers.",
            Severity.WARNING,
        )
        return
    raw_units, factor, units = known
    for b in bands:
        b.raw_units = raw_units
    if values == "raw":
        for b in bands:
            b.units = raw_units
        result.warn(
            "values_scaled",
            f"SoilGrids stores {prop} in {raw_units}: divide by {factor} for {units}.",
            Severity.INFO,
            factor=factor,
        )
        return
    _divide(out, factor)
    for b in bands:
        b.units, b.divided_by = units, float(factor)
    result.warn(
        "converted_units",
        f"Values were divided by {factor}: SoilGrids stores {prop} in {raw_units}; the file "
        f"holds {units} (Float32).",
        Severity.INFO,
        factor=factor,
    )


def factor_of(prop: str) -> int:
    """The SoilGrids conversion factor of a property (divide stored values by it)."""
    return int(SOILGRIDS_UNITS[prop][1])


def _divide(path: str, factor: float) -> None:
    """Rewrite a GeoTIFF as Float32 values / factor, keeping nodata."""
    import numpy as np
    from osgeo import gdal

    src = gdal.Open(path)
    tmp = path + ".tmp.tif"
    drv = gdal.GetDriverByName("GTiff")
    dst = drv.Create(
        tmp,
        src.RasterXSize,
        src.RasterYSize,
        src.RasterCount,
        gdal.GDT_Float32,
        ["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"],
    )
    dst.SetGeoTransform(src.GetGeoTransform())
    dst.SetProjection(src.GetProjection())
    for i in range(1, src.RasterCount + 1):
        sb, db = src.GetRasterBand(i), dst.GetRasterBand(i)
        a = sb.ReadAsArray().astype(np.float64)
        nd = sb.GetNoDataValue()
        out = (a / factor).astype(np.float32)
        if nd is not None:
            out[a == nd] = nd
            db.SetNoDataValue(nd)
        db.WriteArray(out)
    dst = None
    src = None
    Path(tmp).replace(path)


def value_checks(path: str, result: ToolResult[Any]) -> None:
    """Flag values that cannot be the data at this grid: constant, or repeated in blocks.

    Measured on Esri's Terrain3D: its advertised 0.6 m pixel is the finest level of a global
    mosaic, and over the Himalaya exportImage returned one value for a 10 km window. A source
    coarser than the requested grid shows as runs of identical neighbours.
    """
    import numpy as np
    from osgeo import gdal

    ds = gdal.Open(path)
    for i in range(1, ds.RasterCount + 1):
        band = ds.GetRasterBand(i)
        a = band.ReadAsArray()
        nd = band.GetNoDataValue()
        valid = np.ones(a.shape, bool) if nd is None else a != nd
        if np.issubdtype(a.dtype, np.floating):
            valid &= np.isfinite(a)
        n = int(valid.sum())
        if n < 4:
            continue
        values = a[valid]
        if np.all(values == values[0]):
            result.warn(
                "constant_values",
                f"Band {i} has one value ({float(values[0]):g}) over all {n:,} valid pixels. The "
                "service's data here is far coarser than its advertised pixel size, or it is not "
                "returning real values; do not use it for measurement.",
                Severity.CRITICAL,
                band=i,
            )
            result.complete = False
            continue
        pairs = valid[:, 1:] & valid[:, :-1]
        if pairs.sum() < 100:
            continue
        same = float((a[:, 1:] == a[:, :-1])[pairs].mean())
        if same > 0.9:
            block = 1 / max(1 - same, 1e-9)
            result.warn(
                "blocky_values",
                f"Band {i}: {100 * same:.0f} % of neighbouring pixels are identical, as if each "
                f"source cell spans about {block:.0f} pixels. The data is coarser than this grid "
                "(or largely flat/classified); check before measuring gradients or areas.",
                Severity.WARNING,
                band=i,
                identical_neighbours=round(same, 3),
            )


# ----------------------------------------------------------------------------------------
# ArcGIS ImageServer
# ----------------------------------------------------------------------------------------

#: ImageServer pixel types and their GDAL names (for checks).
PIXEL_TYPES = {
    "U1": "Byte",
    "U2": "Byte",
    "U4": "Byte",
    "U8": "Byte",
    "S8": "Int8",
    "U16": "UInt16",
    "S16": "Int16",
    "U32": "UInt32",
    "S32": "Int32",
    "F32": "Float32",
    "F64": "Float64",
}


def image_service(url: str) -> dict[str, Any]:
    """The ImageServer's JSON description."""
    base = url.split("?", 1)[0].rstrip("/")
    if not base.endswith("/ImageServer"):
        raise ToolError(
            "Give the URL of an ArcGIS ImageServer (ending in /ImageServer).",
            code="invalid_arguments",
        )
    data, _ = fetch(base + "?f=json")
    try:
        info = json.loads(data)
    except ValueError as e:
        raise ToolError("The service did not return JSON.", code="service_error") from e
    if "error" in info:
        raise ToolError(
            f"The service refused: {_exception_text(data.decode('utf-8', 'replace'))}",
            code="service_error",
            hint="The service may need a token (not supported yet).",
        )
    return dict(info)


def _image_grid(info: dict[str, Any]) -> tuple[Any, Grid, str]:
    """The ImageServer's native CRS, grid and spatial reference parameter."""
    from qgis.core import QgsCoordinateReferenceSystem

    ext = info.get("extent") or {}
    sr = ext.get("spatialReference") or info.get("spatialReference") or {}
    wkid = sr.get("latestWkid") or sr.get("wkid")
    native = QgsCoordinateReferenceSystem()
    if wkid:
        native = QgsCoordinateReferenceSystem(f"EPSG:{wkid}")
        if not native.isValid():
            native = QgsCoordinateReferenceSystem(f"ESRI:{wkid}")
    if not native.isValid() and sr.get("wkt"):
        native = QgsCoordinateReferenceSystem.fromWkt(sr["wkt"])
    if not native.isValid():
        raise ToolError(
            f"The service's spatial reference {sr} is unknown to PROJ.", code="unknown_crs"
        )
    dx, dy = float(info["pixelSizeX"]), float(info["pixelSizeY"])
    grid = Grid(
        x0=float(ext["xmin"]),
        y0=float(ext["ymax"]),
        dx=dx,
        dy=dy,
        width=round((ext["xmax"] - ext["xmin"]) / dx),
        height=round((ext["ymax"] - ext["ymin"]) / dy),
    )
    sref = str(wkid) if wkid else json.dumps({"wkt": sr.get("wkt")})
    return native, grid, sref


def _image_nodata(info: dict[str, Any], given: float | None) -> float | None:
    if given is not None:
        return given
    values = info.get("noDataValues")
    if isinstance(values, list) and values and values[0] is not None:
        return float(values[0])
    single = info.get("noDataValue")
    return float(single) if single is not None else None


def _export_tile(
    base: str,
    grid: Grid,
    win: tuple[int, int, int, int],
    *,
    fixed: dict[str, str],
    native: Any,
    out: str,
) -> None:
    """Fetch one native-grid tile with ``exportImage`` into ``out`` and verify it."""
    xmin, ymin, xmax, ymax = grid.bounds(*win)
    params = {
        **fixed,
        "bbox": f"{_n(xmin)},{_n(ymin)},{_n(xmax)},{_n(ymax)}",
        "size": f"{win[2] - win[0]},{win[3] - win[1]}",
    }
    reply, _ = fetch(_url(base + "/exportImage", params))
    try:
        meta = json.loads(reply)
    except ValueError:
        meta = {}
    if "error" in meta or "href" not in meta:
        text = _exception_text(reply.decode("utf-8", "replace"))
        if "renderingRule" in fixed and "client function" in text.lower():
            raise ToolError(
                "The service applies a raster function by default and does not allow asking for "
                "raw values (renderingRule None is refused), so its pixels are processed, not "
                "the source values.",
                code="raw_values_unavailable",
                hint="Use the data provider's download service, or accept processed values by "
                "loading it with layers.add_web service=arcgis_map for display only.",
            )
        raise ToolError(f"exportImage failed: {text}", code="service_error")
    body, _ = fetch(meta["href"])
    Path(out).write_bytes(body)
    _georef(out, meta, native)
    problem = check_tile(out, grid, win)
    if problem:
        raise ToolError(
            f"The service did not return its native grid: {problem}.",
            code="resampled_by_server",
            details={"tile": list(win)},
        )


def download_image(
    url: str,
    aoi: tuple[float, float, float, float],
    aoi_crs: Any,
    out: str,
    *,
    bands: list[int] | None = None,
    nodata: float | None = None,
    mosaic_rule: dict[str, Any] | None = None,
    pixel_size: float | None = None,
    max_tile: int | None = None,
) -> ToolResult[CoverageDownload]:
    """Download pixel values from an ImageServer on its grid (``web.download_coverage``).

    ``pixel_size`` asks for a coarser grid aligned to the service's origin: the server then
    picks the nearest native pixel for each cell (a sample, not an average).
    """
    from osgeo import gdal
    from qgis.core import QgsCoordinateTransform, QgsProject, QgsRectangle

    result: ToolResult[CoverageDownload] = ToolResult()
    base = url.split("?", 1)[0].rstrip("/")
    info = image_service(base)
    native, grid, sref = _image_grid(info)
    if pixel_size is not None:
        if pixel_size <= 0:
            raise ToolError("pixel_size must be positive.", code="invalid_arguments")
        if pixel_size < grid.dx * 0.999:
            raise ToolError(
                f"pixel_size {pixel_size:g} is finer than the service's {grid.dx:g}; finer "
                "pixels would only repeat values.",
                code="invalid_arguments",
            )
        span_x, span_y = grid.dx * grid.width, grid.dy * grid.height
        grid = Grid(
            x0=grid.x0,
            y0=grid.y0,
            dx=pixel_size,
            dy=pixel_size,
            width=math.ceil(span_x / pixel_size),
            height=math.ceil(span_y / pixel_size),
        )
        result.warn(
            "sampled_coarser",
            f"Pixels of {pixel_size:g} are nearest-neighbour samples of the service's "
            f"{float(info['pixelSizeX']):g} data, not averages. For mean values, download at "
            "native size and aggregate.",
            Severity.WARNING,
        )
    data_type = str(info.get("serviceDataType", ""))
    if "RGB" in data_type:
        result.warn(
            "service_rgb",
            f"The service's data type is {data_type}: its pixels may be display colours rather "
            "than measurements.",
            Severity.WARNING,
        )
    rect = QgsCoordinateTransform(aoi_crs, native, QgsProject.instance()).transformBoundingBox(
        QgsRectangle(*aoi)
    )
    win = grid.window(rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
    npix = (win[2] - win[0]) * (win[3] - win[1])
    if npix > MAX_PIXELS:
        raise ToolError(
            f"The AOI covers {npix:,} native pixels (limit {MAX_PIXELS:,}).",
            code="too_large",
            hint="Use a smaller AOI.",
        )
    limit = min(int(info.get("maxImageWidth") or 4000), int(info.get("maxImageHeight") or 4000))
    pixel_type = str(info.get("pixelType") or "")
    nd = _image_nodata(info, nodata)
    fixed = {
        "bboxSR": sref,
        "imageSR": sref,
        "format": "tiff",
        "interpolation": "RSP_NearestNeighbor",
        "f": "json",
    }
    # The service applies its first raster function by default; ask for none unless that
    # already is "None" (some services refuse any client-side rendering rule).
    functions = [str(f.get("name", "")) for f in info.get("rasterFunctionInfos") or []]
    if functions and functions[0].lower() != "none":
        fixed["renderingRule"] = json.dumps({"rasterFunction": "None"})
    if pixel_type:
        fixed["pixelType"] = pixel_type
    if bands:
        fixed["bandIds"] = ",".join(str(b) for b in bands)
    if mosaic_rule:
        fixed["mosaicRule"] = json.dumps(mosaic_rule)
    if nd is not None:
        fixed["noData"] = _n(nd)
    parts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="mcp-for-qgis-ims-") as tmp:
        for i, t in enumerate(tiles(*win, min(max_tile or limit, limit))):
            part = str(Path(tmp) / f"t{i}.tif")
            _export_tile(base, grid, t, fixed=fixed, native=native, out=part)
            parts.append(part)
        band_infos = _merge(parts, out, native, nd)
    ds = gdal.Open(out)
    _image_checks(ds, info, bands=bands, mosaic_rule=mosaic_rule, result=result)
    value_checks(out, result)
    names = [str(n) for n in info.get("bandNames") or []]
    for b, idx in zip(band_infos, bands or list(range(len(names))), strict=False):
        if idx < len(names):
            b.name = names[idx]
    gt = ds.GetGeoTransform()
    result.data = CoverageDownload(
        path=out,
        service="arcgis_image",
        coverage=str(info.get("name") or base.rsplit("/", 2)[-2]),
        version=str(info.get("currentVersion", "")),
        crs=sref if not sref.startswith("{") else "wkt",
        crs_resolved=native.authid() or native.description(),
        pixel_size=[grid.dx, grid.dy],
        width=ds.RasterXSize,
        height=ds.RasterYSize,
        extent=[gt[0], gt[3] + gt[5] * ds.RasterYSize, gt[0] + gt[1] * ds.RasterXSize, gt[3]],
        bands=band_infos,
        values="raw",
        requests=len(parts),
        native_grid=True,
        size_bytes=Path(out).stat().st_size,
    )
    return result


def _image_checks(
    ds: Any,
    info: dict[str, Any],
    *,
    bands: list[int] | None,
    mosaic_rule: dict[str, Any] | None,
    result: ToolResult[Any],
) -> None:
    """Compare the file with the service description: pixel type, bands, mosaic."""
    from osgeo import gdal

    pixel_type = str(info.get("pixelType") or "")
    got = gdal.GetDataTypeName(ds.GetRasterBand(1).DataType)
    if pixel_type in PIXEL_TYPES and got != PIXEL_TYPES[pixel_type]:
        result.warn(
            "pixel_type_changed",
            f"The service's pixel type is {pixel_type} but the file holds {got}.",
            Severity.WARNING,
        )
    expected = len(bands) if bands else int(info.get("bandCount") or ds.RasterCount)
    if ds.RasterCount != expected:
        result.warn(
            "band_count", f"Expected {expected} bands, got {ds.RasterCount}.", Severity.WARNING
        )
    mosaic = info.get("defaultMosaicMethod")
    if mosaic and not mosaic_rule:
        result.warn(
            "mosaic_default",
            f"This is a mosaic of source images, reprojected by the server to its grid "
            f"(nearest neighbour, as requested); its pixel size is the finest in the mosaic and "
            f"local sources may be coarser. Pixels come from its default mosaic method "
            f"({mosaic}); pass mosaic_rule to pin which images are used, so the result can be "
            "reproduced.",
            Severity.INFO,
        )
    result.warn(
        "units_unknown",
        "ImageServer values are as stored by the service; check its description for units, "
        "scale factors and nodata before measuring.",
        Severity.INFO,
    )


def _georef(path: str, meta: dict[str, Any], crs: Any) -> None:
    """Give a returned TIFF the extent exportImage reported, if it has no georeferencing."""
    from osgeo import gdal

    ds = gdal.Open(path, gdal.GA_Update)
    gt = ds.GetGeoTransform(can_return_null=True)
    if gt is None or gt == (0.0, 1.0, 0.0, 0.0, 0.0, 1.0):
        e = meta["extent"]
        w, h = ds.RasterXSize, ds.RasterYSize
        ds.SetGeoTransform(
            [e["xmin"], (e["xmax"] - e["xmin"]) / w, 0, e["ymax"], 0, -(e["ymax"] - e["ymin"]) / h]
        )
        ds.SetProjection(crs.toWkt())
    ds = None
