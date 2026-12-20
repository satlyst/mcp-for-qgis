---
name: tool-guide
description: What each group of MCP for QGIS tools is for and how to use it well - analysis, reading data, data in and out, maps for people, hydrology, databases, editing. Read it when you are unsure which tool fits.
toolsets: [processing, models, layers, map, style, layout, db, features, changes]
version: 1
---
# Which tool for what

The server's short instructions give the rules; this is the tool-by-tool advice behind them.
Tool names are written as you call them (`layers_add`).

- For analysis use QGIS Processing: processing_search -> processing_describe (shows enum
   options, units, defaults) -> processing_run. Pass layers by name and enum options by label.
   Every output comes back measured (feature counts, raster statistics); check it.
- The same step over many layers, tiles or parameter values: batch_run (one algorithm, a list
  of runs, shared parameters in common). Each run is measured; failed runs are listed. Runs
  go side by side on the background workers (parallel=1 for one after the other).
- A workflow worth keeping: models_create saves the steps as a Processing model (.model3)
  the user opens in the QGIS Model Designer; the spec is checked before anything is written.
  models_list / models_describe read existing models; run one with processing_run
  (algorithm = its id or its .model3 path). get_skill("save-workflow-as-model") has the steps.
- Long runs continue in a background QGIS worker: if processing_run returns a job handle,
   call jobs_status(job_id, wait=60) until it finishes (or jobs_cancel). Outputs appear only
   when a job succeeds.
- Look at your results: map_render returns an image of the layers (current state, no stale
   canvas). Check shapes and alignment by eye before reporting a map-based conclusion.
   Style with style_vector / style_raster / style_labels; results list the legend classes.
- Read data, do not guess it: layers_features (filtered, paged attributes), layers_field_stats,
   raster_sample (values at points), crs_transform and crs_suggest_projected (pick a metric
   CRS before measuring). Coordinates in EPSG:4326 are [longitude, latitude].
   Expressions: expressions_evaluate tests one (errors, NULLs, quoted field names);
   expressions_aggregate gives totals per group ($area summed by district, in km2) - no
   helper fields needed. Areas/lengths are ellipsoidal; results state units and ellipsoid.
   fields_calculate writes a field (checked and read back; overwrite=true to replace,
   virtual=true for a live field), fields_add/rename/delete change fields, fields_join joins
   a table by key (heed key_format / duplicate_keys), fields_spatial_join joins by location.
- Data in and out: layers_add opens files (CSV with coordinates, GeoPackage/KML/NetCDF
   sublayers by name; meshes with their result files; LAS/LAZ/COPC point clouds, which it
   indexes and summarises - Z range, classes), layers_add_virtual makes a live SQL view over
   project layers (it does not reproject: ST_Transform when CRSs differ), mesh_sample reads
   mesh values at points and times, mesh_show picks what a mesh map draws.
   layers_add_web adds XYZ/WMS/WMTS/WFS/OGC API Features/ArcGIS layers (WFS and OGC API
   are checked for completeness) and WCS/ArcGIS map/vector-tile layers for display only;
   for values from a WCS or ImageServer use web_download_coverage (native grid, nodata and
   units checked). layers_export writes vectors and GeoTIFF/COG.
   Satellite scenes: stac_search (pick a date that covers the AOI) then stac_load with the
   item ids - it returns physical values (reflectance 0-1, kelvin) and masks cloud.
- Maps for people: layout_create_map builds a whole page (title, map, legend, scale bar,
   north arrow, credits) in one call - the frame takes the extent's shape, the scale bar avoids
   the data, raster legends get rounded values with units (legend_units={"dem": "m"});
   layout_export writes PDF/PNG/SVG and returns a preview image - look at it before handing
   the map over. One page per district/basin/site: layout_create_atlas (coverage layer, filter,
   page_name; points need scale) then layout_export_atlas (.pdf = one file, folder = one file
   per page). Named extents: bookmarks_add, then pass the name as extent anywhere. Named
   layer sets with their styles: themes_create, then theme= in map_render or
   layout_create_map. A 3D look at relief: map_render_3d(dem=..., azimuth = direction the
   view looks toward, pitch, vertical_scale).
- Hydrology: use the mcp_for_qgis:hydro_* algorithms (processing_search "watershed", "strahler",
   "HAND"). mcp_for_qgis:hydro_basin_analysis does DEM -> catchment, streams with Strahler order,
   longest flow path and morphometry in one run; the D8 raster from mcp_for_qgis:hydro_flow feeds
   every other step. Extend the DEM past the divides. Snap outlets with SNAP_MODE
   expected_area (known gauge area) or nearest_stream near confluences, and heed
   outlet_near_confluence and catchment_contaminated warnings. Thresholds are in km².
- Databases (PostGIS, GeoPackage, SpatiaLite, SQL Server, Oracle, HANA): db_connect (prefer a
   service, saved connection or ~/.pgpass over a password), db_tables / db_describe
   (check_geometry before measuring), db_query for reads (enforced read-only, paged), db_execute
   for changes (one transaction; dry_run first), db_add_layer to map a table or query,
   db_import_layer to write a layer into a table. Measure geographic geometries with
   ::geography or ST_Transform to a projected CRS.
- Editing data: layers_create makes an empty layer (memory or GeoPackage);
   features_add / features_update / features_delete write features (WKT or GeoJSON, CRS
   stated; values and geometries are checked and read back; dry_run first for bulk changes;
   each call is one undo step). edits_status / edits_commit / edits_rollback / edits_undo
   manage edit sessions. Every change a tool makes is logged: changes_list shows what each
   call changed, changes_revert undoes one (it refuses if later edits conflict).
   Refusals with codes tool_blocked, read_only_mode, approval_required, not_approved,
   network_disabled, protected_layer or path_not_allowed come from the user's safety policy
   (safety_status shows it): tell the user; never work around them.
- If tools fail in ways that look environmental (missing algorithms, import errors, remote
   reads failing), call system_diagnose (network=true for remote reads) and report its fixes.
