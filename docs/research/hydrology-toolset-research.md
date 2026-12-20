# Hydrology toolset: research and design

- **Date:** 2026-12-10
- **Scope:** the whole "Hydrology" branch of the roadmap: DEM conditioning, flow direction and
  accumulation, stream networks and stream order, outlets and catchments, flow paths, HAND and
  flood-prone areas, terrain indices, basin morphometry, threshold selection, areal rainfall.
- **Validation:** [hydrology-validation.md](hydrology-validation.md) (analytic tests; Mandakini vs
  GRASS and the benchmark baseline).
- **Why now:** benchmark 01 (Mandakini) still needed a proxy for Strahler order and the OSM line for
  the main stem: QGIS has no stream-order, flow-path or morphometry tools without add-ons (SAGA,
  GRASS `r.stream.*`, WhiteboxTools, TauDEM), and none of those can be assumed installed.

## 1. What a hydrologist expects from these tools

A result is only useful if a hydrologist can defend it. That sets requirements beyond "it ran":

1. **One flow model for everything.** Streams, catchments, flow paths, HAND and morphometry must
   all come from the *same* flow-direction grid. Mixing a GRASS accumulation with a separately
   computed direction grid gives catchments that do not contain their own streams. Every MCP for QGIS
   hydrology algorithm therefore takes the D8 flow-direction raster (plus the conditioned DEM
   where elevations are needed) and derives everything else from it.
2. **Stated definitions.** "Upstream area", "stream length", "basin length", "main stem" and
   "drop" each have several definitions in the literature. Each output says which one it uses
   (section 3) and gives units.
3. **Physical units, not cells.** Thresholds and areas are in km², lengths in m, on the
   ellipsoid when the DEM is geographic, so a threshold means the same at any resolution.
4. **Completeness.** A catchment that drains from beyond the DEM edge is too small, silently.
   Each cell is tracked for *edge contamination* (it might receive water from outside the DEM),
   and any result that includes contaminated cells gets a critical warning.
5. **Known artefacts are reported, not hidden.** Fill depth, breach depth, flats resolved,
   remaining pits, raster perimeter inflation, D8 length bias, threshold dependence of drainage
   density, formulas used outside their calibration range.
6. **Reproducible and deterministic.** Same input → same output, with tie rules documented.

## 2. Survey of existing implementations (conventions adopted)

| Topic | TauDEM | WhiteboxTools | GRASS | ArcGIS | MCP for QGIS |
| --- | --- | --- | --- | --- | --- |
| Depression removal | pit fill | breach (Lindsay 2016) / fill | `r.fill.dir`, A* in `r.watershed` | Fill | **breach-then-fill hybrid (Lindsay 2016)**, or fill (priority-flood, Barnes et al. 2014) |
| Flats | Garbrecht & Martz | flat fix | — | — | **Barnes, Lehman & Mulla (2014)**: towards lower + away from higher |
| Flow routing | D8, D∞ | D8, D∞, FD8, ... | MFD (default), D8 | D8, MFD, D∞ | **D8** for networks/catchments; **D∞** (Tarboton 1997) and **MFD** (Quinn et al. 1991) for accumulation and wetness |
| D8 encoding | 1–8 (E, NE, N, ...) | 1,2,4,...,128 from NE, clockwise (ESRI order with `--esri_pntr`) | 1–8 from NE, ccw | 1,2,4,...,128 (E, SE, S, SW, W, NW, N, NE) | **ESRI powers of two** (most widely read), 0 = outlet/sink |
| Accumulation includes own cell | yes | yes | yes | no | **yes** (contributing area incl. the cell) |
| Stream order | Strahler | Strahler, Shreve, Horton, Hack, topological | `r.stream.order` (add-on): all of these | Strahler, Shreve | **Strahler, Shreve, Hack** per link |
| Threshold choice | drop analysis (Tarboton et al. 1991) | — | — | — | **drop analysis** (t-test, \|t\| < 2) |

## 3. Definitions and algorithms

### 3.1 Grid geometry

- **Projected DEM:** cell width dx and height dy from the geotransform (non-square cells allowed;
  rotated grids refused). Step lengths: dx, dy, diagonal √(dx² + dy²).
