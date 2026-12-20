# Benchmark 01: nkarasiak/qgis-mcp on a real hydrology task

| | |
|---|---|
| Date | 2026-12-10 |
| Tool under test | [nkarasiak/qgis-mcp](https://github.com/nkarasiak/qgis-mcp) v0.16.0 (commit `7234ba5`), live mode |
| Environment | QGIS 3.44.16 (Ubuntu 22.04, Qt 5.15.3, GRASS provider), server on Python 3.12 |
| Agent | Claude Code (Claude Opus 5.5), with the project owner observing in QGIS |
| Task | Mandakini catchment analysis (basin of the 2013 Kedarnath flood): DEM prep → sinks → flow → catchment → streams + Strahler → statistics → A3 PDF map → self-check |
| Data | Copernicus GLO-30 DEM (2 tiles), OpenStreetMap rivers/lakes/glaciers/settlements/roads |

## Outcome

**All 8 steps completed, and the result is correct.**

| Result | Value | Check |
|---|---|---|
| Catchment area | **1,642.2 km²** (1,824,689 cells × 900 m²) | Published ≈ 1,600–1,650 km² ✔ |
| Elevation | 614 – 6,964 m, mean 2,699 m | Plausible (Rudraprayag ~ 610 m; Kedarnath peaks ~ 6,900 m) ✔ |
| Mean slope | 30.4° (max 74.6°) | Plausible for the Garhwal Himalaya |
| Area > 4,000 m | 16.5 % (≈ 272 km²) | |
| Glacier cover (OSM) | 56.0 km² (3.4 %) | After fixing a silent units bug (see F3); OSM glacier mapping may be incomplete |
| Settlements in catchment (OSM) | 525 (3 towns, 52 villages, 470 hamlets) | Kedarnath, Gaurikund, Sonprayag, Guptkashi, Ukhimath inside; Rudraprayag on the Alaknanda bank, outside ✔ |
| Stream network | 994 segments, 1,089 km, max Strahler order 6 (threshold 0.9 km²) | |
| Main stem | 63.7 km by max accumulation (follows the Son Ganga at Sonprayag); **longest flow path 80.5 km** to Chorabari | Published Mandakini length ≈ 81 km ✔ |
| Map | A3 landscape PDF, 300 dpi: hillshade + hypsometric tint, catchment, streams by order, glaciers, lakes, labelled key places, UTM grid, legend, scale bar, north arrow, statistics, attribution | Visually checked through renders/previews ✔ |

Outputs: `~/dev/qgis_benchmark/work/` (`mandakini.qgz`, `mandakini_map.pdf`, rasters and GeoPackages).

Effort: about 95 MCP tool calls, **7 of them `execute_code`** (1 failed on my mistake), 0 human interventions.

## What worked well

- **Health check:** `diagnose` confirmed QGIS, plugin/server version match and providers in one call.
- **Algorithm search** (`list_processing_algorithms`) found GRASS `r.watershed`, `r.water.outlet`, `r.stream.extract` and native `fillsinkswangliu` immediately.
- **Background jobs** for native algorithms (`start_processing_job` / `get_processing_job`) were simple and fast.
- **Error messages were mostly actionable.** For example, "grass:r.watershed must run on QGIS's main thread … Use execute_processing", and `execute_code` tracebacks that note "changes the script made before it failed are kept".
- **Warnings are surfaced** (GDAL colour-table messages from GRASS).
- **Images reach the model:** `render_map` returns real MCP image content, so the agent could see that the hillshade covered everything and that the cartography was poor, and fix both. This was essential for map quality.
- **Small, useful helpers:** `transform_coordinates`, `sample_raster_values` (with `outside_extent` diagnostics), `evaluate_expression`, `get_layer_extent`.

## Findings (problems), by severity

### Correctness

- **F3 – Silent units bug (serious).** `evaluate_expression` with `aggregate(…, $area)` on an EPSG:4326 layer returned **0.00527 (square degrees)**, although the project ellipsoid was EPSG:7030 and area units were m². The glacier area came out as **0 km²** with no warning. It was caught only because the agent sanity-checked it ("impossible for a basin reaching 6,964 m"). A less careful agent would have reported 0.
- **F1 – Hidden traps in algorithm defaults.** `gdal:buildvirtualraster` defaults to `SEPARATE=True` (stacks tiles as bands instead of mosaicking). Nothing warns about this.
- **F2 – Enum parameters are opaque.** `get_algorithm_help` shows enums as `"type":"enum","default":"0"` **without the option list** (`RESAMPLING`, `RESOLUTION`, `DATA_TYPE`, `GRASS_OUTPUT_TYPE_PARAMETER`, `PREDICATE`). The agent had to guess `GRASS_OUTPUT_TYPE_PARAMETER=2` (line) and recall `PREDICATE=[6]` ("are within") from memory. A wrong guess fails silently with the wrong output type or selection.

### Coverage gaps, so the escape hatch was needed

- **F4 – No Strahler ordering** anywhere (GRASS `r.stream.order` is an add-on, not installed). The agent implemented it in PyQGIS via `execute_code`, along with main-stem and longest-flow-path tracing.
- **F5 – Cartography tools are too coarse.** `set_layer_style` offers single/categorized/graduated + ramp name only: no stroke width, outline-only polygons, opacity per symbol, blend modes, rule-based renderers or label filters. `set_layer_labeling` labels *all* features. All usable styling needed `execute_code`.
- **F6 – Layouts are limited.** `create_layout` always makes A4 (no page size). `add_layout_map` has no extent or scale. There are no grid, no north-arrow or legend-filtering options. The whole A3 layout was built in `execute_code`.
- **Net effect:** the "safe" tool surface covered data prep and analysis, but **every non-trivial cartographic step and every missing algorithm went through arbitrary code execution**, which is the least safe and least reviewable path.

### Consistency and ergonomics

- **F7 – Inconsistent layer references.** `execute_processing` accepts file paths or layer IDs, but `zonal_statistics`, `get_layer_features` and others accept only loaded layer IDs. That cost extra `add_vector_layer` round trips.
- **F8 – Outputs aren't loaded or returned uniformly.** `zonal_statistics(output_path=…)` returns only the path, so you must load the layer to read results. `execute_processing` returns no output summary (feature count, extent, statistics), so every step needs a follow-up call to check the result.
- **F9 – New layers go on top.** A hillshade added last hid every vector. There's no "insert below" option or sensible default (e.g. rasters below vectors).
- **F10 – Layer IDs are long generated strings** (`streams_catchment_d0fc10e1_…`). They are hard to predict, and they caused one cascade of errors when I chained calls.

### Long-running work and UX

- **F11 – GRASS algorithms block QGIS.** They must run on the main thread, so they can't be background jobs. A long `r.watershed` freezes the UI with no progress (here ~seconds; at regional scale it could be minutes). There's no progress reporting for foreground calls.
- **F12 – The default 55 s timeout** is too short for regional raster work. The agent has to know to raise it.

### Safety observations

- `execute_code` was available by default and was **required** to finish the task (7 calls), with no approval prompt in QGIS.
- `remove_layer` is described as irreversible; there's no confirmation and no undo. (Here it removed only project layers, not files.)
- No input file was modified (all outputs went to new files), but nothing in the tool layer enforced that.

### Context cost

- 126 tools listed up front. Tool schemas loaded on demand by the client kept this manageable here, but a client without deferred loading would carry the whole list.
- `sample_raster_values` returned verbose per-point objects (121 points ≈ 12 KB). A compact array or grid format would cut this by about 5×.

## Implications for MCP for QGIS (requirements)

| # | Requirement | From |
|---|---|---|
| R1 | Generated Processing schemas must include **enum option labels**, and accept labels as well as indices (`"RESAMPLING": "bilinear"`) | F2 |
| R2 | **Units-safe measurement tools/expressions**: area/length always in project units with ellipsoid; warn when computing area/length on geographic CRS | F3 |
| R3 | **"Trap" warnings** for known dangerous defaults (e.g. `buildvirtualraster SEPARATE`) via per-algorithm hints | F1 |
| R4 | **Hydrology toolset**: Strahler/Shreve order, main stem, longest flow path, outlet snapping that is confluence-aware (snap to the named river / within accumulation range) | F4 |
| R5 | **Cartography toolset** with real symbology control (stroke/fill/opacity/blend/rule-based/label filters), sensible layer-order defaults, A-series page sizes, map extent/scale, grids, north arrow, legend filtering | F5, F6, F9 |
| R6 | **Uniform refs**: every tool accepts layer ID, layer name or file path (`LayerRef`) | F7, F10 |
| R7 | **Output summaries** on every processing result (counts, extent, raster stats, CRS) so one call is enough | F8 |
| R8 | **GRASS without freezing**: run GRASS in a subprocess-backed job with progress, not on the main thread | F11 |
| R9 | **Job handles by default** for long work; no blind fixed timeout | F12 |
| R10 | Cover the common needs with safe tools, so `execute_code` becomes rare; when it is used, require approval in live mode and log it | Safety |
| R11 | Compact result encodings for bulk samples | Context cost |
| R12 | Add Task 01 (with these reference values) to the MCP for QGIS eval suite; qgis-mcp v0.16.0 scores: completion 8/8, correctness ✔ only with agent self-checks, 7 code executions | All |
