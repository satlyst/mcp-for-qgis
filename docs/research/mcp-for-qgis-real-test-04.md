# MCP for QGIS real-data test 04: map rendering

- **Date:** 2026-12-10
- **Build:** branch `feat/render`, QGIS 3.44.16 headless
- **Method:** the agent script against the real `mcp-for-qgis serve`. Images were saved and inspected.
- **Data:** the Copernicus GLO-30 tile N30E079, read remotely through `/vsicurl/`, plus Natural
  Earth countries from the remote zip. The data was deleted after the test.

## Result

| Render | Result |
| --- | --- |
| The remote DEM tile in UTM, 800 px | right (valley network visible), 3.5 s over the network |
| Hillshade of the clipped and warped DEM | right (Kedarnath glaciers and valleys) |
| India from Natural Earth, EPSG:4326 extent | right; layers drawn top first |
| Full-size 4000 px PNG saved to disk | 1.9 MB; the model got a 1568 px copy |

## Findings and fixes

| # | Finding | Severity | Fix |
| --- | --- | --- | --- |
| F25 | A clip window starting at 78.95°E on a tile that starts at 79°E padded the DEM with a strip of 0 m "terrain" (no nodata value). The hillshade showed a flat grey band; nothing warned | **critical** | new post-run check `output_beyond_input`: critical when the output has no nodata value, a warning otherwise |
| F26 | A polygon filling the whole view was reported as "nothing visible was drawn" | low | `blank_render` (background only) and `uniform_render` (one opaque colour) are now told apart |
