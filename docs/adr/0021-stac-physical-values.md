# ADR-0021: STAC search and load with per-catalogue physical values

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research:** [web-services-research.md](../research/web-services-research.md) §2.2, §2.3, §3.3, §3.4
- **Validation:** [web-services-validation.md](../research/web-services-validation.md)

## Context

Agents asked for "Sentinel-2 over this valley in November" need three things: the right
scenes, the right pixels, and the right numbers. Measured on Earth Search, Planetary Computer
and Copernicus Data Space, each step fails without any error:

- **Scenes:**
  - search results are paged, and Planetary Computer gives no total;
  - Planetary Computer lists each 2023 acquisition twice (the original and a 2024
    reprocessing);
  - `eo:cloud_cover` is per scene, not per area.
- **Numbers:** the DN → reflectance rule differs by catalogue, and following the metadata
  is wrong:
  - Earth Search's older collection removed the −1000 offset from the pixels but still
    publishes `offset: -0.1`, so following it gives 80 % negative red reflectance;
  - Planetary Computer publishes no scale or offset, and keeps the offset for processing
    baseline ≥ 04.00.
- **Pixels:**
  - Landsat thermal advertises its 100 m sensor resolution, but is delivered on a 30 m grid;
  - adjacent tiles can be in different UTM zones;
  - COG overviews have unknown resampling.
- **Access:** Planetary Computer needs SAS tokens. Earth Search Landsat and CDSE serve `s3://`
  paths that need credentials.

## Decision

1. **`stac.search`**
   - Pages to the end (GET or POST `next`).
   - Compares the count with `numberMatched`, else says the total is unknown.
   - Removes reprocessing duplicates: per (collection, platform, tile, sensing time) it keeps
     the highest baseline or the latest processing.
   - Measures each item's and each date's share of the AOI on the ellipsoid.
   - Lists the assets with the rule that will turn them into physical values.
2. **`stac.load`** writes one Float32 GeoTIFF:
   - **Grid:** one CRS (the given one, or the item CRS covering most of the AOI), snapped
     to the items' own pixel grid.
   - **Pixel sizes** come from `proj:transform` or the file, never `gsd`.
   - **Overviews** are never read.
   - **Resampling:** `auto` uses nearest at native size and average when coarser.
   - **Class bands** stay classes (nearest/mode).
3. **Physical values from a tested per-catalogue rule table, not from metadata alone.**
   - The table covers Earth Search old/C1, Planetary Computer by baseline, CDSE asset
     scale/offset, and Landsat C2 SR/ST.
   - When the table overrides the catalogue's metadata, the result says so
     (`metadata_overridden`).
   - Unknown products are left as stored (`scale_unknown`).
4. **A plausibility guard for reflectance:** if more than 25 % of pixels are below −0.02, or
   more than 1 % above 1.6, the result is critical and marked incomplete. A wrong offset
   cannot pass as data.
5. **Cloud masking per item, before mosaicking**, from that item's SCL or QA_PIXEL, so a
   pixel's mask belongs to the item that supplied it. The result reports the share of the
   observed AOI with no clear observation.
6. **Access:**
   - Planetary Computer URLs are signed and re-signed before expiry.
   - `s3://` assets without credentials stop with `credentials_required` and say how to set
     them up, or point to the public alternative.

## Alternatives considered

- **odc-stac / stackstac:** these are good libraries, but they add dask/xarray to the QGIS
  host and still apply `raster:bands` as published, which is the bug above. GDAL Warp on
  `/vsicurl/` is already in every QGIS.
- **GDAL STACIT:** 3.4 caps items at 1000 by default and does not apply scale or offset.
- **Trusting `raster:bands`:** wrong on the most-used Sentinel-2 collection.

## Consequences

- One acquisition loaded from Earth Search's two collections gives identical reflectance;
  Planetary Computer agrees on the mean. The pixels differ, because the catalogues hold
  different ESA productions, so the catalogue is part of provenance.
- The rule table needs care as catalogues change: a new collection falls back to its
  metadata, and the plausibility guard is the backstop.
- Not yet covered:
  - automatic signed-URL providers beyond Planetary Computer;
  - CDSE via OIDC;
  - time-series stacks (one file per date, for now).