- **Geographic DEM:** per-row cell dimensions on the CRS's ellipsoid (semi-major axis and
  flattening read from the raster's CRS): dx(φ) = N(φ)·cos φ·Δλ, dy(φ) = M(φ)·Δφ with prime-vertical
  radius N and meridional radius M. Cell area is the exact ellipsoidal area of the cell,
  A = (a²·Δλ/2)·[q(φ₂) − q(φ₁)], q(φ) = (1 − e²)·[sin φ/(1 − e² sin² φ) + (1/2e)·ln((1 + e sin φ)/(1 − e sin φ))].
  Check: a global 1° grid must sum to 510,065,622 km² (WGS 84).
- **Boundary cells:** cells on the grid edge or next to no-data. Water may leave the DEM there.

### 3.2 DEM conditioning (`mcp_for_qgis:hydro_condition`)

- **Fill** (priority-flood, Barnes et al. 2014; equivalent to Wang & Liu 2006): seeds are the
  boundary cells. Cells are processed from the lowest up, and every depression is raised to its
  spill elevation. The result has flats, which D8 resolves (3.3), instead of an artificial ε slope
  that leaves parallel-flow artefacts.
- **Breach** (hybrid after Lindsay 2016): each depression is first breached. From its lowest cell,
  follow the priority-flood path toward the outlet until a cell lower than the pit is reached, and
  lower that path to a strictly decreasing profile. A breach deeper than `max_breach_depth` or longer
  than `max_breach_length` is abandoned, and that depression is filled instead. Remaining
  depressions are filled. Lindsay (2016) shows breaching alters the DEM less than filling and
  matches the usual cause of artefact pits: roads, bridges and culverts damming valleys.
- **Stream burning** (optional): mapped streams are lowered by `burn_depth` before conditioning.
  It is known to create parallel-stream artefacts where the mapped streams are misregistered, so
  it is reported.
- **Report:** cells raised and lowered, maximum and mean fill and breach depth, filled volume,
  depressions breached vs filled. A warning when a change exceeds a plausibility limit (a 50 m
  fill is usually a real lake, a reservoir or a DEM void).

### 3.3 Flow direction (`mcp_for_qgis:hydro_flow`)

