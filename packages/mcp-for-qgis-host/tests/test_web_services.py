# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Web services: native-grid downloads (WCS, ImageServer) and display layers.

Local fake servers reproduce, on demand, the failures measured on live services
(docs/research/web-services-research.md): server-side resampling, half-pixel shifts, nodata
written as 0 without a tag, lat/lon axis order, unknown CRS codes, constant replies, and OGC
API Features paging that stops early. Live checks run with MCP_FOR_QGIS_NETWORK_TESTS=1.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

# Source grid: 300 x 200 Int16 in UTM 44N, 100 m pixels; a nodata block in the top-left.
X0, Y0, PX, W, H = 300000.0, 3400000.0, 100.0, 300, 200
NODATA = -32768


def ok(result: dict[str, Any]) -> Any:
    assert result["is_error"] is False, result
    return result["data"]


def codes(result: Any) -> dict[str, str]:
    warnings = result["warnings"] if isinstance(result, dict) else result.warnings
    return {
        (w["code"] if isinstance(w, dict) else w.code): (
            w["severity"] if isinstance(w, dict) else w.severity.value
        )
        for w in warnings
    }


def _source(path: str, epsg: int, x0: float, y0: float, px: float) -> Any:
    import numpy as np
    from osgeo import gdal, osr

    ds = gdal.GetDriverByName("GTiff").Create(path, W, H, 1, gdal.GDT_Int16)
    ds.SetGeoTransform([x0, px, 0, y0, 0, -px])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    ds.SetProjection(srs.ExportToWkt())
    rows, cols = np.mgrid[0:H, 0:W]
    a = ((rows * 37 + cols * 11) % 30000 + 1).astype(np.int16)  # every pixel distinct locally
    a[:20, :20] = NODATA
    b = ds.GetRasterBand(1)
    b.WriteArray(a)
    b.SetNoDataValue(NODATA)
    ds = None
    return a


class Fake:
    """State of the fake servers (what to break)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.mode = "faithful"
        self.nil_20 = True
        self.srs_code = "32644"
        self.max_image = 100
        self.oapif_total = 23
        self.oapif_stop_after = None  # page index after which "next" links stop
        self.oapif_report_total = True
        self.utm = str(root / "utm.tif")
        self.geo = str(root / "geo.tif")
        self.arr = _source(self.utm, 32644, X0, Y0, PX)
        self.arr_geo = _source(self.geo, 4326, 78.0, 31.0, 0.01)


def _window_tif(src: str, out: str, **kw: Any) -> bytes:
    from osgeo import gdal

    gdal.Translate(out, src, format="GTiff", **kw)
    data = Path(out).read_bytes()
    Path(out).unlink()
    return data


def _strip_nodata_as_zero(data: bytes, tmp: str) -> bytes:
    import numpy as np
    from osgeo import gdal

    Path(tmp).write_bytes(data)
    ds = gdal.Open(tmp, gdal.GA_Update)
    b = ds.GetRasterBand(1)
    a = b.ReadAsArray()
    a[a == NODATA] = 0
    b.DeleteNoDataValue()
    b.WriteArray(a)
    ds = None
    out = Path(tmp).read_bytes()
    Path(tmp).unlink()
    del np
    return out


def _shift_half_pixel(data: bytes, tmp: str, px: float) -> bytes:
    from osgeo import gdal

    Path(tmp).write_bytes(data)
    ds = gdal.Open(tmp, gdal.GA_Update)
    gt = list(ds.GetGeoTransform())
    gt[0] += px / 2
    ds.SetGeoTransform(gt)
    ds = None
    out = Path(tmp).read_bytes()
    Path(tmp).unlink()
    return out


def _describe_20(f: Fake, geo: bool) -> str:
    if geo:  # EPSG:4326 in lat/lon axis order, origin at the pixel centre
        srs, labels = "http://www.opengis.net/def/crs/EPSG/0/4326", "Lat Long"
        lower, upper = f"{31.0 - H * 0.01} 78.0", f"31.0 {78.0 + W * 0.01}"
        origin = f"{31.0 - 0.005} {78.0 + 0.005}"
        offsets = ("0 0.01", "-0.01 0")
        hi = f"{W - 1} {H - 1}"
        # grid axis 0 runs east (offset 0 0.01 in lat/lon order)
    else:
        srs, labels = f"http://www.opengis.net/def/crs/EPSG/0/{f.srs_code}", "E N"
        lower, upper = f"{X0} {Y0 - H * PX}", f"{X0 + W * PX} {Y0}"
        origin = f"{X0 + PX / 2} {Y0 - PX / 2}"
        offsets = (f"{PX} 0", f"0 {-PX}")
        hi = f"{W - 1} {H - 1}"
    nil = (
        f"<swe:nilValues><swe:NilValues><swe:nilValue>{NODATA}</swe:nilValue></swe:NilValues></swe:nilValues>"
        if f.nil_20
        else "<swe:nilValues/>"
    )
    return f"""<?xml version="1.0"?>
