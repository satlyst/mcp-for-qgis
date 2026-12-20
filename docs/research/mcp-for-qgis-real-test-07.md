# MCP for QGIS real-data test 07: styling

- **Date:** 2026-12-10
- **Build:** branch `feat/styling`, QGIS 3.44.16 headless
- **Method:** the agent script against the real `mcp-for-qgis serve`. Every style was rendered with
  `map_render` and the image inspected.
- **Data:** Natural Earth 110m countries (a remote zip) and the Copernicus GLO-30 tile N30E079
  (remote COG). Scratch files were deleted afterwards.

## Result

| Style | Result |
| --- | --- |
| Countries graduated by `pop_est` (lowercase), YlOrRd, Jenks 5 classes | right: China and India darkest, USA, Brazil, Indonesia, Nigeria next; legend breaks returned |
| Categorized by `continent`, outlines, labels by `name` | right: South Asia view, all one class (Asia), clean labels |
| DEM pseudocolour, Turbo, 2–98 % stretch | 1,141–6,168 m scale returned; image right |
| Hillshade of the DEM in degrees, automatic z-factor | right relief (z = 1.04e-05, `geographic_dem` info) |
| Hillshade with `z_factor: 1` on the DEM in degrees | almost black (F31) |

## Findings and fixes

| # | Finding | Severity | Fix |
| --- | --- | --- | --- |
| F31 | `z_factor: 1` on a DEM in degrees gave an almost black hillshade with no warning (the classic metres-vs-degrees trap) | medium | `z_factor_in_degrees` warning; leaving `z_factor` out picks the degree-to-metre factor |
| F32 | QGIS's live hillshade renderer shows a faint regular grid at full resolution and a hatched texture when zoomed out. It happens on degree and UTM DEMs alike; provider resampling (average or bilinear) does not remove it; GDAL's and Processing's hillshades of the same pixels are clean | low (cosmetic) | open (QGIS renderer). The tool description says to compute a hillshade with `processing native:hillshade` for finished maps |
