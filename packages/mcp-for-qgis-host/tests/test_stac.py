# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""STAC search and load.

The DN -> physical rules are tested per catalogue against the metadata each catalogue really
publishes (docs/research/web-services-research.md). A local fake STAC API with range-request
file serving checks paging, duplicates, AOI coverage, the mosaic, cloud masking, the grid and
the plausibility guard. Live checks (MCP_FOR_QGIS_NETWORK_TESTS=1) cross-check one Sentinel-2
acquisition across catalogues and load Landsat from Planetary Computer.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.parse
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.qgis

ES = "https://earth-search.aws.element84.com/v1"
PC = "https://planetarycomputer.microsoft.com/api/stac/v1"
CDSE = "https://stac.dataspace.copernicus.eu/v1"

# Two adjacent 10 m tiles in UTM 44N, 120 x 100 px each; SCL at 20 m.
X0, Y0, PX, W, H = 300000.0, 3400000.0, 10.0, 120, 100
CLOUD = (slice(40, 60), slice(40, 60))
S2_START = "2015-06-27T00:00:00Z"  # rows/cols at 10 m of the cloud block in tile 1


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


# ----------------------------------------------------------------------------------------
# Value rules (pure)
# ----------------------------------------------------------------------------------------


def _item(collection: str, **props: Any) -> dict[str, Any]:
    return {"id": "x", "collection": collection, "properties": props, "assets": {}}


RB_OFFSET = {"raster:bands": [{"scale": 0.0001, "offset": -0.1, "nodata": 0}]}


@pytest.mark.parametrize(
    ("url", "item", "key", "asset", "expect"),
    [
        # Earth Search v1 sentinel-2-l2a: harmonised pixels, metadata offset must be ignored.
        (
            ES,
            _item(
                "sentinel-2-l2a",
                **{"earthsearch:boa_offset_applied": True, "s2:processing_baseline": "05.09"},
            ),
            "red",
            RB_OFFSET,
            (0.0001, 0.0, "reflectance", True),
        ),
        # Earth Search, baseline 03.00: no offset in pixels or metadata.
        (
            ES,
            _item("sentinel-2-l2a", **{"s2:processing_baseline": "03.00"}),
            "red",
            {"raster:bands": [{"scale": 0.0001, "offset": 0, "nodata": 0}]},
            (0.0001, 0.0, "reflectance", False),
        ),
        # Earth Search collection 1: metadata is right.
        (ES, _item("sentinel-2-c1-l2a"), "red", RB_OFFSET, (0.0001, -0.1, "reflectance", False)),
        # Planetary Computer publishes nothing; baseline decides.
        (
            PC,
            _item("sentinel-2-l2a", **{"s2:processing_baseline": "05.10"}),
            "B04",
            {},
            (0.0001, -0.1, "reflectance", False),
        ),
        (
            PC,
            _item("sentinel-2-l2a", **{"s2:processing_baseline": "03.01"}),
            "B04",
            {},
            (0.0001, 0.0, "reflectance", False),
        ),
        # CDSE: flat raster:scale / raster:offset on the asset.
        (
            CDSE,
            _item("sentinel-2-l2a", **{"processing:version": "05.10"}),
            "B04_10m",
            {"raster:scale": 0.0001, "raster:offset": -0.1, "nodata": 0},
            (0.0001, -0.1, "reflectance", False),
        ),
        # Landsat Collection 2 Level-2.
        (
            PC,
            _item("landsat-c2-l2"),
            "red",
            {"raster:bands": [{"scale": 2.75e-05, "offset": -0.2, "nodata": 0}]},
            (2.75e-05, -0.2, "reflectance", False),
        ),
        (
            PC,
            _item("landsat-c2-l2"),
            "lwir11",
            {"raster:bands": [{"scale": 0.00341802, "offset": 149.0, "nodata": 0}]},
            (0.00341802, 149.0, "temperature", False),
        ),
        # Landsat ST_QA ("qa") is the temperature uncertainty in K x 0.01, not a class band.
        (
            PC,
            _item("landsat-c2-l2"),
            "qa",
            {"raster:bands": [{"scale": 0.01, "nodata": -9999, "unit": "kelvin"}]},
            (0.01, 0.0, "other", False),
        ),
        (ES, _item("landsat-c2-l2"), "qa", {}, (0.01, 0.0, "other", False)),
        # Class bands are never scaled.
        (ES, _item("sentinel-2-l2a"), "scl", {}, (1.0, 0.0, "classes", False)),
        (
            PC,
            _item("landsat-c2-l2"),
            "qa_pixel",
            {"classification:bitfields": []},
            (1.0, 0.0, "classes", False),
        ),
    ],
)
def test_value_rules(
    url: str,
    item: dict[str, Any],
    key: str,
    asset: dict[str, Any],
    expect: tuple[float, float, str, bool],
) -> None:
    from mcp_for_qgis_host import stac

    rule = stac.value_rule(url, item, key, asset)
    scale, offset, kind, noted = expect
    assert (rule.scale, rule.offset, rule.kind) == (scale, offset, kind)
    assert (rule.note is not None) == noted


