# Web services: validation

Companion to [web-services-research.md](web-services-research.md) and
[ADR-0020](../adr/0020-web-services-display-vs-measurement.md).

**Setup:** QGIS 3.44 / GDAL 3.4, 2026-12-10.

**Tests:** `packages/orogen-qgis/tests/test_web_services.py`.
- **Local fake servers** (always run, in CI too): WCS 2.0.1 and 1.0.0, an ArcGIS ImageServer
  and an OGC API Features service. On demand they reproduce each failure measured on live
  services.
- **Live tests:** need `OROGEN_NETWORK_TESTS=1`.

## Guards against fake servers that misbehave on purpose

| Server behaviour | Expected | Observed |
| --- | --- | --- |
| Faithful WCS 2.0.1 / 1.0.0; AOI cuts pixels | Window snapped outward, values identical to the source | Identical array, geotransform exact (both versions) |
| AOI fetched in 17-px tiles | Merged without seams | 12 tiles, identical to the source |
| WCS 2.0 writes nodata as untagged 0 and declares no nil value; 1.0 declares −32768 | `auto` uses 1.0; forced 2.0 is flagged | Version 1.0.0, nodata −32768; forced 2.0 gives `nodata_unknown`; `nodata=0` fixes it |
| Server halves the resolution | Refused | `resampled_by_server` ("the server resampled") |
| Server shifts the grid by half a pixel | Refused | `resampled_by_server` ("shifted by 0.500 pixels") |
| WCS 2.0 in EPSG:4326 with "Lat Long" axes | Subsets in lat/lon order | Values identical to the source |
| Native CRS `EPSG:152160` / unknown `EPSG:999999` | Alias / refusal | `ESRI:54052`; `unknown_crs`; `crs=` override works |
| ImageServer, 100 px size limit | Tiled on its grid | 6 tiles, identical to the source; band name from the service |
| ImageServer returns one value | Critical, incomplete | `constant_values` critical, `complete=false` |
| OGC API: 23 features, 5 per page | Complete | `oapif_complete` |
| OGC API stops paging after 15 of 23 | Critical | `oapif_incomplete` |
| OGC API gives no total | Unverified | `count_unverified` |

## Live services

| Service | Call | Result |
| --- | --- | --- |
| ISRIC SoilGrids WCS (phh2o 0–5 cm), Mandakini bbox | `web.download_coverage` | WCS 1.0.0 chosen; CRS EPSG:152160 → ESRI:54052; 406 × 313 px at 250 m; nodata −32768; values ÷ 10 to pH; mean 5.96 (a hand-built native request gives the same) |
| SoilGrids, WCS 2.0.1 forced | `web.download_coverage` | `nodata_unknown`: 12.3 % zeros. Mean 5.23 if they were counted |
| Esri Landsat/MS ImageServer, bands Red and NIR | `web.download_coverage` | 186 × 216 px on the service grid (30 m, EPSG:3857); band names Red and NearInfrared; mosaic note |
| Esri Terrain3D, 30 m | `web.download_coverage` | `constant_values` critical: one value (3556.89 m) over 10 km of Himalaya |
| SoilGrids WCS | `layers.add_web` wcs | Layer in ESRI:54052 (alias set), `display_only` |
| pygeoapi demo, `utah_city_locations` | `layers.add_web` oapif | 31 features, storage CRS EPSG:26912, `count_unverified` (no total), 28 s |
| Landsat/MS ImageServer; sampleserver6 USA MapServer layer 2 | `layers.add_web` arcgis_map | Valid; `display_only` (rendered RGBA) |
| MapLibre demo tiles with style; Esri World Basemap v2 VectorTileServer | `layers.add_web` vector_tiles | Valid vector-tile layers; style applied; `display_only` |

## Not tested

- **Secured services:** ImageServer tokens and WCS basic auth.
- **WCS 1.1:** QGIS's WCS provider uses it for display layers, but downloads use 1.0.0 or
  2.0.1.
- **WCS coverages with time or elevation axes:** refused, pending slicing support.
