# Benchmark 01 rerun: Mandakini catchment through MCP for QGIS

- **Date:** 2026-12-10
- **Build:** `main` after PRs #14 (data I/O) and #15 (layouts), QGIS 3.44.16 headless, `mcp-for-qgis serve`
  in progressive mode (14 tools listed, about 10.5k characters of tool definitions)
- **Method:** the same task prompt as the baseline (`TASK_01_mandakini_catchment.md`); Claude acted
  as the agent, one MCP call at a time through a persistent stdio session, reading each result
  before the next call. Data was re-downloaded (Copernicus GLO-30 tiles, a fresh Overpass extract).
- **Baseline:** nkarasiak/qgis-mcp v0.16.0, about 95 calls, 7 of them `execute_code`.

## Result

| | Baseline (qgis-mcp) | MCP for QGIS |
| --- | --- | --- |
| Steps completed | 8 of 8 | 8 of 8 (step 5 with a proxy, see below) |
| Tool calls | ~95 | **86** (9 errors, 4 of them my own blind chaining) |
| `execute_code` | **7** (required) | **0** (not available) |
| Time in tools | not measured | 19 s |
| Wall time | not measured | ~8 min, including a side trip to fix CI |
| Result text returned | not measured | 178k characters (most of it in describe output and logs, since fixed) |

| Result | Baseline | MCP for QGIS |
| --- | --- | --- |
| Catchment area | 1,642.2 km² (1,824,689 cells) | **1,642.1 km²** (ellipsoidal; 1,824,689 cells) |
| Elevation | 614 – 6,964 m, mean 2,699 m | 614 – 6,964 m, mean 2,699 m |
| Mean slope | 30.4° | 30.4° |
| Area above 4,000 m | 16.5 % | 16.5 % |
| Glaciers (OSM) | 56.0 km² (3.4 %), after a silent 0 km² units bug | 56.0 km² (3.4 %), right first time |
| Settlements in catchment | 525 (3 towns, 52 villages, 470 hamlets) | 525 (3 / 52 / 470); Rudraprayag correctly outside |
| Streams | Strahler order (via `execute_code`), max 6 | **classes by upstream area** (no Strahler tool installed) |
| Main stem | 80.5 km longest flow path (via `execute_code`) | 75.5 km along the OSM Mandakini line |
| Map | A3 PDF, built entirely in `execute_code` | A3 PDF from `layout.create_map` + `layout.export` (2 calls, preview checked) |

The analysis numbers match the baseline exactly. What the baseline needed raw Python for (merge,
layout, styling, area units) took ordinary tools here. Two things are still missing: Strahler order
and flow-path tracing.

## What worked

- **The `SEPARATE` caution** on `gdal:buildvirtualraster` prevented the baseline's band-stack
  mistake: the mosaic was right in one call.
- **Outlet snapping without code:** `raster.sample` on an 11×11 grid of accumulation values showed
  the confluence directly. The Mandakini cells were positive (1.82 M), the Alaknanda's negative
  (flow from outside the DEM), so the snap was unambiguous.
- **The `flow_from_outside` warning** explained the negative accumulation. The positive outlet
  value proved the catchment complete.
- **Validation errors were enough to fix every bad parameter in one retry**, for example
  `unknown property 'drainage' ... Known properties: input, coordinates, ...` and
  `'CALC_METHOD'. Did you mean 'METHOD'?`.
- **Silent GRASS failure caught:** `r.to.vect` with column `order` (a reserved SQL word) reported
  success but wrote nothing. MCP for QGIS raised `output_missing` instead of handing back a missing
  layer.
- **Layouts:** a full page in one call, checked from the returned preview. The preview showed
  three real problems, two of them MCP for QGIS's own (M1, M2 below).

## Findings

| # | Finding | Severity | Status |
| --- | --- | --- | --- |
| B3 | `processing_describe` repeated every parameter (list + JSON Schema) with null fields: 14k characters for `r.watershed` | high (context) | **fixed**: compact list, schema on request (4.7k) |
| B10 | Logs carried GDAL/GRASS progress counters: 13k characters for one `gdal_calc` run | high (context) | **fixed**: counters dropped, lines capped |
| B2 | `processing_search "merge raster virtual"` found nothing: every word had to match | medium | **fixed**: one word may miss in queries of 3+ words (ranked lower) |
| B1 | `describe_tools` returned output schemas: 6k characters for two tools | medium | **fixed**: on request |
| B11 | `output_missing` said "see the log in details", but the log was not there | medium | **fixed** |
| B12 | `'Min'` was answered with "Did you mean 'Median'?" | low | **fixed**: abbreviations first ("Minimum or Minority") |
| M2 | `layout.create_map` with `extent` = a layer name put the data on the frame edge (outlet cut off) | medium | **fixed**: padded like the default extent |
| B18 | Layers cannot be renamed, so legends show file names (`glaciers_c`) | medium | **fixed**: `layers.rename` |
| B4 | No Strahler/Shreve order, main stem or longest flow path (SAGA and GRASS add-ons not installed) | **high** | open: R4 hydrology toolset (native algorithms in MCP for QGIS's own provider) |
| B8 | No way to evaluate an expression or aggregate (`sum($area)`): areas need "Add geometry attributes" plus a read | medium | open: `layers.aggregate` / expression tool |
| B9 | Ellipsoidal areas on an EPSG:4326 layer are shown next to `units: degrees` | medium | open: state units per computed field |
| M1 | The map frame keeps the page's aspect, so a tall basin leaves blank data edges | medium | open: fit the frame to the extent |
| M3 | Raster legend reads "Band 1 (Gray)" with raw min/max | low | open |
| M4 | The scale bar box covers data near the outlet (no collision check) | low | open |
| B16/B17 | No terrain colour ramp; graduated lines cannot vary width, and Blues' first class is nearly white | low | open: style presets |
| B6 | `raster.sample` of 121 points returned 16.6k characters | low | open: compact form |

## Takeaways

1. **Safe tools cover the task.** The baseline's seven `execute_code` calls are gone. The two
   remaining gaps (Strahler order, flow paths) are hydrology algorithms MCP for QGIS should ship itself
   (R4), since QGIS does not provide them without add-ons.
2. **Context cost now matters more than capability.** The biggest waste was describe output
   and logs, and both are fixed. Next would be compact sampling and feature reads.
3. **The preview loop works.** The agent found M1/M2/M3 by looking at the returned page.