- **D8** (O'Callaghan & Mark 1984): steepest descent drop/distance among the 8 neighbours. Ties go
  to the first in the order E, SE, S, SW, W, NW, N, NE (deterministic). A boundary cell with no
  lower neighbour drains out of the DEM. An interior cell with no lower neighbour is either on a
  flat or a pit.
- **Flats** (Barnes, Lehman & Mulla 2014): two breadth-first distances over each flat, *towards
  lower terrain* from its draining edge and *away from higher terrain*. Combined as 2·towards +
  away, they give convergent flow that always drains the flat. A flat with no lower edge cannot
  drain (a pit-flat on an unconditioned DEM). It is left as a sink and reported.
- **Pits:** remaining sinks are counted and warned about (the DEM is not conditioned).
- Output: D8 raster, ESRI encoding (1 E, 2 SE, 4 S, 8 SW, 16 W, 32 NW, 64 N, 128 NE; 0 = drains out
  or sink), with metadata `MCP_FOR_QGIS_D8=esri`.

### 3.4 Flow accumulation (`mcp_for_qgis:hydro_flow`)

- Cells are ordered topologically (Kahn's algorithm on the flow graph: a cell is processed only after
  every cell draining into it). The same order serves every upstream/downstream computation, in
  vectorised levels, so a 6-million-cell DEM takes seconds in NumPy.
- **D8:** all of a cell's area goes to its receiver.
- **D∞** (Tarboton 1997): the steepest of the eight triangular facets gives a flow angle. Flow is
  split between the facet's two neighbours in proportion to how close the angle is to each.
- **MFD** (Quinn et al. 1991; exponent after Freeman 1991): flow goes to every lower neighbour in
  proportion to Lₖ·(tan βₖ)ᵖ, contour lengths L = 0.5 (cardinal) and 0.354 (diagonal). p = 1 is
  Quinn's form. A larger p concentrates flow; the user sets it.
- Units: km² (default), m² or cells, always including the cell itself. Optional weight raster
  (e.g. runoff depth → volume).
- **Mass balance check:** area leaving at outlets and sinks must equal the total valid area, for
  every method (tested).
- **Edge contamination:** a boundary cell that drains *into* the DEM could also receive water from
  outside it. Every cell downstream of such a cell is marked.

### 3.5 Stream network and stream order (`mcp_for_qgis:hydro_streams`)

- **Channel initiation:** a constant contributing-area threshold (km²), the standard for DEM
  networks. The threshold controls drainage density, so `hydro_stream_threshold` helps choose it.
- **Links:** stream cells between nodes. Nodes are channel heads (no stream inflow), confluences
  (≥ 2 stream inflows) and outlets. A confluence cell starts the downstream link; incoming links end
  *at* the confluence point, so the lines connect and no length is counted twice. Link length is
  the sum of D8 step lengths.
- **Strahler (1957):** heads are order 1; at a confluence the order is the maximum of the incoming
  orders, plus one if two or more inflows share that maximum.
- **Shreve (1966) magnitude:** heads are 1; magnitudes add at confluences.
- **Hack (1957) order:** the main stem is 1 and each tributary is one more than the stream it
  joins. At each confluence the inflow with the larger contributing area continues the stream
  (Hack's mainstream rule).
- **Strahler streams** (maximal chains of the same order) give the Horton laws: bifurcation ratio
  Rb = Nᵤ/Nᵤ₊₁ and length ratio RL = L̄ᵤ₊₁/L̄ᵤ.
- **Attributes per link:** id, downstream id, Strahler, Shreve, Hack, contributing area at the
  downstream end (km²), length (m), elevation at both ends, drop (m), slope (m/m), main-stem flag.
- **D8 length bias:** D8 paths zig-zag in steps of 45°, so they run longer than the smooth channel.
  This is reported as information. Compare against a mapped river where one exists.

### 3.6 Outlets (`mcp_for_qgis:hydro_snap_outlets`)

The most consequential manual step: benchmark 01 showed that snapping to the highest accumulation
near a confluence silently picks the bigger river. Modes:

- `max_area`: largest contributing area within the radius (Jenson & Domingue 1988; ArcGIS Snap Pour
  Point).
- `nearest_stream`: nearest cell whose area exceeds the stream threshold. It stays on a tributary
  even when a larger river is within the radius.
- `expected_area`: the cell within the radius whose area is closest (log ratio) to a known area,
  e.g. a gauge's published drainage area.

Every snap reports distance moved and area, and **warns when a different river lies within the
radius** (another stream cell with ≥ 1.5× the area that is not downstream of the chosen cell) or
when the chosen cell is just above a confluence. Each warning lists the alternatives.

### 3.7 Catchments (`mcp_for_qgis:hydro_watershed`)

- Labels propagate upstream through the topological order. Each cell gets the label of the first
  outlet downstream of it.
- **Nested outlets:** `exclusive` gives incremental subbasins that tile the area; `full` gives each
  outlet's whole upstream area (overlapping polygons).
- Area is the sum of cell areas (ellipsoidal for geographic DEMs), the same number the raster
  defines. Polygons use 8-connected tracing, because D8 catchments can join diagonally.
- **Critical warning** when the catchment contains edge-contaminated cells, a far tighter test
  than "touches the DEM edge".

### 3.8 Flow paths (`mcp_for_qgis:hydro_flow_paths`, `mcp_for_qgis:hydro_flow_length`)

- **Longest flow path:** the longest D8 path from the divide to the outlet. Upstream flow length
  is computed in topological order (max over donors of length + step), then traced back from the
  outlet along the donor that gives the maximum.
- **Main stem (Hack 1957):** from the outlet upstream along the inflow with the largest contributing
  area, to the channel head (and optionally on to the divide along the longest path).
- Reported: length, elevations, drop, mean slope (drop/length), sinuosity (length / straight-line
  distance), and a longitudinal profile table.
- **Flow length raster:** downstream distance to the outlet or to the nearest stream, or upstream
  maximum length.

### 3.9 HAND and flood-prone areas (`mcp_for_qgis:hydro_hand`)

- **HAND** (Rennó et al. 2008; Nobre et al. 2011): the elevation of a cell minus the elevation of
  the stream cell its D8 path first reaches, on the conditioned DEM, so HAND ≥ 0. Cells whose path
  leaves the DEM without meeting a stream get no-data, counted and warned.
- **Flood extent for a stage** h: cells with HAND < h, with depth h − HAND. This is a static,
  terrain-only estimate: no hydraulics, no backwater, uniform stage along the reach. Every result
  says so. Class thresholds from the literature are not hard-coded: they are site-calibrated.

### 3.10 Terrain wetness and erosion indices (`mcp_for_qgis:hydro_terrain_indices`)

- Specific catchment area a = contributing area / effective contour width (√cell area).
- Slope β: Horn (1981) 3×3 finite difference in metric units (as QGIS's slope).
  tan β is floored at 0.001 so flat cells have a finite value; the floor is stated.
- **TWI** = ln(a / tan β) (Beven & Kirkby 1979); **SPI** = a·tan β; **STI** =
  (a/22.13)^0.6·(sin β/0.0896)^1.3 (Moore & Burch 1986). D∞ or MFD is recommended for these,
  because D8 makes hillslope TWI streaky.

### 3.11 Basin morphometry (`mcp_for_qgis:hydro_morphometry`)

All in km and km², definitions as below. Ratios that depend on the stream threshold say so.

| Quantity | Definition | Source |
| --- | --- | --- |
| Area A | sum of cell areas | — |
| Perimeter P | polygon boundary, simplified by one cell to remove raster stair-steps (raw value also given: stair-steps inflate P by up to ~30 %) | — |
| Basin length Lb | longest straight-line distance from the outlet to the divide (also: longest flow path length) | Schumm 1956 |
| Relief H | max − min elevation | — |
| Relief ratio | H / Lb | Schumm 1956 |
| Hypsometric integral | (mean − min)/(max − min), elevation-relief ratio; hypsometric curve in 10 steps | Pike & Wilson 1971; Strahler 1952 |
| Circularity ratio Rc | 4πA/P² | Miller 1953 |
| Compactness Kc | P / (2√(πA)) | Gravelius 1914 |
| Elongation ratio Re | 2√(A/π) / Lb | Schumm 1956 |
| Form factor Ff | A / Lb² | Horton 1932 |
| Drainage density Dd | total stream length / A | Horton 1945 |
| Stream frequency Fs | number of Strahler streams / A | Horton 1945 |
| Constant of channel maintenance | 1/Dd | Schumm 1956 |
| Length of overland flow | 1/(2 Dd) | Horton 1945 |
| Bifurcation and length ratios | per order and mean | Horton 1945; Strahler 1957 |
| Mean slope | mean of Horn slope (degrees) | — |
| Time of concentration | Kirpich (1940): tc [min] = 0.0195·L^0.77·S^−0.385, L in m along the longest flow path, S = drop/L. Developed for small agricultural watersheds, so larger basins get a warning | Kirpich 1940 |

### 3.12 Choosing the stream threshold (`mcp_for_qgis:hydro_stream_threshold`)

Drop analysis (Tarboton, Bras & Rodriguez-Iturbe 1991; TauDEM). For each candidate threshold,
build the network, take Strahler streams, and compare the mean drop of first-order streams with
the mean drop of higher-order streams (Welch t-test). The smallest threshold with |t| < 2 gives the
finest network obeying the constant-drop law. The table also lists drainage density per threshold,
so the user sees the trade-off.

### 3.13 Areal rainfall (`mcp_for_qgis:hydro_areal_precipitation`)

Per catchment, from gauges (points + value field) or a rainfall raster:

- **Arithmetic mean** of the gauges inside (warns with fewer than 3);
- **Thiessen polygons** (Thiessen 1911): Voronoi cells of all gauges, clipped to the catchment,
  area-weighted. The weights are reported;
- **IDW** (power p, default 2) on a grid inside the catchment, averaged;
- **Raster:** mean of the cells inside.

Output: mean depth (mm), volume (m³; 1 mm over 1 km² = 1,000 m³), gauges used.

## 4. Engineering decisions

- **Implemented in MCP for QGIS** (GPL host, NumPy only: always present with GDAL's Python bindings;
  SciPy is not assumed). Registered as a QGIS Processing provider `mcp_for_qgis`. The algorithms therefore
  run through `processing.run` with schema validation, background jobs with progress and
  cancellation, staged outputs, overwrite protection and measured outputs. They also show up in
  QGIS Desktop's toolbox.
- **Performance:** priority-flood in Python handles 6 M cells in about 18 s (measured). Topological
  passes are vectorised. Memory is about 40 bytes per cell. DEMs over 100 M cells are refused,
  with a hint to clip.
- **Results:** each algorithm returns a `REPORT` (warnings + numbers) that `processing.run` turns
  into MCP for QGIS warnings and data.

## 5. Validation plan

**Analytic tests** (exact answers):

- tilted plane: directions, accumulation = cells upstream, longest path = row length;
- global 1° grid area = 510,065,622 km²;
- mass balance for D8 / D∞ / MFD;
- D∞ split on a plane at a known angle;
- a single pit (fill raises it to the spill elevation; breach carves a channel instead);
- a flat plateau drains through its one outlet with no sinks;
- hand-built networks with known Strahler / Shreve / Hack orders;
- V-shaped valley HAND = distance × side slope;
- square catchment Rc = π/4;
- two symmetric gauges' Thiessen weights = 0.5.

**Cross-checks on real data (Mandakini, benchmark 01):**

- catchment area vs `grass:r.water.outlet` (1,642 km²);
- D8 accumulation agreement with `grass:r.watershed -s` on the same conditioned DEM;
- maximum Strahler order and network length vs the baseline (order 6, 1,089 km at 0.9 km²);
- longest flow path vs the baseline (80.5 km) and the published Mandakini length (≈ 81 km).

## References

- Barnes, R., Lehman, C., Mulla, D. (2014). Priority-flood: an optimal depression-filling and
  watershed-labeling algorithm for digital elevation models. *Computers & Geosciences* 62, 117–127.
- Barnes, R., Lehman, C., Mulla, D. (2014). An efficient assignment of drainage direction over flat
  surfaces in raster digital elevation models. *Computers & Geosciences* 62, 128–135.
- Beven, K. J., Kirkby, M. J. (1979). A physically based, variable contributing area model of basin
  hydrology. *Hydrological Sciences Bulletin* 24(1), 43–69.
- Freeman, T. G. (1991). Calculating catchment area with divergent flow based on a regular grid.
  *Computers & Geosciences* 17(3), 413–422.
- Hack, J. T. (1957). Studies of longitudinal stream profiles in Virginia and Maryland. USGS
  Professional Paper 294-B.
- Horn, B. K. P. (1981). Hill shading and the reflectance map. *Proceedings of the IEEE* 69(1).
- Horton, R. E. (1932, 1945). Drainage basin characteristics; Erosional development of streams and
  their drainage basins. *Trans. AGU* 13; *GSA Bulletin* 56.
- Jenson, S. K., Domingue, J. O. (1988). Extracting topographic structure from digital elevation
  data. *Photogrammetric Engineering and Remote Sensing* 54(11).
- Kirpich, Z. P. (1940). Time of concentration of small agricultural watersheds. *Civil Engineering*
  10(6), 362.
- Lindsay, J. B. (2016). Efficient hybrid breaching-filling sink removal methods for flow path
  enforcement in digital elevation models. *Hydrological Processes* 30(6), 846–857.
- Miller, V. C. (1953). A quantitative geomorphic study of drainage basin characteristics.
  Columbia University, Technical Report 3.
- Moore, I. D., Burch, G. J. (1986). Physical basis of the length-slope factor in the Universal Soil
  Loss Equation. *Soil Science Society of America Journal* 50.
- Nobre, A. D. et al. (2011). Height Above the Nearest Drainage: a hydrologically relevant new
  terrain model. *Journal of Hydrology* 404, 13–29.
- O'Callaghan, J. F., Mark, D. M. (1984). The extraction of drainage networks from digital elevation
  data. *Computer Vision, Graphics, and Image Processing* 28.
- Pike, R. J., Wilson, S. E. (1971). Elevation-relief ratio, hypsometric integral and geomorphic
  area-altitude analysis. *GSA Bulletin* 82.
- Quinn, P., Beven, K., Chevallier, P., Planchon, O. (1991). The prediction of hillslope flow paths
  for distributed hydrological modelling using digital terrain models. *Hydrological Processes* 5.
- Rennó, C. D. et al. (2008). HAND, a new terrain descriptor using SRTM-DEM. *Remote Sensing of
  Environment* 112.
- Schumm, S. A. (1956). Evolution of drainage systems and slopes in badlands at Perth Amboy, New
  Jersey. *GSA Bulletin* 67.
- Shreve, R. L. (1966). Statistical law of stream numbers. *Journal of Geology* 74.
- Strahler, A. N. (1952, 1957). Hypsometric analysis of erosional topography; Quantitative analysis
  of watershed geomorphology. *GSA Bulletin* 63; *Trans. AGU* 38.
- Tarboton, D. G. (1997). A new method for the determination of flow directions and upslope areas in
  grid digital elevation models. *Water Resources Research* 33(2), 309–319.
- Tarboton, D. G., Bras, R. L., Rodriguez-Iturbe, I. (1991). On the extraction of channel networks
  from digital elevation data. *Hydrological Processes* 5, 81–100.
- Thiessen, A. H. (1911). Precipitation averages for large areas. *Monthly Weather Review* 39.
- Wang, L., Liu, H. (2006). An efficient method for identifying and filling surface depressions in
  digital elevation models for hydrologic analysis and modelling. *IJGIS* 20(2).
