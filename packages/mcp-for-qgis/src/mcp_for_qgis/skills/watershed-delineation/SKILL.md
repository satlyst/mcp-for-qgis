---
name: watershed-delineation
description: Delineate catchments, streams with Strahler order, longest flow path and morphometry from a DEM and outlet points, with the checks that make the result trustworthy.
toolsets: [processing, layers, map, raster]
version: 1
---
# Watershed delineation from a DEM

Uses MCP for QGIS's hydrology algorithms (`mcp_for_qgis:hydro_*`, searchable with
`processing_search("watershed")`). Read each algorithm's parameters with
`processing_describe` before the first run.

## 1. Check the inputs (see the prepare-data skill)
- The DEM must be in a **projected CRS in metres** with a no-data value. Reproject first
  (`gdal:warpreproject`, bilinear) if it is geographic.
- The DEM must **extend past the drainage divides** of every catchment you want. A DEM clipped
  at the basin boundary cuts the catchment; the algorithms warn `catchment_contaminated`
  (critical) when a catchment receives flow from beyond the DEM edge or a no-data hole.
- Outlet points: one per gauge/outlet, in any CRS. If a gauge's published drainage area is
  known, put it in a field (km²) for `expected_area` snapping.

## 2. One run: basin analysis
`processing_run(algorithm="mcp_for_qgis:hydro_basin_analysis", parameters={...})`:
- `DEM`, `OUTLETS`, `ID_FIELD` (the outlet's name/id).
- `SNAP_MODE`: `expected_area` with `EXPECTED_AREA_FIELD` when known areas exist (most
  reliable); `nearest_stream` near confluences; `max_area` otherwise. `SNAP_RADIUS` in metres
  (default 300).
- `THRESHOLD`: stream initiation area in **km²** (not cells). Start near 1 km² for a 30 m DEM
  and compare with mapped streams.
- Outputs: `CATCHMENTS`, `STREAMS` (Strahler/Shreve order), `FLOW_PATHS` (longest flow path),
  `MORPHOMETRY` (area, perimeter, relief, shape indices), plus `DIRECTION`/`ACCUMULATION`
  rasters. Give file paths for the outputs you want to keep.
Long runs return a job handle: `jobs_status(job_id, wait=60)` until done.

The D8 `DIRECTION` raster from this run (or from `mcp_for_qgis:hydro_flow`) feeds every other step:
`mcp_for_qgis:hydro_watershed`, `hydro_streams`, `hydro_hand` (height above nearest drainage, flood
mapping), `hydro_flow_length`, `hydro_terrain_indices` (TWI, SPI).

## 3. Check the result before reporting
- Read the WARNINGS: `outlet_near_confluence` (the outlet may have snapped to the wrong
  river), `outlet_off_stream` (the outlet drains almost nothing: not on the channel),
  `catchment_contaminated` (area too small: flow from beyond the DEM), moved-outlet distances.
- Compare each catchment's area with the published drainage area, if known. A difference
  over ~10% usually means a wrong snap or a DEM that does not reach the divide.
- Look at it: `map_render(layers=["catchments", "streams", <DEM or hillshade>])`. Streams
  should follow valleys; the catchment boundary should follow ridges.
- Strahler order and longest flow path depend on `THRESHOLD`; state the threshold with them.

## 4. Report
Area (km²), outlet location after snapping, threshold, highest stream order, longest flow
path length (km), and the warnings you handled. A map: the map-layout skill.
