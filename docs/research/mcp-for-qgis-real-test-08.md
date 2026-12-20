# MCP for QGIS real-data test 08: data in and out

- **Date:** 2026-12-10
- **Build:** branch `feat/data-io`, QGIS 3.44.16 headless
- **Method:** realistic files of every common kind opened, exported and reopened; live public
  services (OSM and OpenTopoMap tiles, terrestris OSM-WMS, a Mundialis GeoServer WFS, an Esri
  sample ArcGIS service). Renders were inspected. Scratch files were deleted afterwards.

## Result

| Case | Result |
| --- | --- |
| CSV with `lon`/`lat` columns | points in EPSG:4326 (`crs_assumed` info) |
| Semicolon CSV with decimal commas (`79,10`) | points at 79.1, 30.5 (right) |
| CSV with WKT, CSV with easting/northing | refused without `crs` (with the right hint); placed with it |
| Plain CSV table | `table`, no CRS warning |
| GeoPackage and KML with two layers each | refused with the layer names; opened with `sublayer` (case-insensitive) |
| Two-variable NetCDF | variables listed (`tmax`, `rain`); `sublayer` opens one |
| Export to .gpkg (+ a second layer into the same file), .shp, .geojson, .kml, .csv, .tif, COG | all reopened and counted; COG has `LAYOUT=COG` |
| WFS, 51 features, page size 10 | all 51 fetched, `wfs_complete` |
| WFS capped at 20 features | **`wfs_incomplete` critical**: QGIS still reports 51 features |
| OSM tiles over the Kedarnath valley | right map (Kedarnath, Ukhimath, Rudraprayag) |

## Findings and fixes

| # | Finding | Severity | Fix |
| --- | --- | --- | --- |
| F33 | A CSV with lon/lat columns opened as a table without geometry: points could not be mapped | high | CSVs go through QGIS's delimited-text provider: coordinate/WKT columns, delimiter and decimal comma detected; CRS assumed only for lon/lat, else required |
| F34 | A one-variable NetCDF could not be opened at all: QGIS also lists it as an MDAL mesh, so it was refused as "2 layers" | high | only layers of the requested kind count; `sublayer` picks one by name |
| F35 | **An export overwrote the CSV a layer was reading.** The in-use guard compared paths, but a CSV layer's source is a `file://` URI. The same hole was in `processing.run` | **critical** | layer sources decoded through the provider registry |
| F36 | **A filtered export wrote every feature.** `SaveVectorOptions` has no `filterExpression`; setting it silently created a Python attribute QGIS never read. Caught by the new reopen-and-count check (`export_incomplete`) | **critical** | write a materialised copy of the matching features |
| F37 | XYZ basemaps rendered blank: the tile URL was percent-encoded differently from QGIS's own encoding | high | URI built with `QgsDataSourceUri` |
| F38 | A plain table warned `missing_crs` (critical) | low | tables are kind `table`, no CRS warnings |
| F39 | Multi-layer KML listed its folders as "table" | low | "geometry not yet known" |
| F40 | ArcGIS layers were named "MapServer" | low | the layer's own name from the service |
