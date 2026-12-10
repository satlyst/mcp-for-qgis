# Web services: research for analysis-grade loading

Scope: the services not yet covered by `layers.add_web` (XYZ, WMS, WMTS, WFS and ArcGIS
FeatureServer are done, see PR #14):

- WCS;
- STAC catalogues (Earth Search, Planetary Computer, Copernicus Data Space);
- OGC API – Features;
- ArcGIS MapServer and ImageServer;
- vector tiles.

Method:
- primary sources (OGC and STAC specs, QGIS and GDAL source, provider documentation);
- measurements on live services from QGIS 3.44 / GDAL 3.4 on 2026-12-10;
- AOI: the Mandakini catchment, as in the hydrology benchmark.

Where a source and a measurement disagree, the measurement is reported and wins.

## 1. What can go wrong without anyone noticing

| Service | Silent failure | Evidence |
| --- | --- | --- |
| WCS in QGIS | Values are resampled by the server to whatever extent and size QGIS asks for. No `INTERPOLATION` is sent. A wrong-sized reply is resampled again locally, and the only trace is a log message. | QGIS `qgswcsprovider.cpp`; measured below |
| WCS in QGIS | The coverage's native CRS is unknown to PROJ (SoilGrids: `EPSG:152160`, really Interrupted Goode Homolosine). The layer opens with an **invalid CRS** and no error. | measured |
| WCS GetCoverage (2.0.1) | The GeoTIFF has **no nodata tag**, so nodata pixels read as 0. Over Mandakini, 12.3 % of pixels are 0 and the mean "pH" drops from 5.96 to 5.23. | measured |
| WCS metadata | The range type says `uom="W.m-2.Sr-1"` for soil pH (a MapServer default). Values are pH×10 and nothing in the service says so. | measured (SoilGrids) |
| WCS 1.1 / 2.0 | EPSG:4326 axis order is lat/lon. | MapServer docs, OGC 09-110r4 |
| STAC search | `limit` is a suggestion. Servers cap it silently, and the last page is the one without `next`. Earth Search returned HTTP 502 for `limit` ≥ 300; Planetary Computer gives no `numberMatched`. | STAC API spec; measured |
| STAC, Earth Search `sentinel-2-l2a` (v1) | Pixels of items with `earthsearch:boa_offset_applied: true` already have the −1000 offset removed, yet `raster:bands` still says `offset: -0.1`. Following the metadata subtracts the offset twice: reflectance is too low by 0.1. | measured: the same pixels read 6256 there, 7256 in `sentinel-2-c1-l2a` and 7260 raw on Planetary Computer |
| STAC, Planetary Computer `sentinel-2-l2a` | There is no `raster:bands` (no scale, offset or nodata). For processing baseline ≥ 04.00 the DNs carry +1000, which only `s2:processing_baseline` reveals. NDVI from raw DNs is biased toward 0. | measured; PC baseline-change notebook |
| STAC, Planetary Computer | The same acquisition appears twice: original processing and a 2024 reprocessing (`…_20231130T094910` and `…_20241108T211514`, baselines 05.09 and 05.10). A naive mosaic mixes them. | measured |
| STAC, Planetary Computer | Asset URLs return HTTP 409 unless they carry a SAS token. The token expires after roughly an hour or less. | measured; PC SAS docs |
| STAC, all catalogues | `eo:cloud_cover` is for the whole scene, not the AOI. An AOI can span several UTM zones and dates. | eo extension; measured (4 MGRS tiles over Mandakini) |
| GDAL STACIT (3.4) | `MAX_ITEMS` defaults to 1000 (silent truncation). Scale and offset become metadata strings and are not applied. | GDAL docs and source |
| OGC API Features | `numberMatched` is optional; without paging, QGIS stops at the server's `maxLimit`. | OGC 17-069r4; QGIS `qgsoapifprovider.cpp` |
| ArcGIS MapServer / ImageServer in QGIS | The provider decodes every reply into an RGB image: rendered colours, never values. | QGIS `qgsamsprovider.cpp` |
| ArcGIS ImageServer exportImage | The default format is a stretched 8-bit `jpgpng`. The service's default raster function and bilinear resampling apply unless overridden. | Esri REST reference; agent's live test |
| Vector tiles | Geometries are quantised to the tile grid, clipped (features split and duplicated across tiles), simplified per zoom, and may be dropped. | MVT 2.1 spec |

## 2. Measurements

### 2.1 WCS: ISRIC SoilGrids pH (0–5 cm), Mandakini

**Service**
- URL: `https://maps.isric.org/mapserv?map=/map/phh2o.map`.
- WCS 1.0.0, 1.1.1 and 2.0.1.
- 250 m grid in `EPSG:152160` (Homolosine), 159,246 × 58,034 pixels.

**How the QGIS `wcs` provider opened it**

| Opened in | Valid | CRS | Size reported |
| --- | --- | --- | --- |
| EPSG:4326 (WCS 1.0 or 1.1) | yes | EPSG:4326 | the native pixel count, over a degree extent: non-square, reprojected by the server |
| native EPSG:152160 | yes | empty (invalid) | native |

Point samples agreed in both cases.

**Native GetCoverage**
- Request: WCS 2.0.1, trim subsets snapped to the native grid.
- Result: 406 × 313 px at exactly 250 m, CRS "unknown" (Homolosine WKT), **no nodata tag**.

**QGIS 4326 path against the native grid**
- At 300 random points: 195 of 266 valid pairs equal, mean |Δ| 0.59 pH units ×10. 34 points came back nodata from QGIS where the native grid had values, all at the edges of nodata areas.
- Mean over the same box: QGIS block reads give 59.2 at any block size (50², 200², 800²). The native grid gives 59.6 with zeros excluded, and **52.3 with zeros counted as data**.

**Conclusions**
- A WCS layer in QGIS is fine for looking at.
- Numbers must come from a native-grid download with:
  - nodata set explicitly;
  - the CRS checked;
  - units stated by the user or a known-service table.

### 2.2 STAC: Sentinel-2 L2A over Mandakini (Oct–Nov 2023)

**Search results**

| Catalogue / collection | Items | Totals and paging | Metadata |
| --- | --- | --- | --- |
| Earth Search `sentinel-2-l2a` | 104 | `numberMatched` 104; pages via `next` | `raster:bands` scale 0.0001 offset −0.1; `boa_offset_applied: true` |
| Earth Search `sentinel-2-c1-l2a` | 100 | `numberMatched` 100 | scale 0.0001 offset −0.1, in STAC **and** in the COG's GDAL tags |
| Planetary Computer `sentinel-2-l2a` | ≥ 100 | no `numberMatched`; pages via `next` | no `raster:bands`; baseline 05.09 / 05.10 |

All items were in EPSG:32644, from four MGRS tiles (44RKU, 44RKV, 44RLU, 44RLV).

**Red band (B04), tile 44RKU, 2023-11-30, the same 100×100 window**

| Source | min | p5 | median | GDAL scale/offset tags |
| --- | --- | --- | --- | --- |
| ES `sentinel-2-l2a` (`_0_L2A`, baseline 05.09) | 656 | 2178 | 6256 | none |
| ES `sentinel-2-c1-l2a` | 1656 | 3178 | 7256 | 0.0001 / −0.1 |
| PC, baseline 05.09 | 1658 | 3178 | 7260 | none |
| PC, baseline 05.10 (2024 reprocessing) | 1642 | 3188 | 7364 | none |

**The rule across item generations** (ES `sentinel-2-l2a` against `c1`, tile 44RKU, same
window):

| ES item | Baseline | `boa_offset_applied` | STAC offset | ES p5 | c1 p5 |
| --- | --- | --- | --- | --- | --- |
| 20210605 `_0_` | 03.00 | false | 0 | 2430 | 3414 (05.00) |
| 20210605 `_1_` | 05.00 | true | −0.1 | 2414 | 3414 |
| 20210608 `_1_` | 05.00 | true | −0.1 | 123 | 1123 |
| 20220302 `_0_` | 04.00 | true | −0.1 | 137 | — |

Wherever `boa_offset_applied` is true, the pixels are c1 − 1000. Following the metadata there
gives a p5 reflectance of 0.0123 − 0.1 = −0.088, which is physically impossible. Items at
baseline 03.00 have no offset at all.

So:
- correct reflectance is 0.6256: c1 × 0.0001 − 0.1, or PC (DN − 1000) × 0.0001, or ES-old × 0.0001 with **no** offset;
- applying ES-old's metadata gives 0.5256.

### 2.3 STAC loading: what the implementation measured (Mandakini, 2023-11-02)

- **Earth Search old vs C1:** `sentinel-2-l2a` (harmonised pixels, metadata offset ignored) and
  `sentinel-2-c1-l2a` (metadata applied) gave **identical** red and NIR reflectance on all
  275,870 pixels.
- **Earth Search vs Planetary Computer:** the same acquisition and baseline (05.09) are
  **different ESA productions**: generation times 10:18:02 and 11:49:30. About 25 DN apart
  per pixel, 2–3 % identical, no spatial shift (checked ±1 px). The rule still checks out:
  PC raw mean 1524.6 − 1000 = 524.6 against ES 515.7. So the same baseline does not mean the
  same pixels across catalogues, and the catalogue is part of a result's provenance.
- **Planetary Computer duplicates:** 10 items for 6 acquisitions. Each 2023 acquisition also
  exists as a 2024 reprocessing (baseline 05.10), with the same sensing time to the
  millisecond.
- **Double-applied offset:** red would be below 0 on **80 %** of pixels (0 % when correct);
  NIR only 0.5 %. The guard is therefore "share of pixels below −0.02": a warning above 2 %,
  critical above 25 %.
- **Landsat thermal:** `lwir11` states `gsd`/`spatial_resolution` 100 m (the sensor), but USGS
  delivers it on the 30 m grid. Taking the grid from `gsd` would resample a 30 m file to
  100 m. The pixel size comes from the asset's `proj:transform`, else the file header; `gsd`
  is reported as `sensor_resolution`.
- **CDSE:** `proj:code` is on each asset, not the item. Asset keys carry the resolution
  (`B04_10m`, `B04_20m`), so common names resolve to the finest.
- **Earth Search Landsat:** `s3://usgs-landsat` is requester-pays. Planetary Computer serves
  the same Collection 2 scenes over HTTPS with SAS tokens.

### 2.4 OGC API Features

See §5 (measured on `demo.pygeoapi.io`).

## 3. Design

Two layers, as for databases: what a person *looks at*, and what an analysis *measures*.

### 3.1 Display: `layers.add_web` gains `wcs`, `oapif`, `arcgis_map` and `vector_tiles`

- **`wcs`:** opens through the QGIS `wcs` provider in a CRS PROJ knows, refusing an invalid-CRS layer with a hint. The result carries `display_only` (info): values are resampled by the server, so use `web.download_coverage` for numbers.
- **`oapif`:** paging always on, CRS84 by default. The same completeness check as WFS: iterate to the end and compare with `numberMatched` when the server gives it; otherwise report `count_unverified`.
- **`arcgis_map`:** MapServer and ImageServer through `arcgismapserver`, flagged `rendered_image` (no values).
- **`vector_tiles`:** XYZ `.pbf` with an optional MapLibre style, or an ArcGIS VectorTileServer. Flagged `display_only`.

### 3.2 Measurement: native-grid downloads

**`web.download_coverage` (WCS).**
- Reads DescribeCoverage (2.0.1, falling back to 1.0) for the native CRS, the grid origin and offsets, and the null values.
- Fetches GetCoverage with **trim subsets only**, snapped outward to the native grid and tiled under the server's size limit, then merges the tiles.
- Checks that the returned pixel size and origin match the native grid (`resampled` is critical if not), and the axis order via the extent.
- Writes nodata from `nilValues` or the `nodata` argument. If neither is known and the data has zeros, it warns `nodata_unknown`.
- A CRS PROJ does not know needs `crs` (WKT/PROJ). Known services get a units table: SoilGrids' conversion factors (pH ×10, SOC dg/kg …).

**`web.download_image` (ArcGIS ImageServer).**
- Requests `format=tiff`, `renderingRule={"rasterFunction":"None"}` and `interpolation=RSP_NearestNeighbor`.
- Uses the service's own pixel size, aligned to its origin, tiled under `maxImageWidth`/`Height`.
- Checks band count and pixel type against the service JSON and pins the mosaic rule.

### 3.3 STAC: `stac.search` and `stac.load`

**`stac.search`**
- Supports catalogue presets (`earth_search`, `planetary_computer`, `cdse`) or any STAC API URL.
- Takes an AOI from a layer, bbox or geometry.
- Pages to the end, POST or GET, following `next` with its body. Stops at `max_items` and says so (`results_truncated`), and compares with `numberMatched` when present (`search_incomplete`, critical).
- **De-duplicates** reprocessed acquisitions: keeps the highest processing baseline, or the latest processing time, per (platform, tile, datatake).
- Reports per item:
  - date, tile, CRS, scene cloud %;
  - AOI coverage (footprint ∩ AOI);
  - assets with resolution;
  - the harmonisation rule that will apply.

  Then groups the items into dates and CRSs.

**`stac.load`**
- Loads chosen bands for one date, or explicit items, clipped to the AOI. Opens COGs over HTTP (GDAL `/vsicurl/`) and signs Planetary Computer URLs (re-signing before `msft:expiry`).
- Mosaics same-date tiles in **one CRS**, warping explicitly when the tiles' CRSs differ; the target CRS is reported.
- **Physical values:** writes a Float32 GeoTIFF of reflectance (or Kelvin for Landsat ST) with nodata set. The scale and offset come from a per-collection rule table (§3.4), not blindly from metadata.
- **Sanity check** (§2.3): more than 25 % of reflectance below −0.02, or more than 1 % above 1.6, is `implausible_values` (critical); more than 2 % below zero is a warning.
- **Grid:** snapped to the items' own pixel grid, using pixel sizes from `proj:transform` or the file, not `gsd`. Overviews are never read (`-ovr NONE`). Resampling defaults to `auto`: nearest at native or finer size, average when coarser; class bands use nearest/mode.
- `values: "raw"` keeps DNs and puts the scale and offset in the result instead.
- **AOI cloud** from each item's own classification band before mosaicking (Sentinel-2 SCL classes 1, 3, 8, 9, 10; Landsat QA_PIXEL bits 0–4), so a pixel's mask always belongs to the item that supplied it. Reports the share of the observed AOI with no clear observation.

### 3.4 Physical-value rules (tested per catalogue)

| Catalogue / collection | Rule |
| --- | --- |
| ES `sentinel-2-c1-l2a` | DN × 0.0001 − 0.1 (metadata and COG agree) |
| ES `sentinel-2-l2a` (v1), `boa_offset_applied: true` | DN × 0.0001 (pixels already harmonised; the metadata's −0.1 is ignored, warning `metadata_overridden`) |
| ES `sentinel-2-l2a`, otherwise | `raster:bands` scale/offset |
| PC `sentinel-2-l2a` | (DN − 1000) × 0.0001 if baseline ≥ 04.00, else DN × 0.0001 |
| CDSE Sentinel-2 L2A | asset `raster:scale` / `raster:offset` (STAC 1.1) |
| Landsat C2 L2, all catalogues | SR × 2.75e-5 − 0.2; ST × 0.00341802 + 149.0 (K) |
| Others | `raster:bands` / `raster:scale` if present; otherwise raw values with `scale_unknown` (warning) |

## 4. Not done here

- WCS 2.0 Earth Observation application profile (EO-WCS), datacubes and time series: separate work, after STAC.
- CDSE asset download needs S3 keys or an OIDC token. Search works without them; loading reports `credentials_required` with the setup steps.

## 5. OGC API Features measurement

Service: `https://demo.pygeoapi.io/master`.

**What the server does**
- It advertises CRS84 and EPSG:4326.
- It sends no `numberMatched`.
- It caps every page at **10 features whatever `limit` asks**:
  - `limit=500` returned 10 features per page;
  - 50 pages gave exactly 500 features, and paging had not ended.

**What QGIS does**
- The `OAPIF` provider opened `dutch_windmills` in 8.7 s, in the collection's **storage CRS
  (EPSG:28992)**, not CRS84.
- Iterating every feature ran at about 6 features per second (one 10-feature page per
  ~1.6 s). After 280 s it had 900 features and was still paging.
- `utah_city_locations` has 31 features in 4 pages.

**Consequences for the tool**
- Paging is correct but can be very slow, and without `numberMatched` the total cannot be
  known in advance.
- The completeness check runs within a time budget. It reports:
  - `oapif_complete` when the count matches `numberMatched`;
  - `count_unverified` when the server gives no total but paging ended;
  - `oapif_not_checked` when the budget ran out, with the measured rate and the server's
    page size.
- The CRS QGIS chose is reported (the storage CRS rather than CRS84).

## References

- QGIS WCS provider: `src/providers/wcs/qgswcsprovider.cpp`, `qgswcscapabilities.cpp`.
- QGIS OAPIF provider: `src/providers/wfs/oapif/`.
- QGIS AMS provider: `src/core/providers/arcgis/qgsamsprovider.cpp`.
- QGIS vector tiles: `src/core/vectortile/qgsvectortileconnection.cpp`.
- GDAL WCS driver: <https://gdal.org/en/stable/drivers/raster/wcs.html>
- GDAL STACIT driver: <https://gdal.org/en/stable/drivers/raster/stacit.html>
- OGC WCS 2.0 Interpolation extension (OGC 24-018r1); WCS 2.0.1 core (OGC 09-110r4).
- OGC API – Features Part 1 (OGC 17-069r4): <https://docs.ogc.org/is/17-069r4/17-069r4.html>
- STAC API item search: <https://github.com/radiantearth/stac-api-spec/blob/main/item-search/README.md>
- STAC extensions:
  - raster: <https://github.com/stac-extensions/raster>
  - projection: <https://github.com/stac-extensions/projection>
  - eo: <https://github.com/stac-extensions/eo>
- Earth Search Sentinel-2 L2A notes: <https://github.com/Element84/earth-search/blob/main/docs/collections/sentinel-2-l2a.md>
- Planetary Computer SAS: <https://planetarycomputer.microsoft.com/docs/concepts/sas/>
- PC baseline change notebook: <https://nbviewer.org/github/microsoft/PlanetaryComputerExamples/blob/main/datasets/sentinel-2-l2a/baseline-change.ipynb>
- Esri exportImage: <https://developers.arcgis.com/rest/services-reference/enterprise/export-image/>
- Mapbox Vector Tile 2.1: <https://github.com/mapbox/vector-tile-spec/blob/master/2.1/README.md>
- USGS Landsat C2 L2 scale factors: <https://www.usgs.gov/faqs/how-do-i-use-scale-factor-landsat-level-2-science-products>