def test_landsat_metadata_disagreement_and_unknown() -> None:
    from mcp_for_qgis_host import stac

    wrong = stac.value_rule(
        PC, _item("landsat-c2-l2"), "red", {"raster:bands": [{"scale": 0.0001, "offset": 0}]}
    )
    assert wrong.scale == 2.75e-05 and wrong.note and "differ" in wrong.note
    unknown = stac.value_rule("https://example.org/stac", _item("some-dem"), "data", {})
    assert unknown.known is False and unknown.scale == 1.0


def test_dedupe_keeps_latest_processing() -> None:
    from mcp_for_qgis_host import stac

    def it(i: str, baseline: str, tile: str = "44RLU") -> dict[str, Any]:
        return {
            "id": i,
            "collection": "sentinel-2-l2a",
            "properties": {
                "datetime": "2023-11-02T05:19:51.024000Z",
                "platform": "Sentinel-2A",
                "s2:mgrs_tile": tile,
                "s2:processing_baseline": baseline,
            },
        }

    kept, dropped = stac.dedupe([it("a", "05.09"), it("b", "05.10"), it("c", "05.09", "44RLV")])
    assert [k["id"] for k in kept] == ["b", "c"]
    assert dropped[0]["dropped"] == "a" and dropped[0]["kept"] == "b"


def test_parse_datetime() -> None:
    from mcp_for_qgis_host import stac
    from mcp_for_qgis_protocol import ToolError

    assert (
        stac.parse_datetime("2023-11-01/2023-11-30") == "2023-11-01T00:00:00Z/2023-11-30T23:59:59Z"
    )
    assert stac.parse_datetime("2023-11-02") == "2023-11-02T00:00:00Z/2023-11-02T23:59:59Z"
    assert stac.parse_datetime("../2020-01-01") == "../2020-01-01T23:59:59Z"
    with pytest.raises(ToolError):
        stac.parse_datetime("a/b/c")


# ----------------------------------------------------------------------------------------
# Fake STAC API
# ----------------------------------------------------------------------------------------


