# ADR-0020: Web services: display layers vs native-grid downloads

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research:** [web-services-research.md](../research/web-services-research.md)
- **Validation:** [web-services-validation.md](../research/web-services-validation.md)

## Context

`layers.add_web` covered XYZ, WMS, WMTS, WFS and ArcGIS FeatureServer. The remaining services
can show data, but most of them cannot be measured through a QGIS layer:

- **WCS:** QGIS asks the server to resample the coverage to each view and sends no
  interpolation method.
- **ArcGIS MapServer / ImageServer:** QGIS decodes replies into colours (ARGB32). An 11-band
  Landsat service arrives as one band of RGBA.
- **Vector tiles:** they are simplified, quantised and clipped per zoom level.
- **OGC API Features:** it is vector data, but `numberMatched` is optional. One server capped
  pages at 10 features and QGIS needed minutes to page to the end.

Measured on live services, the downloads themselves fail silently too:

- **SoilGrids over WCS 2.0:**
  - nodata comes back as an untagged 0, so the mean pH over Mandakini drops from 5.96 to 5.23;
  - the native CRS code, `EPSG:152160`, is unknown to PROJ;
  - the range type gives junk units for pH×10.
- **Esri Terrain3D:** its advertised 0.6 m pixel is the finest level of a mosaic. Over the
  Himalaya, `exportImage` returned one value for a 10 km window.

## Decision

1. **Two paths, named for what they are.**
   - `layers.add_web` gains `oapif`, `wcs`, `arcgis_map` and `vector_tiles`. The last three
     carry `display_only` with the reason, and point to the download tool.
   - A new `web.download_coverage` fetches values.
2. **Downloads stay on the service's own grid.**
   - The AOI is snapped outward to the native grid and requested in the native CRS without
     scaling:
     - WCS 2.0.1 uses trim subsets;
     - WCS 1.0 uses a BBOX and size at the native pixel size;
     - ImageServer `exportImage` uses nearest neighbour and no raster function.
   - Requests are tiled under the server's limits.
   - Every tile is checked against the grid it was asked for (pixel size, alignment, size).
     Otherwise the download is refused with `resampled_by_server`; this catches axis-order
     and pixel-centre/corner errors.
   - The grid convention (origin at pixel centre or corner) is decided from the envelope, not
     assumed. MapServer uses corners in WCS 1.0 and centres in 2.0.
3. **Nodata, CRS and units are explicit.**
   - **Nodata:** written from the service description or the caller. `auto` uses WCS 1.0
     when only 1.0 declares nodata. Zeros that look like missing data are flagged
     (`nodata_suspect`, `nodata_unknown`).
   - **CRS:** known pseudo-codes are resolved (ISRIC `EPSG:152160` → `ESRI:54052`); an
     unknown code needs `crs`.
   - **Units:** known services convert their units (SoilGrids factors). Other services say
     that units are unknown.
4. **The values themselves are checked.** One value over the whole window is critical and
   marks the result incomplete (`constant_values`). Runs of identical neighbours
   (`blocky_values`) show a source coarser than the grid. A coarser ImageServer
   `pixel_size` is allowed, but labelled as nearest-neighbour samples.
5. **OGC API Features completeness:**
   - layers are counted within a time budget and compared with `numberMatched`;
   - `count_unverified` when there is no total;
   - `oapif_incomplete` (critical) when paging stopped short.

## Alternatives considered

- **Warn on WCS layers but allow them for analysis:** the values depend on the view, so
  results would not be reproducible.
- **GDAL's WCS driver for downloads:** it fails on unknown CRS codes ("Unable to interpret
  coverage CRS 'EPSG/0/152160'"). It also reads blocks at whatever resolution is asked for,
  and its server-quirk switches would need per-server tuning. Direct requests with
  verification are simpler and report exactly what went wrong.
- **Trust advertised metadata (nil values, units, pixel size):** each of these was wrong on
  at least one major service.

## Consequences

- An agent can still look at any of these services, and it gets measurement-grade rasters
  through one tool, with the reasons when that is not possible.
- WCS coverages with time or elevation axes are refused for now; slicing comes with the STAC
  and datacube work.
- Secured ImageServers (token) and WCS 1.1 are not supported yet.