<wcs:CoverageDescriptions xmlns:wcs="http://www.opengis.net/wcs/2.0" xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:gmlcov="http://www.opengis.net/gmlcov/1.0" xmlns:swe="http://www.opengis.net/swe/2.0">
 <wcs:CoverageDescription gml:id="c">
  <gml:boundedBy><gml:Envelope srsName="{srs}" axisLabels="{labels}" srsDimension="2">
   <gml:lowerCorner>{lower}</gml:lowerCorner><gml:upperCorner>{upper}</gml:upperCorner></gml:Envelope></gml:boundedBy>
  <wcs:CoverageId>c</wcs:CoverageId>
  <gml:domainSet><gml:RectifiedGrid dimension="2" gml:id="g">
   <gml:limits><gml:GridEnvelope><gml:low>0 0</gml:low><gml:high>{hi}</gml:high></gml:GridEnvelope></gml:limits>
   <gml:axisLabels>{labels}</gml:axisLabels>
   <gml:origin><gml:Point gml:id="o"><gml:pos>{origin}</gml:pos></gml:Point></gml:origin>
   <gml:offsetVector>{offsets[0]}</gml:offsetVector><gml:offsetVector>{offsets[1]}</gml:offsetVector>
  </gml:RectifiedGrid></gml:domainSet>
  <gmlcov:rangeType><swe:DataRecord><swe:field name="elev"><swe:Quantity>{nil}<swe:uom code="m"/></swe:Quantity></swe:field></swe:DataRecord></gmlcov:rangeType>
  <wcs:ServiceParameters><wcs:nativeFormat>image/tiff</wcs:nativeFormat></wcs:ServiceParameters>
 </wcs:CoverageDescription>
</wcs:CoverageDescriptions>"""  # noqa: E501


def _describe_10(f: Fake) -> str:  # MapServer style: origin at the pixel corner
    return f"""<?xml version="1.0"?>
<CoverageDescription xmlns="http://www.opengis.net/wcs" xmlns:gml="http://www.opengis.net/gml" version="1.0.0">
 <CoverageOffering><name>c</name><label>c</label>
  <domainSet><spatialDomain>
   <gml:Envelope srsName="EPSG:{f.srs_code}"><gml:pos>{X0} {Y0 - H * PX}</gml:pos><gml:pos>{X0 + W * PX} {Y0}</gml:pos></gml:Envelope>
   <gml:RectifiedGrid dimension="2"><gml:limits><gml:GridEnvelope><gml:low>0 0</gml:low><gml:high>{W - 1} {H - 1}</gml:high></gml:GridEnvelope></gml:limits>
    <gml:axisName>x</gml:axisName><gml:axisName>y</gml:axisName>
    <gml:origin><gml:pos>{X0} {Y0}</gml:pos></gml:origin>
    <gml:offsetVector>{PX} 0</gml:offsetVector><gml:offsetVector>0 {-PX}</gml:offsetVector></gml:RectifiedGrid>
  </spatialDomain></domainSet>
  <rangeSet><RangeSet><name>r</name><label>r</label><nullValues><singleValue>{NODATA}</singleValue></nullValues></RangeSet></rangeSet>
  <supportedCRSs><requestResponseCRSs>EPSG:{f.srs_code}</requestResponseCRSs><nativeCRSs>EPSG:{f.srs_code}</nativeCRSs></supportedCRSs>
  <supportedFormats><formats>GeoTIFF</formats></supportedFormats>
 </CoverageOffering>
