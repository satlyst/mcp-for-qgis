# MCP for QGIS real-data test 01: Mandakini catchment through the real MCP server

- **Date:** 2026-12-10
- **Build:** `main` after PR #7 (processing toolset), QGIS 3.44.16 headless, GDAL 3.4.1
- **Method:** a script plays the agent. It starts `mcp-for-qgis serve`, calls tools over MCP stdio, and
  reads exactly what an agent would see.
- **Data:** Copernicus GLO-30 DEM tiles N30E078 and N30E079, read from the public AWS bucket
  through `/vsicurl/`. Only clipped and warped extracts were written to disk, and they were
  deleted after the test.
- **Workflow:** mosaic, warp to UTM 44N, slope, `r.watershed`, outlet, polygonise, area and
  zonal statistics, save project.

## Result

- **When used correctly, the chain gives the right answer.**
  - Catchment area: **1,642.24 km²**. Benchmark 01 gave 1,642.2 km²; the published value is
    about 1,600–1,650 km².
  - Maximum elevation: **6,963.98 m** (Benchmark 01: 6,964 m).
  - Mean slope: **30.47°** (Benchmark 01: 30.4°).
- **Getting there needed three corrections that MCP for QGIS did not prompt for.**
  - The first answer was **808 km²**: the DEM was too small and the outlet sat on a hillslope.
  - The second was **1,525 km²**: the catchment ran into the DEM's western edge.
  - The first snap attempt landed on the **Alaknanda** (3,098 km²): at a confluence, snapping to
    "the largest stream nearby" picks the wrong river.
  - All of these were silent before this test. After the fixes below, each one raises a
    critical warning.

## Findings and fixes

| # | Finding | Severity | Fix |
|---|---|---|---|
| F1 | `gdal:buildvirtualraster` defaults `SEPARATE=true`, giving a band stack instead of a mosaic; no warning | critical | `RISKY_DEFAULTS` table; `describe` shows a `caution`; `run` warns when the default is used |
| F2 | GDAL algorithms have empty descriptions and search summaries | major | Fall back to the wrapped command (`gdalbuildvrt`) and its gdal.org URL |
| F3 | Remote rasters: about 9 s per open, about 80 s of output statistics, without cloud GDAL options | major | Host sets `GDAL_DISABLE_READDIR_ON_OPEN`, HTTP/2 multiplexing, range merging and `VSI_CACHE` by default (statistics 9.9 s → 2.3 s; VRT step 21 s → 5 s) |
| F4 | Meta-tools returned a different result shape from every other tool | minor | Meta-tools use the standard envelope (`data`, `warnings`, `complete`) |
| F5 | **Bug:** `/vsicurl/https://…` inputs to `processing.run` were checked as local paths and rejected | blocker | Remote sources pass through unchecked, as in `layers.add` |
| F6 | Output summaries over remote data dominate run time | major | Mostly fixed by F3; keep sampled statistics |
| F7 | No coordinate-transform tool; the pour point had to be projected outside MCP for QGIS | major | Open: M1 CRS toolset |
| F8 | Searching "flow accumulation" did not find `r.watershed` | major | Search also indexes output and parameter descriptions |
| F9 | Catchment cut off at the DEM edge, reported as success | critical | `catchment_truncated` (critical) names the edges and cell counts |
| F10 | Negative `r.watershed` accumulation (flow from outside the DEM) ignored | major | `flow_from_outside` warning |
| F11 | Saved project referenced Processing temp files deleted at session end | major | `project.save` warns `temporary_layers` and sets `complete=false` |
| F12 | Output named after its file collided with the input layer (`basin`), forcing ids | minor | Output layer names are made unique (`basin_2`) |
| F13 | `all_nodata` claimed "only no-data" when a sample missed a 1-cell output | minor | Wording reflects sampling ("empty or nearly empty") |
| F14 | Outlet off the stream gave a 1-cell catchment | critical | `tiny_catchment` (critical) explains how to snap and warns about confluences |

## Still open (feeds the roadmap)

- **Snapping pour points** to the right stream, aware of confluences: a hydrology tool or skill (M3).
  It is the main step an agent cannot yet do inside MCP for QGIS.
- **Raster sampling and identify** at a point, and **feature/attribute reading**: values could only
  be read through `qgis:basicstatisticsforfields` outputs (M1 data toolset).
- **Coordinate transform** (F7).
- **Long jobs:** everything here finished in under 35 s, but country-scale DEMs will not (job
  engine, M1).
