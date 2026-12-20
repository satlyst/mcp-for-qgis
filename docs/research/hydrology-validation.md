# Hydrology toolset: validation

- **Date:** 2026-12-10
- **Design:** [hydrology-toolset-research.md](hydrology-toolset-research.md), [ADR-0018](../adr/0018-hydrology-provider.md)
- **Code:** `mcp_for_qgis_host.hydro` (Processing provider `mcp_for_qgis`, 13 algorithms)
- **Tests:** `packages/mcp-for-qgis-host/tests/test_hydrology.py` (20 tests)

## Algorithms

| Algorithm | Does |
| --- | --- |
| `mcp_for_qgis:hydro_condition` | Breach (Lindsay 2016 hybrid) or fill (priority-flood) depressions |
| `mcp_for_qgis:hydro_flow` | Conditioning, D8 directions (flats resolved), accumulation by D8 / D∞ / MFD in km², m² or cells |
| `mcp_for_qgis:hydro_snap_outlets` | Snaps outlets by `max_area`, `nearest_stream` or `expected_area`, with confluence and other-river warnings |
| `mcp_for_qgis:hydro_watershed` | Catchments of outlets: exclusive or full nesting, area (raster and ellipsoidal), perimeter, edge-fed check |
| `mcp_for_qgis:hydro_streams` | Stream links with Strahler / Shreve / Hack order, area, D8 and smoothed length, drop, slope, plus Horton statistics |
| `mcp_for_qgis:hydro_flow_paths` | Longest flow path and main stem with lengths, sinuosity, slope and a 101-point profile |
| `mcp_for_qgis:hydro_hand` | HAND, plus optional flood depth at a stage and distance to the stream |
| `mcp_for_qgis:hydro_terrain_indices` | TWI, SPI, STI and specific catchment area (MFD, D∞ or D8) |
| `mcp_for_qgis:hydro_morphometry` | 29 morphometric parameters per catchment, hypsometric curve and per-order Horton table |
| `mcp_for_qgis:hydro_stream_threshold` | Drop analysis (Tarboton et al. 1991) with a recommended threshold |
| `mcp_for_qgis:hydro_flow_length` | Downstream, to-stream or upstream flow length |
| `mcp_for_qgis:hydro_basin_analysis` | DEM to catchments, streams, flow paths and morphometry in one run |
| `mcp_for_qgis:hydro_areal_precipitation` | Thiessen, arithmetic, IDW or raster mean depth per catchment |

## Analytic tests (exact answers)

| Case | Expected | Result |
| --- | --- | --- |
| Tilted plane | all east; accumulation = cells upstream | exact |
| Global 1° WGS 84 grid | 510,065,621.7 km² | within 1e-6 |
| 9 m pit, fill | raised to the 10 m spill; volume 9 × 900 m³ | exact; nothing lowered |
| 9 m pit, breach | pit kept; path lowered; depth 9 m | exact; nothing raised |
| Breach over the depth limit | abandoned, then filled | yes |
| Closed plateau with one notch | no sinks; all 81 cells reach the notch | yes |
| Mass balance with a no-data hole | outflow = total area for D8, D∞ and MFD | 1e-12 (D8), 1e-6 (D∞, MFD; float32 fractions) |
| D∞ on a plane sloping 1 east and 0.5 south | 26.57/45 of the flow to SE | exact |
| Horn slope on a plane | hypot(0.10, 0.02) | exact |
| Hand-built tree | Strahler, Shreve, Hack, Rb | exact |
| Y-shaped network | orders (1,1), (1,1), (2,2) | exact |
| Snapping above a confluence | `max_area` jumps below it and warns; `nearest_stream` stays and warns | yes |
| V-shaped valley | HAND = distance × side slope (3 m per cell) | exact |
| D8 encodings | ESRI ↔ GRASS ↔ TauDEM round trip; wrong encoding refused with a hint | yes |
| Staircase at 26.6° | smoothed length within 2 % of the true line | yes |
| Planar valley | hypsometric integral 0.5; catchment cut by the DEM edges flagged critical | yes |
| Nested outlets | exclusive areas sum to the full area | exact |
| Two symmetric gauges | Thiessen weights 0.5 / 0.5 | exact |

The global-area test caught a real error before release: the ellipsoidal zone area used b² instead
of a², which put cell areas on geographic DEMs 0.67 % low.

## Real data: Mandakini at Rudraprayag (benchmark 01)

**Data:**

- Copernicus GLO-30, read straight from the public COGs (`/vsicurl`);
- warped to EPSG:32644 at 30 m, bilinear, over 78.80–79.45 E, 30.15–30.95 N;
- 2,128 × 2,921 = 6.2 M cells.

