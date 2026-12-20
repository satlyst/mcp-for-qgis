# MCP for QGIS real-data test 02: vector data, project lifecycle, discovery and recovery

- **Date:** 2026-12-10
- **Build:** branch `fix/real-qgis-findings` (after test 01), QGIS 3.44.16 headless, GDAL 3.4.1
- **Method:** same as test 01. A script plays the agent over MCP stdio against the real
  `mcp-for-qgis serve`, and reads only what an agent would see.
- **Data:**
  - Natural Earth 110m countries, read straight from the remote zip through
    `/vsizip//vsicurl/`.
  - OpenStreetMap waterways and glaciers for the Kedarnath valley, from an Overpass extract
    of 450 KB. It was deleted after the test.
- **Covered:**
  - vector processing (extract, field calculator, statistics, reproject, buffer);
  - `project.new`, `project.set_crs`, `project.save` and `project.open`;
  - `layers.remove` and `layers.info`;
  - `search_tools`, `describe_tools`, and unknown-tool suggestions;
  - killing the host mid-session;
  - `mcp-for-qgis doctor`;
  - progressive and eager modes.

## Result

| Check | Value | Verdict |
| --- | --- | --- |
| India area, `$area` | 3,142,892 km² (was **3,444,051**, 9.6% too high) | right after fix F19 |
| India area, `area($geometry)` | 277.9 (square degrees) | now critical warning |
| OSM streams, 137 ways | 451.5 km total, longest 91.6 km | plausible |
| 100 m dissolved river buffer | 87.5 km² (≈ 451 km × 0.2 km, less overlaps) | consistent |
| OSM glaciers, 16 polygons | 99.4 km² | plausible |
| Save → new → reopen | layers and CRS intact; temporary layers warned | right |
| Host killed between calls | next call recovers, `host_restarted` critical | right after fix F20 |
| `mcp-for-qgis doctor` | host up in 0.5 s, 3 toolsets, 12 tools | right |
| Modes | progressive 11 tools, eager 16 | right |

## Findings and fixes

| # | Finding | Severity | Fix |
| --- | --- | --- | --- |
| F15 | A file with several layers (OSM, GeoPackage) silently opened its first layer: `rivers.osm` loaded its *points* as "rivers" | high | `layers.add` refuses with `multiple_layers` and lists each sublayer's source and geometry |
| F16 | Two layers could share a name; every later call by name failed as ambiguous | medium | new layers get unique names (`name_2`), with an info `renamed` warning; duplicates already in a project stay ambiguous |
| F17 | `/vsizip//vsicurl/…zip/x.shp` would not open: our `CPL_VSIL_CURL_ALLOWED_EXTENSIONS` default blocked it, and the error gave no reason | high | default removed; open failures include GDAL's own message |
| F18 | `search_tools` never reached the 729 Processing algorithms ("reproject a layer" found only layer tools) | high | `search_tools` also returns matching algorithms, and processing search ignores filler words |
| F19 | `project.new` left the project without an ellipsoid, so `$area` in degrees was converted with an equatorial factor (India +9.6%); `area($geometry)` silently returned square degrees | **critical** | the project CRS now sets its ellipsoid (as in QGIS desktop) and `project.info` reports it; expressions get `planar_measure_in_degrees` / `no_ellipsoid` critical warnings |
| F20 | A host killed just before a read-only call returned `host_error` instead of recovering | medium | read-only calls are retried once on a fresh host |
| F21 | "slope" ranked "DTM filter (slope-based)" above Slope | low | exact-name matches rank first; shorter names break ties |
| — | After Processing initialises, GDAL raises exceptions; opening an unreadable file became `internal_error` | medium | GDAL calls handle both modes |
| — | QGIS 4 deprecates `supportedOutputRasterLayerExtensions` (failed CI on QGIS latest) | medium | the newer API is used when present |

Each fix has a regression test in `packages/mcp-for-qgis-host/tests/test_real_findings.py`,
`test_processing.py` or `packages/mcp-for-qgis/tests/test_mcp_server.py`.

## Still open (feeds the roadmap)

- `mcp-for-qgis doctor` does not yet check Processing providers (GDAL, GRASS) or remote reads.
- No tool reads feature attributes or samples raster values directly. Statistics need a
  Processing round trip.
- Long runs still block the host: the job engine is next.
