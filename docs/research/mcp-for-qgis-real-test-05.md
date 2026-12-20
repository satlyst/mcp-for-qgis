# MCP for QGIS real-data test 05: reading attributes, sampling rasters, CRS tools

- **Date:** 2026-12-10
- **Build:** branch `feat/data-tools`, QGIS 3.44.16 headless
- **Method:** the agent script against the real `mcp-for-qgis serve`
- **Data:** Natural Earth 110m countries (a remote zip) and the Copernicus GLO-30 tile N30E079
  (remote COG). Nothing was downloaded to disk.

## Result

| Step | Result |
| --- | --- |
| Most populous Asian countries (filter, order, page) | China, India, Indonesia, Pakistan, Bangladesh; total 47, `more` true |
| India as bbox | 68.18–97.40°E, 7.97–35.49°N |
| `field_stats` CONTINENT | 8 distinct; Africa 51, Asia 47, Europe 39 ... |
| Elevation at Kedarnath temple / Badrinath | 3549 m / 3125 m (published: about 3583 m / 3100 m; DSM, 30 m pixel) |
| A point outside the tile | null, `points_outside` warning |
| Latitude and longitude swapped | null, `points_outside` **critical** |
| Sampling with UTM coordinates | transformed to the raster CRS and sampled: 3534 m |
| `suggest_projected` for the DEM | EPSG:32644 (UTM 44N) |
| `crs.info` EPSG:7755 | India NSF LCC, area of use 65.6–97.4°E |

## Findings and fixes

| # | Finding | Severity | Fix |
| --- | --- | --- | --- |
| F27 | `fields: ["name", "pop_est"]` and `continent = 'Asia'` were refused on a layer with `NAME`, `POP_EST`, `CONTINENT`, with no suggestion (the did-you-mean was case-sensitive). QGIS expressions themselves match field names ignoring case | high | fields match ignoring case when the match is unique, with a `field_matched` info warning; the did-you-mean ignores case |
| F28 | `$area > 1000` matched all 177 countries. That is correct (square metres on the ellipsoid), but the units appeared nowhere | low | `measure_units` info warning naming the project's area and distance units |
| F29 | `suggest_projected` for a world layer suggested UTM 31S, with only a warning | medium | areas wider than 60° get EPSG:6933 (equal-area) with Equal Earth and per-zone UTM as alternatives |