class Fake:
    """Rasters, items and switches for the fake catalogue."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.base = ""
        self.items: list[dict[str, Any]] = []
        self.page_size = 2
        self.report_matched = True
        self.stop_after: int | None = None
        self.post_next = True
        self.last_body: dict[str, Any] = {}
        self.dn: dict[str, Any] = {}


def _write(path: Path, a: Any, x0: float, px: float, dtype: int, nodata: float) -> None:
    from osgeo import gdal, osr

    ds = gdal.GetDriverByName("GTiff").Create(
        str(path), a.shape[1], a.shape[0], 1, dtype, ["TILED=YES", "BLOCKXSIZE=64", "BLOCKYSIZE=64"]
    )
    ds.SetGeoTransform([x0, px, 0, Y0, 0, -px])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32644)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).SetNoDataValue(nodata)
    ds.GetRasterBand(1).WriteArray(a)
    ds = None


def _footprint(x0: float) -> tuple[dict[str, Any], list[float]]:
    from osgeo import osr

    src, dst = osr.SpatialReference(), osr.SpatialReference()
    src.ImportFromEPSG(32644)
    dst.ImportFromEPSG(4326)
    dst.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    tr = osr.CoordinateTransformation(src, dst)
    corners = [(x0, Y0 - H * PX), (x0 + W * PX, Y0 - H * PX), (x0 + W * PX, Y0), (x0, Y0)]
    ring = [list(tr.TransformPoint(x, y)[:2]) for x, y in corners]
    ring.append(ring[0])
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    return {"type": "Polygon", "coordinates": [ring]}, [min(xs), min(ys), max(xs), max(ys)]


def _build(f: Fake) -> None:
    import numpy as np
    from osgeo import gdal

    rows, cols = np.mgrid[0:H, 0:W]
    base = (rows * 7 + cols * 3) % 4000 + 1000  # reflectance 0.0-0.4 after (DN-1000)/1e4
    scl = np.full((H // 2, W // 2), 4, np.uint8)
    scl[20:30, 20:30] = 9  # cloud (high probability) at 20 m = CLOUD at 10 m
    f.dn = {
        "t1": base,
        "t2": base + 7,
        "t1b": base + 500,
        "bad": (base - 1000) // 4 + 1,
    }  # offset already removed: dark
    for name, a in f.dn.items():
        _write(
            f.root / f"{name}_red.tif",
            a.astype(np.uint16),
            X0 + (W * PX if name == "t2" else 0),
            PX,
            gdal.GDT_UInt16,
            0,
        )
    _write(f.root / "t1_scl.tif", scl, X0, 2 * PX, gdal.GDT_Byte, 0)
    _write(f.root / "t2_scl.tif", np.full_like(scl, 4), X0 + W * PX, 2 * PX, gdal.GDT_Byte, 0)

    def item(
        i: str,
        date: str,
        tile: str,
        red: str,
        scl_file: str,
        x0: float,
        baseline: str = "05.09",
        href: str | None = None,
    ) -> dict[str, Any]:
        geom, bbox = _footprint(x0)
        root = href or f.base + "/files/"
        return {
            "type": "Feature",
            "stac_version": "1.0.0",
            "id": i,
            "collection": "sentinel-2-l2a",
            "geometry": geom,
            "bbox": bbox,
            "properties": {
                "datetime": f"{date}T05:19:51Z",
                "platform": "sentinel-2a",
                "s2:mgrs_tile": tile,
                "s2:processing_baseline": baseline,
                "eo:cloud_cover": 12.5,
                "proj:epsg": 32644,
            },
            "assets": {
                "red": {
                    "href": root + red,
                    "type": "image/tiff; application=geotiff",
                    "roles": ["data"],
                    "eo:bands": [{"name": "B04", "common_name": "red"}],
                    "proj:transform": [PX, 0, x0, 0, -PX, Y0],
                    **RB_OFFSET,
                },
                "scl": {
                    "href": root + scl_file,
                    "type": "image/tiff; application=geotiff",
                    "roles": ["data"],
                    "raster:bands": [{"nodata": 0}],
                },
            },
        }

    f.items = [
        item("T1_A", "2023-11-02", "44RLU", "t1_red.tif", "t1_scl.tif", X0),
        item("T1_A_reproc", "2023-11-02", "44RLU", "t1_red.tif", "t1_scl.tif", X0, "05.10"),
        item("T2_A", "2023-11-02", "44RLV", "t2_red.tif", "t2_scl.tif", X0 + W * PX),
        item("T1_B", "2023-11-07", "44RLU", "t1b_red.tif", "t1_scl.tif", X0),
        item("BAD", "2023-11-12", "44RLU", "bad_red.tif", "t1_scl.tif", X0),
        item(
            "S3", "2023-11-17", "44RLU", "t1_red.tif", "t1_scl.tif", X0, href="s3://private-bucket/"
        ),
    ]


class Handler(BaseHTTPRequestHandler):
    """Fake STAC API + range-request file server."""

    fake: Fake

    def log_message(self, *args: Any) -> None:
        pass

    def _json(self, obj: Any) -> None:
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/geo+json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _file(self, head: bool) -> None:
        path = self.fake.root / Path(urllib.parse.urlparse(self.path).path).name
        if not path.exists():
            self.send_response(404)
            self.end_headers()
            return
        data = path.read_bytes()
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start, end = int(a), min(int(b) if b else len(data) - 1, len(data) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            data = data[start : end + 1]
        else:
            self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", "image/tiff")
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def do_HEAD(self) -> None:
        self._file(head=True)

    def do_GET(self) -> None:
        url = urllib.parse.urlparse(self.path)
        if url.path.startswith("/files/"):
            return self._file(head=False)
        if url.path == "/stac/search":
            token = int(dict(urllib.parse.parse_qsl(url.query)).get("token", 0))
            return self._page(self.fake.last_body, token)
        if url.path == "/stac/collections":
            return self._json(
                {
                    "collections": [
                        {
                            "id": "sentinel-2-l2a",
                            "title": "S2 L2A",
                            "extent": {"temporal": {"interval": [[S2_START, None]]}},
                        },
                        {"id": "landsat-c2-l2", "title": "Landsat"},
                    ],
                    "links": [],
                }
            )
        self.send_response(404)
        self.end_headers()
        return None

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        token = int(body.pop("token", 0))
        if token == 0:
            self.fake.last_body = body
        self._page(body if token == 0 else self.fake.last_body, token)

    def _page(self, body: dict[str, Any], token: int) -> None:
        f = self.fake
        found = [i for i in f.items if not body.get("ids") or i["id"] in body["ids"]]
        if body.get("datetime"):
            lo, _, hi = body["datetime"].partition("/")
            found = [
                i
                for i in found
                if (lo in ("", "..") or i["properties"]["datetime"] >= lo)
                and (hi in ("", "..") or i["properties"]["datetime"] <= hi)
            ]
        page = found[token : token + f.page_size]
        links = []
        more = token + f.page_size < len(found)
        if f.stop_after is not None and token + f.page_size >= f.stop_after:
            more = False
        if more:
            nxt = token + f.page_size
            links.append(
                {
                    "rel": "next",
                    "method": "POST",
                    "href": f"{f.base}/stac/search",
                    "body": {"token": nxt},
                    "merge": True,
                }
                if f.post_next
                else {"rel": "next", "href": f"{f.base}/stac/search?token={nxt}"}
            )
        out: dict[str, Any] = {"type": "FeatureCollection", "features": page, "links": links}
        if f.report_matched:
            out["numberMatched"] = len(found)
        self._json(out)


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory, qgis_app: Any) -> Iterator[tuple[str, Fake]]:
    f = Fake(tmp_path_factory.mktemp("stac"))
    Handler.fake = f
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    f.base = f"http://127.0.0.1:{httpd.server_address[1]}"
    _build(f)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f.base + "/stac", f
    httpd.shutdown()


@pytest.fixture
def fake(server: tuple[str, Fake]) -> tuple[str, Fake]:
    from mcp_for_qgis_host import stac

    url, f = server
    f.page_size, f.report_matched, f.stop_after, f.post_next = 2, True, None, True
    stac._ITEMS.clear()
    return url, f


# AOI across both tiles (EPSG:32644): x 300500-301700 (700 m in tile 1), y 3399300-3399900.
AOI = {"bbox": [X0 + 500, Y0 - 700, X0 + 1700, Y0 - 100], "aoi_crs": "EPSG:32644"}


def test_search_pages_dedupes_and_groups(
    fake: tuple[str, Fake], registry: Any, project: Any
) -> None:
    url, f = fake
    res = registry.call("stac.search", {"catalog": url, "collections": ["sentinel-2-l2a"], **AOI})
    data = ok(res)
    assert (data["matched"], data["fetched"], data["unique"]) == (6, 6, 5)
    assert data["duplicates_removed"][0] == {
        "dropped": "T1_A",
        "kept": "T1_A_reproc",
        "reason": "same acquisition; kept processing 05.10",
    }
    day = next(d for d in data["dates"] if d["date"] == "2023-11-02")
    assert sorted(day["items"]) == ["T1_A_reproc", "T2_A"] and day["crs"] == ["EPSG:32644"]
    assert day["aoi_coverage"] == pytest.approx(1.0, abs=0.002)
    alone = next(i for i in data["items"] if i["id"] == "T2_A")
    assert alone["aoi_coverage"] == pytest.approx(0.417, abs=0.01)  # 500 of 1200 m
    c = codes(res)
    assert c["duplicates_removed"] == "info" and c["scene_cloud_cover"] == "info"
    assert {a["key"]: a["values"] for a in data["assets"]}["scl"].startswith("classes")

    f.post_next = False  # GET next links
    data = ok(
        registry.call(
            "stac.search",
            {"catalog": url, "collections": ["x"], **AOI, "datetime": "2023-11-02/2023-11-07"},
        )
    )
    assert data["fetched"] == 4


def test_search_completeness_guards(fake: tuple[str, Fake], registry: Any, project: Any) -> None:
    url, f = fake
    args = {"catalog": url, "collections": ["sentinel-2-l2a"], **AOI}
    f.stop_after = 4
    cut = registry.call("stac.search", args)
    assert codes(cut)["search_incomplete"] == "critical" and cut["complete"] is False
    f.stop_after, f.report_matched = None, False
    unknown = registry.call("stac.search", args)
    assert codes(unknown)["total_unknown"] == "info" and ok(unknown)["fetched"] == 6
    capped = registry.call("stac.search", {**args, "max_items": 3})
    assert codes(capped)["results_truncated"] == "warning" and ok(capped)["fetched"] == 3


def _read(path: str) -> tuple[Any, Any]:
    import numpy as np
    from osgeo import gdal

    ds = gdal.Open(path)
    a = ds.ReadAsArray().astype(np.float64)
    a[a == -9999] = np.nan
    return a, ds.GetGeoTransform()


def _src_window(gt: Any, shape: tuple[int, ...]) -> tuple[int, int]:
    """(row, col) of the output's top-left pixel in tile 1's pixel grid."""
    col = (gt[0] - X0) / PX
    row = (Y0 - gt[3]) / PX
    assert col == int(col) and row == int(row), "output grid is not aligned to the items' grid"
    return int(row), int(col)


def test_load_mosaic_values_and_cloud_mask(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    import numpy as np

    url, f = fake
    out = str(tmp_path / "s2.tif")
    res = registry.call(
        "stac.load",
        {
            "catalog": url,
            "items": ["T1_A", "T2_A"],
            "path": out,
            "bands": ["red", "scl"],
            "cloud_mask": True,
            **AOI,
        },
    )
    data = ok(res)
    assert data["crs"] == "EPSG:32644" and data["resolution"] == PX
    red, scl = data["bands"]
    assert (red["scale"], red["offset"], red["kind"]) == (0.0001, -0.1, "reflectance")
    assert scl["values"].startswith("classes") and scl["resampling"] == "near"
    a, gt = _read(out)
    r0, c0 = _src_window(gt, a.shape)
    h, w = a.shape[1:]
    expect = np.full((h, w), np.nan)
    for tile, off in (("t1", 0), ("t2", W)):
        dn = f.dn[tile].astype(np.float64) * 0.0001 - 0.1
        for rr in range(h):
            for cc in range(w):
                sr, sc = r0 + rr, c0 + cc - off
                if 0 <= sr < H and 0 <= sc < W and np.isnan(expect[rr, cc]):
                    expect[rr, cc] = dn[sr, sc]
    cloud = np.zeros((h, w), bool)
    for rr in range(h):
        for cc in range(w):
            sr, sc = r0 + rr, c0 + cc
            cloud[rr, cc] = (
                CLOUD[0].start <= sr < CLOUD[0].stop and CLOUD[1].start <= sc < CLOUD[1].stop
            )
    assert cloud.any()
    expect[cloud] = np.nan
    assert np.array_equal(np.isnan(a[0]), np.isnan(expect))
    assert np.allclose(a[0][~cloud], expect[~cloud], atol=1e-6)
    assert np.all(a[1][~cloud] == 4) and np.all(np.isnan(a[1][cloud]))
    c = codes(res)
    assert c["cloud_masked"] == "info" and data["cloud_percent"] > 0
    assert "implausible_values" not in c and data["layer"]


def test_load_in_qgis_desktop_reads_off_the_gui_thread_with_the_same_pixels(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    """In QGIS Desktop the catalogue requests and GDAL's remote reads run on a plain thread
    while the call waits in an event loop (mcp_for_qgis_host.waiting). Same file either way."""
    import numpy as np

    from mcp_for_qgis_host import waiting

    url, _ = fake
    args = {"catalog": url, "items": ["T1_A", "T2_A"], "bands": ["red", "scl"],
            "cloud_mask": True, **AOI}  # fmt: skip
    blocking = ok(registry.call("stac.load", {**args, "path": str(tmp_path / "blocking.tif")}))
    labels: list[str] = []

    class Watch:
        def wait_started(self, wait: Any) -> None:
            labels.append(wait.label)

        def wait_finished(self, wait: Any) -> None:
            pass

    watch = Watch()
    waiting.observe(watch)
    waiting.enable()
    try:
        waited = ok(registry.call("stac.load", {**args, "path": str(tmp_path / "waited.tif")}))
    finally:
        waiting.disable()
        waiting.unobserve(watch)
    assert "the scene download" in labels  # (the items were already fetched by the first load)
    a, _ = _read(str(tmp_path / "blocking.tif"))
    b, _ = _read(str(tmp_path / "waited.tif"))
    assert np.array_equal(a, b, equal_nan=True)
    assert waited["bands"] == blocking["bands"]
    assert waited["cloud_percent"] == blocking["cloud_percent"]


def test_load_order_dates_coarse_grid(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    import numpy as np

    url, f = fake
    out = str(tmp_path / "order.tif")
    res = registry.call(
        "stac.load",
        {
            "catalog": url,
            "items": ["T1_B", "T1_A"],
            "path": out,
            "bands": ["red"],
            "add_to_project": False,
            **AOI,
        },
    )
    assert codes(res)["mixed_dates"] == "warning"
    a, gt = _read(out)
    r0, c0 = _src_window(gt, a.shape)
    expect = f.dn["t1b"][r0 : r0 + 5, c0 : c0 + 5] * 0.0001 - 0.1
    assert np.allclose(a[:5, :5], expect, atol=1e-6)  # the first item given wins

    coarse = str(tmp_path / "coarse.tif")
    res = registry.call(
        "stac.load",
        {
            "catalog": url,
            "items": ["T1_A"],
            "path": coarse,
            "bands": ["red"],
            "resolution": 20,
            "add_to_project": False,
            **AOI,
        },
    )
    data = ok(res)
    assert data["bands"][0]["resampling"] == "average" and codes(res)["resampled"] == "info"
    a, gt = _read(coarse)
    r0, c0 = _src_window(gt, a.shape)
    phys = f.dn["t1"].astype(np.float64) * 0.0001 - 0.1
    block = phys[r0 : r0 + 8, c0 : c0 + 8].reshape(4, 2, 4, 2).mean(axis=(1, 3))
    assert np.allclose(a[:4, :4], block, atol=1e-5)  # 2x2 means of the real pixels


def test_load_guards(
    fake: tuple[str, Fake],
    registry: Any,
    project: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, _ = fake
    bad = registry.call(
        "stac.load",
        {
            "catalog": url,
            "items": ["BAD"],
            "bands": ["red"],
            "path": str(tmp_path / "bad.tif"),
            **AOI,
        },
    )
    assert codes(bad)["implausible_values"] == "critical" and bad["complete"] is False
    raw = ok(
        registry.call(
            "stac.load",
            {
                "catalog": url,
                "items": ["BAD"],
                "bands": ["red"],
                "values": "raw",
                "path": str(tmp_path / "raw.tif"),
                **AOI,
            },
        )
    )
    assert raw["bands"][0]["values"] == "as stored" and raw["bands"][0]["min"] >= 1

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    s3 = registry.call(
        "stac.load",
        {
            "catalog": url,
            "items": ["S3"],
            "bands": ["red"],
            "path": str(tmp_path / "s3.tif"),
            **AOI,
        },
    )
    assert s3["error"]["code"] == "credentials_required"
    assert not (tmp_path / "s3.tif").exists() and not (tmp_path / "s3.part.tif").exists()

    missing = registry.call(
        "stac.load",
        {
            "catalog": url,
            "items": ["NOPE"],
            "bands": ["red"],
            "path": str(tmp_path / "n.tif"),
            **AOI,
        },
    )
    assert missing["error"]["code"] == "not_found"
    noband = registry.call(
        "stac.load",
        {
            "catalog": url,
            "items": ["T1_A"],
            "bands": ["swir22"],
            "path": str(tmp_path / "n.tif"),
            **AOI,
        },
    )
    assert noband["error"]["code"] == "not_found" and "red" in noband["error"]["hint"]
    rel = registry.call(
        "stac.load", {"catalog": url, "items": ["T1_A"], "bands": ["red"], "path": "rel.tif", **AOI}
    )
    assert rel["error"]["code"] == "invalid_arguments"


def _extra_item(
    url: str, f: Fake, item_id: str, x0: float, assets: dict[str, tuple[str, dict[str, Any]]]
) -> None:
    """Register an item for stac.load only (not found by searches): asset key -> (file, extra)."""
    from mcp_for_qgis_host import stac

    geom, bbox = _footprint(x0)
    stac._ITEMS[(url, item_id)] = {
        "type": "Feature",
        "id": item_id,
        "collection": "sentinel-2-l2a",
        "geometry": geom,
        "bbox": bbox,
        "properties": {
            "datetime": "2023-11-02T05:19:51Z",
            "platform": "sentinel-2a",
            "s2:mgrs_tile": item_id,
            "s2:processing_baseline": "05.09",
            "proj:epsg": 32644,
        },
        "assets": {
            key: {
                "href": f"{f.base}/files/{name}",
                "type": "image/tiff; application=geotiff",
                "roles": ["data"],
                **extra,
            }
            for key, (name, extra) in assets.items()
        },
    }


def test_load_fill_is_not_data_when_no_nodata_is_published(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    """Planetary Computer publishes no nodata for Sentinel-2: fill must still be nodata."""
    import numpy as np
    from osgeo import gdal

    url, f = fake
    # tile 1's file has no nodata tag at all, and its west 30 columns are fill (0)
    dn = f.dn["t1"].astype(np.uint16)
    dn[:, :30] = 0
    _write(f.root / "untagged_red.tif", dn, X0, PX, gdal.GDT_UInt16, 0)
    ds = gdal.Open(str(f.root / "untagged_red.tif"), gdal.GA_Update)
    ds.GetRasterBand(1).DeleteNoDataValue()
    ds = None
    transform = {"proj:transform": [PX, 0, X0, 0, -PX, Y0]}
    _extra_item(url, f, "P1", X0, {"red": ("untagged_red.tif", transform)})
    _extra_item(url, f, "P2", X0 + W * PX, {"red": ("t2_red.tif", {})})  # nodata in the file only
    out = str(tmp_path / "pc.tif")
    aoi = {"bbox": [X0 + 100, Y0 - 700, X0 + 1700, Y0 - 100], "aoi_crs": "EPSG:32644"}
    res = registry.call(
        "stac.load",
        {"catalog": url, "items": ["P1", "P2"], "path": out, "bands": ["red"],
         "add_to_project": False, **aoi},
    )  # fmt: skip
    data = ok(res)
    a, gt = _read(out)
    r0, c0 = _src_window(gt, a.shape)
    assert 0 < c0 < 30
    assert np.isnan(a[:, : 30 - c0]).all()  # tile 1's fill
    assert np.isfinite(a[:, 30 - c0 :]).all()
    # tile 2's area holds tile 2's pixels, not tile 1's "outside the file" zeros
    t2 = f.dn["t2"][r0 : r0 + a.shape[0], : a.shape[1] - (W - c0)] * 0.0001
    assert np.allclose(a[:, W - c0 :], t2, atol=1e-6)
    assert data["aoi_valid"] == pytest.approx(1 - (30 - c0) / a.shape[1], abs=0.02)
    assert codes(res)["partial_coverage"] == "warning"
    assert data["bands"][0]["min"] > 0


def test_load_cloud_share_on_a_coarse_grid(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    """A 100 m grid over a 20 m SCL: the mask is the share of cloud, not one sampled pixel."""
    import numpy as np
    from osgeo import gdal

    url, f = fake
    rows, cols = np.mgrid[0 : H // 2, 0 : W // 2]
    scl = np.full((H // 2, W // 2), 9, np.uint8)  # cloud ...
    scl[(rows % 5 == 2) & (cols % 5 == 2)] = 4  # ... except the pixel under each cell centre
    scl[:, 40:] = 4  # the east is clear, but for one cloud pixel in 25 (4 %) per cell
    scl[(rows % 5 == 0) & (cols % 5 == 0) & (cols >= 40)] = 9
    _write(f.root / "cloudy_scl.tif", scl, X0, 2 * PX, gdal.GDT_Byte, 0)
    transform = {"proj:transform": [PX, 0, X0, 0, -PX, Y0], **RB_OFFSET}
    _extra_item(
        url, f, "CLOUDY", X0,
        {"red": ("t1_red.tif", transform), "scl": ("cloudy_scl.tif", {})},
    )  # fmt: skip
    out = str(tmp_path / "coarse_cloud.tif")
    aoi = {"bbox": [X0 + 450, Y0 - 750, X0 + 1150, Y0 - 150], "aoi_crs": "EPSG:32644"}
    res = registry.call(
        "stac.load",
        {"catalog": url, "items": ["CLOUDY"], "path": out, "bands": ["red"], "resolution": 100,
         "cloud_mask": True, "add_to_project": False, **aoi},
    )  # fmt: skip
    data = ok(res)
    a, gt = _read(out)
    assert a.shape[1] == 8 and gt[0] == X0 + 400
    assert np.isnan(a[:, :4]).all()  # 96 % cloud: masked
    assert np.isfinite(a[:, 4:]).all()  # 4 % cloud: kept
    assert data["cloud_percent"] == pytest.approx((96 + 4) / 2, abs=0.01)
    assert data["aoi_valid"] == pytest.approx(0.5, abs=0.05)
    (warning,) = [w for w in res["warnings"] if w["code"] == "cloud_masked"]
    assert warning["details"]["masked_percent"] == 50.0 and "coarser" in warning["message"]


def test_load_refuses_multi_band_assets(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    from osgeo import gdal

    url, f = fake
    gdal.Translate(str(f.root / "visual.tif"), str(f.root / "t1_red.tif"), bandList=[1, 1, 1])
    _extra_item(url, f, "RGB", X0, {"visual": ("visual.tif", {})})
    res = registry.call(
        "stac.load",
        {"catalog": url, "items": ["RGB"], "path": str(tmp_path / "rgb.tif"),
         "bands": ["visual"], **AOI},
    )  # fmt: skip
    assert res["error"]["code"] == "invalid_arguments"
    assert "3 bands" in res["error"]["message"] and "visual" in res["error"]["message"]
    assert not (tmp_path / "rgb.tif").exists()


def test_load_reports_mixed_value_rules(
    fake: tuple[str, Fake], registry: Any, project: Any, tmp_path: Path
) -> None:
    url, f = fake
    no_offset = {"raster:bands": [{"scale": 0.0001, "offset": 0, "nodata": 0}]}
    _extra_item(url, f, "NEW", X0, {"red": ("t1_red.tif", RB_OFFSET)})
    _extra_item(url, f, "OLD", X0 + W * PX, {"red": ("t2_red.tif", no_offset)})
    args = {"catalog": url, "items": ["NEW", "OLD"], "bands": ["red"], "add_to_project": False}
    res = registry.call("stac.load", {**args, "path": str(tmp_path / "mixed.tif"), **AOI})
    (band,) = ok(res)["bands"]
    assert codes(res)["mixed_value_rules"] == "info"
    assert "NEW" in band["values"] and "OLD" in band["values"]
    (warning,) = [w for w in res["warnings"] if w["code"] == "mixed_value_rules"]
    assert warning["details"]["rules"]["NEW"]["offset"] == -0.1
    assert warning["details"]["rules"]["OLD"]["offset"] == 0.0
    raw = registry.call(
        "stac.load", {**args, "values": "raw", "path": str(tmp_path / "mixed_raw.tif"), **AOI}
    )
    assert codes(raw)["mixed_value_rules"] == "warning"
    same = registry.call(
        "stac.load", {**args, "items": ["T1_A", "T2_A"], "path": str(tmp_path / "same.tif"), **AOI}
    )
    assert "mixed_value_rules" not in codes(same)


def test_collections(fake: tuple[str, Fake], registry: Any) -> None:
    url, _ = fake
    data = ok(registry.call("stac.collections", {"catalog": url, "query": "landsat"}))
    assert data["total"] == 2 and [c["id"] for c in data["collections"]] == ["landsat-c2-l2"]


# ----------------------------------------------------------------------------------------
# Live
# ----------------------------------------------------------------------------------------

LIVE = pytest.mark.skipif(
    not os.environ.get("MCP_FOR_QGIS_NETWORK_TESTS"), reason="needs MCP_FOR_QGIS_NETWORK_TESTS=1"
)
MANDAKINI = [79.05, 30.45, 79.10, 30.50]


@pytest.mark.network
@LIVE
def test_sentinel2_same_values_across_earth_search_generations_live(
    registry: Any, project: Any, tmp_path: Path
) -> None:
    """Old Earth Search items say offset -0.1 but are harmonised; c1 is right. Same values."""
    import numpy as np

    out = {}
    for coll, item in (
        ("sentinel-2-l2a", "S2A_44RLU_20231102_0_L2A"),
        ("sentinel-2-c1-l2a", "S2A_T44RLU_20231102T052415_L2A"),
    ):
        res = registry.call(
            "stac.load",
            {
                "items": [item],
                "collection": coll,
                "bands": ["red", "nir"],
                "bbox": MANDAKINI,
                "path": str(tmp_path / f"{coll}.tif"),
                "add_to_project": False,
            },
        )
        ok(res)
        out[coll] = _read(str(tmp_path / f"{coll}.tif"))[0]
        assert "implausible_values" not in codes(res)
    a, b = out["sentinel-2-l2a"], out["sentinel-2-c1-l2a"]
    assert a.shape == b.shape and np.nanmax(np.abs(a - b)) < 1e-6
    assert 0.03 < float(np.nanmean(a[0])) < 0.08  # red reflectance over forest/valley


@pytest.mark.network
@LIVE
def test_planetary_computer_live(registry: Any, project: Any, tmp_path: Path) -> None:
    res = registry.call(
        "stac.search",
        {
            "catalog": "planetary_computer",
            "bbox": MANDAKINI,
            "collections": ["sentinel-2-l2a"],
            "datetime": "2023-11-01/2023-11-30",
        },
    )
    data = ok(res)
    assert data["fetched"] > data["unique"] and codes(res)["total_unknown"] == "info"
    ls = ok(
        registry.call(
            "stac.search",
            {
                "catalog": "planetary_computer",
                "bbox": MANDAKINI,
                "collections": ["landsat-c2-l2"],
                "max_cloud": 20,
                "datetime": "2023-11-01/2023-11-30",
            },
        )
    )
    l9 = next(i["id"] for i in ls["items"] if i["platform"] == "landsat-9")
    res = registry.call(
        "stac.load",
        {
            "catalog": "planetary_computer",
            "items": [l9],
            "bands": ["red", "lwir11"],
            "bbox": MANDAKINI,
            "cloud_mask": True,
            "path": str(tmp_path / "l9.tif"),
            "add_to_project": False,
        },
    )
    red, st = ok(res)["bands"]
    assert ok(res)["resolution"] == 30 and "resampled" not in codes(res)
    assert 0.0 < red["mean"] < 0.2 and 260 < st["mean"] < 320  # reflectance; kelvin
    es = registry.call(
        "stac.load",
        {
            "items": [l9],
            "collection": "landsat-c2-l2",
            "bands": ["red"],
            "bbox": MANDAKINI,
            "path": str(tmp_path / "es.tif"),
        },
    )
    if not os.environ.get("AWS_ACCESS_KEY_ID"):
        assert es["error"]["code"] == "credentials_required"


def test_public_s3_bucket_is_read_over_https(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_for_qgis_host import stac

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    path = stac.gdal_path("https://example.test/v1", {"id": "T"}, "s3://copernicus-dem-30m/a/b.tif")
    assert path == "/vsicurl/https://copernicus-dem-30m.s3.eu-central-1.amazonaws.com/a/b.tif"
    with pytest.raises(stac.ToolError) as err:
        stac.gdal_path("https://example.test/v1", {"id": "T"}, "s3://some-private-bucket/a.tif")
    assert err.value.code == "credentials_required"
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    assert stac.gdal_path(
        "https://example.test/v1", {"id": "T"}, "s3://copernicus-dem-30m/a.tif"
    ) == ("/vsis3/copernicus-dem-30m/a.tif")