**Pipeline:** `mcp_for_qgis:hydro_flow` (breach), then the other algorithms on its D8. The outlet is
(305614.555, 3352406.197); the stream threshold is 0.9 km² (the baseline's 1,000 cells).

| Quantity | MCP for QGIS | Baseline (benchmark 01) | Other reference |
| --- | --- | --- | --- |
| Catchment area | **1,642.17 km²** | 1,642.13 km² (`r.water.outlet`) | 1,642.15 km² (MCP for QGIS on GRASS's own directions) |
| Max Strahler order | **6** | 6 | — |
| Stream length (0.9 km²) | 1,100 km (D8), 1,052 km (smoothed) | 1,089 km | — |
| Links | 1,016 | 994 segments | — |
| Longest flow path | **81.04 km** (smoothed), 85.20 km (D8) | 80.5 km | ≈ 81 km published river length |
| Elevation min / mean / max | 629 / 2,699 / 6,964 m | 614 / 2,699 / 6,964 m | — |
| Mean slope | 30.35° | 30.4° | — |
| Mean bifurcation ratio | 3.68 (regression 3.51) | — | 3–5 typical |
| Hypsometric integral | 0.327 | — | — |
| Edge-fed | no | — | — |

The minimum elevation differs because the baseline's outlet cell sat slightly further downstream.

**Cross-check with GRASS** (`r.watershed -s` on the same conditioned DEM):

- D8 directions agree on **99.79 %** of 6.2 M cells;
- accumulation agrees within 1 % on **99.2 %** of stream cells;
- MCP for QGIS's watershed on GRASS's own drainage raster (`D8_ENCODING = grass`) gives 1,642.15 km².

**Snapping at the Mandakini–Alaknanda confluence** (300 m radius):

| Mode | Snapped area | Warning |
| --- | --- | --- |
| `max_area` | 3,130 km² (the combined river, below the confluence) | `outlet_near_confluence`: "inflows 1,642.2 + 1,487.7 km²" |
| `nearest_stream` | 1,642.24 km² (Mandakini) | same warning |
| `expected_area` (1,642 km²) | 1,642.17 km² (Mandakini) | same warning |

`max_area` is the classic silent error, and is the only behaviour of ArcGIS Snap Pour Point. Here
it is flagged with both inflow areas in the message.

**Nested outlets** (Rudraprayag and a point halfway up the main stem):

- full: 1,642.17 and 895.33 km²;
- exclusive: 746.85 + 895.33 = 1,642.17 km².

The catchment mean elevation from rasterising the polygon (areal-precipitation `raster` mode) is
2,699.2 m, identical to morphometry's.

**Timings** (one core, 6.2 M cells):

| Step | Time |
| --- | --- |
| Breach, D8 and accumulation | 16.2 s |
| One-call basin analysis (2 outlets) | 17.7 s |
| Snap | 1.2 s |
| Morphometry | 3.4 s |
| HAND | 2.5 s |
| Drop analysis (12 thresholds) | 4.3 s |
| TWI with MFD | 21.6 s |
| TWI with D∞ | 20.6 s |

Peak memory was 2.0 GB.

## Findings and known limitations

1. **D8 length bias.** D8 paths turn in 45° steps; for random channel directions they average
   about 5.5 % longer than the channel ((4/π)(sin 45° + (√2 − 1)(1 − cos 45°)) = 1.055).
   - Mandakini: 85.2 / 81.0 = 1.052.
   - `length_smoothed_m` (Douglas-Peucker at one cell) removes the stair-steps and is used for
     slope, sinuosity and Kirpich. The raw D8 length is always reported too.
2. **Deep breaches.** One breach in the Copernicus DSM cut 127 m, most likely through a radar
   artefact in a gorge, and `deep_breach` warns about it. Use `MAX_BREACH_DEPTH` to fill such
   depressions instead.
3. **Drop analysis in steep terrain.** It recommended 8.8 km². First-order drops in the Himalaya
   include long hillslopes, so the constant-drop law holds only for coarse networks. The table
   (t, drainage density, maximum order) is the result to judge, not the single number.
4. **Equal-cost breach paths.** On exact ties, the breach can follow any of several equally deep
   paths (it depends on queue order). The depth is the same, so the result is deterministic but
   arbitrary.
5. **Kirpich** is reported with `kirpich_out_of_range` for basins far outside its calibration
   (0.5–45 ha, slopes 3–10 %).
6. **HAND flood areas** are static and terrain-only, as every result states.
7. **Size limit:** 50 M cells (pure-Python priority-flood takes about 18 s per 6 M cells).