</CoverageDescription>"""  # noqa: E501


class Handler(BaseHTTPRequestHandler):
    fake: Fake

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, body: bytes | str, ctype: str, code: int = 200) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        f = self.fake
        url = urllib.parse.urlparse(self.path)
        q = {k.upper(): v for k, v in urllib.parse.parse_qsl(url.query)}
        raw = urllib.parse.parse_qs(url.query)
        tmp = str(f.root / f"r{threading.get_ident()}.tif")
        if url.path.startswith("/wcs"):
            geo = url.path.endswith("geo")
            req = q.get("REQUEST", "").lower()
            ver = q.get("VERSION", "2.0.1")
            if req == "getcapabilities":
                if ver.startswith("2"):
                    body = '<wcs:Capabilities xmlns:wcs="http://www.opengis.net/wcs/2.0"><wcs:Contents><wcs:CoverageSummary><wcs:CoverageId>c</wcs:CoverageId></wcs:CoverageSummary></wcs:Contents></wcs:Capabilities>'
                else:
                    body = '<WCS_Capabilities xmlns="http://www.opengis.net/wcs" version="1.0.0"><ContentMetadata><CoverageOfferingBrief><name>c</name><label>c</label></CoverageOfferingBrief></ContentMetadata></WCS_Capabilities>'  # noqa: E501
                return self._send(body, "text/xml")
            if req == "describecoverage":
                body = _describe_20(f, geo) if ver.startswith("2") else _describe_10(f)
                return self._send(body, "text/xml")
            if req == "getcoverage":
                src = f.geo if geo else f.utm
                if ver.startswith("2"):
                    subsets = {}
                    for s in raw.get("SUBSET", []):
                        m = re.match(r"(\w+)\(([^,]+),([^)]+)\)", s)
                        assert m
                        subsets[m.group(1)] = (float(m.group(2)), float(m.group(3)))
                    if geo:
                        (ymin, ymax), (xmin, xmax) = subsets["Lat"], subsets["Long"]
                    else:
                        (xmin, xmax), (ymin, ymax) = subsets["E"], subsets["N"]
                    kw: dict[str, Any] = {"projWin": [xmin, ymax, xmax, ymin]}
                else:
                    xmin, ymin, xmax, ymax = (float(v) for v in q["BBOX"].split(","))
                    kw = {
                        "projWin": [xmin, ymax, xmax, ymin],
                        "width": int(q["WIDTH"]),
                        "height": int(q["HEIGHT"]),
                    }
                px = 0.01 if geo else PX
                if f.mode == "resample":
                    w = round((xmax - xmin) / px)
                    kw.update(width=max(w // 2, 1), height=max(round((ymax - ymin) / px) // 2, 1))
                data = _window_tif(src, tmp, **kw)
                if f.mode == "shift":  # pixel-centre vs pixel-corner confusion
                    data = _shift_half_pixel(data, tmp, px)
                if f.mode == "nodata_zero" and ver.startswith("2"):
                    data = _strip_nodata_as_zero(data, tmp)
                return self._send(data, "image/tiff")
        if url.path.startswith("/arcgis"):
            return self._arcgis(url.path, q, tmp)
        if url.path.startswith("/oapi"):
            return self._oapif(url.path, q)
        self._send("not found", "text/plain", 404)
        return None

    def _arcgis(self, path: str, q: dict[str, str], tmp: str) -> None:
        f = self.fake
        host = f"http://{self.headers['Host']}"
        if path.endswith("/ImageServer"):
            info = {
                "name": "T",
                "currentVersion": 11.1,
                "serviceDataType": "esriImageServiceDataTypeElevation",
                "pixelType": "S16",
                "bandCount": 1,
                "bandNames": ["elev"],
                "pixelSizeX": PX,
                "pixelSizeY": PX,
                "noDataValue": NODATA,
                "maxImageWidth": f.max_image,
                "maxImageHeight": f.max_image,
                "extent": {
                    "xmin": X0,
                    "ymin": Y0 - H * PX,
                    "xmax": X0 + W * PX,
                    "ymax": Y0,
                    "spatialReference": {"wkid": 32644},
                },
                "rasterFunctionInfos": [{"name": "None"}],
                "defaultMosaicMethod": "Center",
            }
            return self._send(json.dumps(info), "application/json")
        if path.endswith("/exportImage"):
            assert "renderingRule" not in q  # the service's default function is already None
            xmin, ymin, xmax, ymax = (float(v) for v in q["BBOX"].split(","))
            w, h = (int(v) for v in q["SIZE"].split(","))
            name = f"{abs(hash((xmin, ymin, w, h, f.mode)))}.tif"
            data = _window_tif(f.utm, tmp, projWin=[xmin, ymax, xmax, ymin], width=w, height=h)
            if f.mode == "constant":
                import numpy as np
                from osgeo import gdal

                Path(tmp).write_bytes(data)
                ds = gdal.Open(tmp, gdal.GA_Update)
                ds.GetRasterBand(1).WriteArray(np.full((h, w), 3556, np.int16))
                ds = None
                data = Path(tmp).read_bytes()
                Path(tmp).unlink()
            (f.root / name).write_bytes(data)
            meta = {
                "href": f"{host}/arcgis/file/{name}",
                "width": w,
                "height": h,
                "extent": {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax},
            }
            return self._send(json.dumps(meta), "application/json")
        if "/file/" in path:
            return self._send((f.root / path.rsplit("/", 1)[1]).read_bytes(), "image/tiff")
        return self._send("{}", "application/json", 404)

    def _oapif(self, path: str, q: dict[str, str]) -> None:
        f = self.fake
        base = f"http://{self.headers['Host']}/oapi"
        rest = path[len("/oapi") :].rstrip("/")
        if rest in ("", "/"):
            return self._send(
                json.dumps(
                    {
                        "links": [
                            {
                                "rel": "conformance",
                                "href": f"{base}/conformance",
                                "type": "application/json",
                            },
                            {
                                "rel": "data",
                                "href": f"{base}/collections",
                                "type": "application/json",
                            },
                            {
                                "rel": "service-desc",
                                "href": f"{base}/api",
                                "type": "application/vnd.oai.openapi+json;version=3.0",
                            },
                        ]
                    }
                ),
                "application/json",
            )
        if rest == "/api":
            return self._send(
                json.dumps(
                    {"openapi": "3.0.2", "info": {"title": "t", "version": "1"}, "paths": {}}
                ),
                "application/vnd.oai.openapi+json;version=3.0",
            )
        if rest == "/conformance":
            return self._send(
                json.dumps(
                    {
                        "conformsTo": [
                            "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/core",
                            "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/geojson",
                        ]
                    }
                ),
                "application/json",
            )
        coll = {
            "id": "pts",
            "title": "Points",
            "itemType": "feature",
            "extent": {"spatial": {"bbox": [[78, 30, 79, 31]]}},
            "links": [
                {
                    "rel": "items",
                    "href": f"{base}/collections/pts/items",
                    "type": "application/geo+json",
                }
            ],
        }
        if rest == "/collections":
            return self._send(json.dumps({"collections": [coll], "links": []}), "application/json")
        if rest == "/collections/pts":
            return self._send(json.dumps(coll), "application/json")
        if rest == "/collections/pts/items":
            limit = min(int(q.get("LIMIT", "5")), 5)  # the server caps pages at 5
            offset = int(q.get("OFFSET", "0"))
            ids = range(offset, min(offset + limit, f.oapif_total))
            feats = [
                {
                    "type": "Feature",
                    "id": i,
                    "properties": {"n": i},
                    "geometry": {"type": "Point", "coordinates": [78 + i * 0.01, 30.5]},
                }
                for i in ids
            ]
            page = {"type": "FeatureCollection", "features": feats, "numberReturned": len(feats)}
            if f.oapif_report_total:
                page["numberMatched"] = f.oapif_total
            more = offset + limit < f.oapif_total
            if f.oapif_stop_after is not None and offset // 5 >= f.oapif_stop_after:
                more = False
            page["links"] = (
                [
                    {
                        "rel": "next",
                        "type": "application/geo+json",
                        "href": f"{base}/collections/pts/items"
                        f"?limit={limit}&offset={offset + limit}",
                    }
                ]
                if more
                else []
            )
            return self._send(json.dumps(page), "application/geo+json")
        return self._send("{}", "application/json", 404)


@pytest.fixture(scope="module")
def server(qgis_app: Any) -> Iterator[tuple[str, Fake]]:
    root = Path(tempfile.mkdtemp(prefix="mcp-for-qgis-fake-web-"))
    fake = Fake(root)
    handler = type("H", (Handler,), {"fake": fake})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", fake
    httpd.shutdown()
    import shutil

    shutil.rmtree(root, ignore_errors=True)


@pytest.fixture
def fake(server: tuple[str, Fake]) -> tuple[str, Fake]:
    url, f = server
    f.mode, f.nil_20, f.srs_code = "faithful", True, "32644"
    f.oapif_stop_after, f.oapif_report_total = None, True
    return url, f


def _utm() -> Any:
    from qgis.core import QgsCoordinateReferenceSystem

    return QgsCoordinateReferenceSystem("EPSG:32644")


def _read(path: str) -> tuple[Any, tuple[float, ...], float | None]:
    from osgeo import gdal

    ds = gdal.Open(path)
    return ds.ReadAsArray(), ds.GetGeoTransform(), ds.GetRasterBand(1).GetNoDataValue()


# AOI in UTM that cuts pixels: columns 5.5..60.2, rows 3.3..40.8 -> window 5..61 x 3..41
AOI = (X0 + 5.5 * PX, Y0 - 40.8 * PX, X0 + 60.2 * PX, Y0 - 3.3 * PX)


def test_grid_window_snaps_outward() -> None:
    from mcp_for_qgis_host.coverage import Grid, tiles

    g = Grid(x0=X0, y0=Y0, dx=PX, dy=PX, width=W, height=H)
    assert g.window(*AOI) == (5, 3, 61, 41)
    assert g.bounds(5, 3, 61, 41) == (X0 + 500, Y0 - 4100, X0 + 6100, Y0 - 300)
    assert len(tiles(5, 3, 61, 41, 20)) == 3 * 2
    assert g.window(X0 - 1e6, Y0 - 1e6, X0 + 1e6, Y0 + 1e6) == (0, 0, W, H)


@pytest.mark.parametrize("version", ["2.0.1", "1.0.0"])
def test_wcs_download_is_the_source_grid(
    fake: tuple[str, Fake], tmp_path: Path, version: str
) -> None:
    from mcp_for_qgis_host import coverage

    url, f = fake
    out = str(tmp_path / "c.tif")
    res = coverage.download_wcs(f"{url}/wcs", "c", AOI, _utm(), out, version=version)  # type: ignore[arg-type]
    a, gt, nd = _read(out)
    assert gt == (X0 + 500, PX, 0.0, Y0 - 300, 0.0, -PX)
    assert (a == f.arr[3:41, 5:61]).all() and nd == NODATA
    assert res.data is not None and res.data.version == version and res.data.native_grid


def test_wcs_tiles_are_merged_exactly(fake: tuple[str, Fake], tmp_path: Path) -> None:
    from mcp_for_qgis_host import coverage

    url, f = fake
    out = str(tmp_path / "c.tif")
    res = coverage.download_wcs(f"{url}/wcs", "c", AOI, _utm(), out, max_tile=17)
    a, _gt, _ = _read(out)
    assert res.data is not None and res.data.requests == 4 * 3
    assert (a == f.arr[3:41, 5:61]).all()


def test_wcs_auto_uses_10_when_only_10_declares_nodata(
    fake: tuple[str, Fake], tmp_path: Path
) -> None:
    from mcp_for_qgis_host import coverage

    url, f = fake
    f.nil_20, f.mode = False, "nodata_zero"  # SoilGrids: 2.0 writes nodata as untagged 0
    auto = coverage.download_wcs(
        f"{url}/wcs", "c", (X0, Y0 - 3000, X0 + 3000, Y0), _utm(), str(tmp_path / "a.tif")
    )
    a, _gt, nd = _read(str(tmp_path / "a.tif"))
    assert auto.data is not None and auto.data.version == "1.0.0"
    assert nd == NODATA and (a[:20, :20] == NODATA).all()
    forced = coverage.download_wcs(
        f"{url}/wcs",
        "c",
        (X0, Y0 - 3000, X0 + 3000, Y0),
        _utm(),
        str(tmp_path / "b.tif"),
        version="2.0.1",
    )
    assert codes(forced)["nodata_unknown"] == "warning"
    fixed = coverage.download_wcs(
        f"{url}/wcs",
        "c",
        (X0, Y0 - 3000, X0 + 3000, Y0),
        _utm(),
        str(tmp_path / "c.tif"),
        version="2.0.1",
        nodata=0,
    )
    assert "nodata_unknown" not in codes(fixed) and _read(str(tmp_path / "c.tif"))[2] == 0


@pytest.mark.parametrize(("mode", "what"), [("resample", "resampled"), ("shift", "shifted")])
def test_wcs_refuses_replies_off_the_native_grid(
    fake: tuple[str, Fake], tmp_path: Path, mode: str, what: str
) -> None:
    from mcp_for_qgis_host import coverage
    from mcp_for_qgis_protocol import ToolError

    url, f = fake
    f.mode = mode
    with pytest.raises(ToolError) as e:
        coverage.download_wcs(
            f"{url}/wcs", "c", AOI, _utm(), str(tmp_path / "c.tif"), version="2.0.1"
        )
    assert e.value.code == "resampled_by_server" and what in e.value.message


def test_wcs_lat_lon_axis_order(fake: tuple[str, Fake], tmp_path: Path) -> None:
    from qgis.core import QgsCoordinateReferenceSystem

    from mcp_for_qgis_host import coverage

    url, f = fake
    out = str(tmp_path / "g.tif")
    wgs = QgsCoordinateReferenceSystem("EPSG:4326")
    res = coverage.download_wcs(
        f"{url}/wcsgeo", "c", (78.1, 30.5, 78.4, 30.9), wgs, out, version="2.0.1"
    )
    a, gt, _ = _read(out)
    assert res.data is not None and res.data.crs_resolved == "EPSG:4326"
    assert gt[0] == pytest.approx(78.1) and gt[3] == pytest.approx(30.9)
    assert (a == f.arr_geo[10:50, 10:40]).all()


def test_wcs_unknown_crs_codes(fake: tuple[str, Fake], tmp_path: Path) -> None:
    from mcp_for_qgis_host import coverage
    from mcp_for_qgis_protocol import ToolError

    url, f = fake
    f.srs_code = "152160"  # ISRIC's pseudo-code: resolved to ESRI:54052 with a note
    res = coverage.download_wcs(
        f"{url}/wcs", "c", AOI, _utm(), str(tmp_path / "a.tif"), crs="EPSG:32644"
    )
    assert res.data is not None and res.data.crs_resolved == "EPSG:32644"
    assert coverage.resolve_crs("EPSG:152160", None)[0].authid() == "ESRI:54052"
    f.srs_code = "999999"
    with pytest.raises(ToolError) as e:
        coverage.download_wcs(f"{url}/wcs", "c", AOI, _utm(), str(tmp_path / "b.tif"))
    assert e.value.code == "unknown_crs"


def test_imageserver_tiles_on_its_grid(fake: tuple[str, Fake], tmp_path: Path) -> None:
    from mcp_for_qgis_host import coverage

    url, f = fake
    aoi = (X0 + 10 * PX, Y0 - 160 * PX, X0 + 250 * PX, Y0 - 5 * PX)
    res = coverage.download_image(
        f"{url}/arcgis/rest/services/T/ImageServer", aoi, _utm(), str(tmp_path / "i.tif")
    )
    a, gt, nd = _read(str(tmp_path / "i.tif"))
    assert res.data is not None and res.data.requests == 3 * 2  # 240 x 155 px in 100 px tiles
    assert gt == (X0 + 1000, PX, 0.0, Y0 - 500, 0.0, -PX) and nd == NODATA
    assert (a == f.arr[5:160, 10:250]).all()
    assert res.data.bands[0].name == "elev"
    assert codes(res)["mosaic_default"] == "info"


def test_imageserver_constant_reply_is_critical(fake: tuple[str, Fake], tmp_path: Path) -> None:
    from mcp_for_qgis_host import coverage

    url, f = fake
    f.mode = "constant"  # what Terrain3D returned over the Himalaya
    res = coverage.download_image(
        f"{url}/arcgis/rest/services/T/ImageServer",
        (X0 + 3000, Y0 - 9000, X0 + 9000, Y0 - 3000),
        _utm(),
        str(tmp_path / "k.tif"),
        pixel_size=300,
    )
    assert codes(res)["constant_values"] == "critical" and res.complete is False
    assert codes(res)["sampled_coarser"] == "warning"


def test_download_tool_arguments(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    url, _f = fake
    call = registry.call
    listed = call(
        "web.download_coverage",
        {
            "service": "wcs",
            "url": f"{url}/wcs",
            "path": str(tmp_path / "x.tif"),
            "bbox": [0, 0, 1, 1],
        },
    )
    assert listed["error"]["code"] == "invalid_arguments"
    assert listed["error"]["details"]["coverages"] == [{"id": "c", "title": ""}]
    rel = call(
        "web.download_coverage",
        {
            "service": "wcs",
            "url": f"{url}/wcs",
            "path": "x.tif",
            "coverage_id": "c",
            "bbox": [0, 0, 1, 1],
        },
    )
    assert rel["error"]["code"] == "invalid_arguments"
    args = {
        "service": "wcs",
        "url": f"{url}/wcs",
        "coverage_id": "c",
        "path": str(tmp_path / "c.tif"),
        "bbox": list(AOI),
        "aoi_crs": "EPSG:32644",
    }
    data = ok(call("web.download_coverage", args))
    assert data["width"] == 56 and data["height"] == 38 and data["layer"] == "c"
    assert call("web.download_coverage", args)["error"]["code"] == "already_exists"
    off = call("web.download_coverage", {**args, "bbox": [1, 1, 2, 2], "overwrite": True})
    assert off["error"]["code"] == "no_overlap"


def test_oapif_completeness(fake: tuple[str, Fake], registry: Any, project: Any) -> None:
    url, f = fake
    args = {"service": "oapif", "url": f"{url}/oapi", "layer": "pts"}
    full = registry.call("layers.add_web", args)
    assert ok(full)["feature_count"] == 23 and codes(full)["oapif_complete"] == "info"
    f.oapif_stop_after = 2  # the server drops "next" after the third page: 15 of 23 features
    cut = registry.call("layers.add_web", args)
    assert codes(cut)["oapif_incomplete"] == "critical"
    f.oapif_stop_after, f.oapif_report_total = None, False
    unknown = registry.call("layers.add_web", args)
    assert codes(unknown)["count_unverified"] == "info"


# ----------------------------------------------------------------------------------------
# Live services
# ----------------------------------------------------------------------------------------

LIVE = pytest.mark.skipif(
    not os.environ.get("MCP_FOR_QGIS_NETWORK_TESTS"), reason="needs MCP_FOR_QGIS_NETWORK_TESTS=1"
)
SOILGRIDS = "https://maps.isric.org/mapserv?map=/map/phh2o.map"


@pytest.mark.network
@LIVE
def test_soilgrids_ph_over_mandakini_live(registry: Any, project: Any, tmp_path: Path) -> None:
    import numpy as np
    from osgeo import gdal

    data = ok(
        registry.call(
            "web.download_coverage",
            {
                "service": "wcs",
                "url": SOILGRIDS,
                "coverage_id": "phh2o_0-5cm_mean",
                "bbox": [78.8, 30.2, 79.5, 30.9],
                "path": str(tmp_path / "ph.tif"),
            },
        )
    )
    assert data["version"] == "1.0.0" and data["crs_resolved"] == "ESRI:54052"
    assert (data["width"], data["height"]) == (406, 313) and data["pixel_size"] == [250, 250]
    band = data["bands"][0]
    assert band["units"] == "pH" and band["nodata"] == NODATA
    a = gdal.Open(data["path"]).ReadAsArray()
    assert float(np.mean(a[a != NODATA])) == pytest.approx(5.96, abs=0.02)


@pytest.mark.network
@LIVE
def test_display_layers_live(registry: Any, project: Any) -> None:
    wcs = registry.call(
        "layers.add_web", {"service": "wcs", "url": SOILGRIDS, "layer": "phh2o_0-5cm_mean"}
    )
    assert ok(wcs)["crs"]["authid"] == "ESRI:54052" and codes(wcs)["display_only"] == "info"
    ams = registry.call(
        "layers.add_web",
        {
            "service": "arcgis_map",
            "url": "https://landsat2.arcgis.com/arcgis/rest/services/Landsat/MS/ImageServer",
        },
    )
    assert codes(ams)["display_only"] == "info"
    vt = registry.call(
        "layers.add_web",
        {
            "service": "vector_tiles",
            "url": "https://demotiles.maplibre.org/tiles/{z}/{x}/{y}.pbf",
            "style_url": "https://demotiles.maplibre.org/style.json",
        },
    )
    assert ok(vt)["kind"] == "vector_tile" and "style_not_applied" not in codes(vt)


# ----------------------------------------------------------------------------------------
# Service addresses and URL schemes
# ----------------------------------------------------------------------------------------

_CAPABILITIES = {
    "WMS": "<WMS_Capabilities><Capability><Layer><Name>dem</Name><Title>DEM</Title></Layer>"
    "</Capability></WMS_Capabilities>",
    "WFS": "<WFS_Capabilities><FeatureTypeList><FeatureType><Name>ns:roads</Name>"
    "<Title>Roads</Title></FeatureType></FeatureTypeList></WFS_Capabilities>",
    "WMTS": "<Capabilities><Contents><Layer><Identifier>dem</Identifier><Title>DEM</Title>"
    "<TileMatrixSetLink><TileMatrixSet>GoogleMapsCompatible</TileMatrixSet>"
    "</TileMatrixSetLink></Layer></Contents></Capabilities>",
}


@pytest.mark.parametrize(
    ("service", "layer"), [("wms", "dem"), ("wmts", "dem"), ("wfs", "ns:roads")]
)
def test_ows_layers_keep_the_servers_own_url_parameters(
    qgis_app: Any, monkeypatch: pytest.MonkeyPatch, service: str, layer: str
) -> None:
    """MapServer's map= and access tokens are part of the service's address."""
    from qgis.core import QgsDataSourceUri

    from mcp_for_qgis_host import web

    asked: list[str] = []

    def fake_fetch(url: str) -> bytes:
        asked.append(url)
        return _CAPABILITIES[service.upper()].encode()

    monkeypatch.setattr(web, "_fetch", fake_fetch)
    address = "https://example.org/cgi-bin/mapserv?map=/maps/dem.map&token=s3cr3t"
    plan = web.plan_web_layer(
        service,  # type: ignore[arg-type]
        address + "&SERVICE=WMS&REQUEST=GetCapabilities&LAYERS=other",
        layer=layer, crs=None, image_format=None, page_size=None, max_features=None,
    )  # fmt: skip
    assert asked
    for url in asked:
        query = dict(urllib.parse.parse_qsl(url.split("?", 1)[1]))
        assert query["map"] == "/maps/dem.map" and query["token"] == "s3cr3t"
        assert query["SERVICE"] == service.upper() and "LAYERS" not in query
        assert url.count("?") == 1
    if service == "wfs":
        assert f"url='{address}'" in plan.uri
    else:
        decoded = QgsDataSourceUri()
        decoded.setEncodedUri(plan.uri)
        assert decoded.param("url") == address
        assert decoded.param("layers") == layer
    assert web.service_base("https://example.org/wms?SERVICE=WMS") == "https://example.org/wms"


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.org/x", "/etc/passwd"])
def test_only_http_urls_are_fetched(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Links in a server's reply (STAC next, exportImage href) must not reach local files."""
    import urllib.request

    from mcp_for_qgis_host import coverage, stac, web
    from mcp_for_qgis_protocol import ToolError

    def no_open(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the URL was opened")

    monkeypatch.setattr(urllib.request, "urlopen", no_open)
    for call in (coverage.fetch, web._fetch, lambda u: stac._post(u, {})):
        with pytest.raises(ToolError) as err:
            call(url)
        assert err.value.code == "invalid_arguments"


def test_stac_next_link_to_a_local_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_for_qgis_host import stac
    from mcp_for_qgis_protocol import ToolError

    secret = tmp_path / "secret.json"
    secret.write_text('{"features": [{"id": "leaked"}], "links": []}')
    page = {"features": [{"id": "a"}], "links": [{"rel": "next", "href": secret.as_uri()}]}
    monkeypatch.setattr(stac, "_post", lambda url, body: page)
    with pytest.raises(ToolError, match="only http and https"):
        stac._page_all("https://example.org/stac", {}, 10)


def test_soilgrids_uncertainty_is_not_converted_as_the_property(tmp_path: Path) -> None:
    import numpy as np
    from osgeo import gdal

    from mcp_for_qgis_host import coverage
    from mcp_for_qgis_protocol import ToolResult

    base = "https://maps.isric.org/mapserv?map=/map/phh2o.map"
    out = str(tmp_path / "u.tif")
    seen = {}
    for name in ("phh2o_0-5cm_uncertainty", "phh2o_0-5cm_mean"):
        ds = gdal.GetDriverByName("GTiff").Create(out, 2, 2, 1, gdal.GDT_Int16)
        ds.GetRasterBand(1).WriteArray(np.full((2, 2), 30, np.int16))
        ds = None
        bands = [coverage.BandInfo("b1", None)]
        result: ToolResult[Any] = ToolResult()
        coverage._units(base, name, bands, values="physical", out=out, result=result)
        seen[name] = (bands[0], codes(result), float(gdal.Open(out).ReadAsArray()[0, 0]))
    band, warned, value = seen["phh2o_0-5cm_uncertainty"]
    assert value == 30.0  # as stored: not divided by pH's factor
    assert (band.units, band.divided_by) == (None, None)
    assert warned == {"units_uncertain": "warning"}
    band, warned, value = seen["phh2o_0-5cm_mean"]
    assert value == pytest.approx(3.0) and band.units == "pH" and "converted_units" in warned
