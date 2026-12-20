---
name: prepare-data
description: Load layers and check them (CRS, units, no-data, geometry validity, completeness) before any measurement or analysis.
toolsets: [layers, crs, processing, map]
version: 1
---
# Prepare data for analysis

Most wrong GIS answers come from data that was never checked: degrees used as metres, a
missing no-data value counted as elevation, a layer with half its features invalid. Do these
steps before measuring anything, and report what you found.

## 1. Load
- `layers_add(source=<absolute path or URL>)`. CSV with coordinates: give `x_field`/`y_field`
  and `crs`. GeoPackage/NetCDF with several layers: pick one with `sublayer`.
- Read the WARNINGS at the top of the result first.

## 2. Check each layer
Call `layers_info(layer=...)` and check:
- **CRS**: `missing_crs` is critical; never guess a CRS silently, so ask or look for a
  `.prj`/metadata. `geographic_crs` / `non_metric_units` mean distances and areas need a
  projected CRS.
- **Rasters**: no-data value (`no_nodata` warning), scale/offset (`scaled_raster`), units of the
  values (elevation in m? reflectance 0-1?), pixel size in CRS units.
- **Vectors**: feature count (`empty_layer`, `unknown_feature_count`), geometry type, fields.
- **Extent**: do the layers overlap? Use `map_render(layers=[...])` and look at the image.

## 3. Pick a metric CRS when you will measure
- `crs_suggest_projected(layer=...)` proposes a projected CRS (UTM zone or national grid) for the
  data's location.
- Reproject vectors with `processing_run(algorithm="native:reprojectlayer",
  parameters={"INPUT": ..., "TARGET_CRS": "EPSG:....", "OUTPUT": <path>})`; rasters with
  `gdal:warpreproject` (choose the resampling: nearest for classes, bilinear for continuous
  values).
- Areas and lengths from `expressions_aggregate` are already ellipsoidal (units stated), so a
  reprojection is not needed just to sum areas.

## 4. Validity and completeness
- `processing_run(algorithm="native:checkvalidity", ...)` counts invalid geometries; repair with
  `native:fixgeometries` and say how many were fixed.
- Compare counts against the source (rows in the CSV, features on the service). A WFS or OGC
  API layer that comes back partial says so (`complete=false`).
- `layers_field_stats(layer, field)` shows NULLs, min/max: look for sentinel values such as
  -9999 or 0 used for "unknown".

## 5. Report
State, per layer: CRS and units, count/extent, no-data handling, what you fixed and what you
could not. Only then start the analysis.
