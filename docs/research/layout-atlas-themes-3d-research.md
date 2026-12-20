# Layout polish, atlas, bookmarks, map themes and 3D views: research and validation

These probes ran on QGIS 3.44.16 with GDAL 3.4.1 on 2026-12-10. They used synthetic data:

- a tall basin DEM, masked to an ellipse, 1.8 x 3.6 km, in EPSG:32644;
- a Gaussian hill and a stepped ridge;
- district polygons, one of them with no geometry;
- point sites.

The benchmark rerun (`mcp-for-qgis-benchmark-01-rerun.md`) left three layout findings open: M1, M3 and M4. Tests are in `packages/mcp-for-qgis-host/tests/test_layout_atlas_themes_3d.py`. They compare each result with an independent number:

- the extent's shape;
- the outlet's page position;
- the renderer's stretch;
- each feature's box;
- pixel colours;
- the position of a red marker in the 3D view.

## Layout polish

| Finding | Measured | What MCP for QGIS does now |
| --- | --- | --- |
| M1: blank data edges | `zoomToExtent` keeps the frame's shape. A tall basin on landscape A4 showed more than 1.5x the requested width. | The frame takes the extent's shape inside the space available. The map and legend are centred as a group. `fit_frame=false` restores the old behaviour. The test checks the frame aspect equals the extent aspect within 0.1 %. |
| M4: scale bar on the data | The bar sat at a fixed bottom-left spot inside the frame and covered the outlet. | Places are tried in this order: under the map, under the legend, beside the map (level with its foot, north arrow above), then the corner with the least data. The least-data corner is found by drawing the data layers (no basemaps) at 2 px/mm on a transparent page and counting drawn pixels. A covered share above 2 % gives a warning. |
| Scale-bar labels | Four segments on an 80 mm map ran together: "0 200400600800 m". | Each segment is at least 14 mm, with 2 to 4 segments. A 2 x 500 m bar measured 61.7 mm including labels and padding. |
| M3: raster legend | The legend had two parts: a `QgsSimpleLegendNode` reading "Band 1 (Gray)", and a ramp labelled with raw renderer values ("1001.54", "1800"). | The band line is dropped. Ramp ends are rounded to about three significant digits, with units. An end is marked ≤ or ≥ when the data extends beyond the stretch. RGB rasters show the layer name only. |
| Custom ramp labels | `setMinimumLabel("≥ 1,800 m")` with suffix " m" printed "≥ 1,800 m m": QGIS adds the suffix to custom labels too. | The units go into the label and the suffix is left empty. |
| Renaming a legend entry | `QgsLayerTreeLayer.setName` on the legend's own tree renamed the project layer. | The title is set with the `legend/title-label` property. The ramp labels go through `QgsMapLayerLegendUtils.setLegendNodeColorRampSettings`, a per-legend override. The layer's style and name stay untouched (checked in the test). |
| Default stretch | A single-band grey render of this float DEM uses min-max (918 m), not a cumulative cut. | ≤ and ≥ appear only when the stretch really clips the data. Data min/max come from a sample of up to 1 M cells. |
| Units | GDAL `GetUnitType()` holds the band unit ("m") when the file has one. Most DEMs leave it empty. | The unit is taken from the file. `legend_units={"dem": "m"}` overrides it, and unused keys give a warning. |

## Atlas

These probes used `QgsLayoutAtlas` with a polygon coverage of four districts. One had no geometry and one was named "Gamma/Delta".

| Case | Measured | What MCP for QGIS does now |
| --- | --- | --- |
| Feature without geometry | It got a page drawn at the **previous page's extent** (65,817 m wide, same as Gamma) under its own title. | Filtered out (`$geometry IS NOT NULL AND NOT is_empty(...)`), with a warning giving the count. |
| `/` in the filename expression | "page_Gamma": the slash made a sub-path and the file has no suffix. | Files are named `001_<name>.<ext>` with unsafe characters replaced. |
| Constant filename expression | Every page wrote `same.png`, silently overwriting the previous one. | Numbered names. Existing files are refused without `overwrite`. |
| Filter matching nothing | `exportToPdf` returned 6 with an empty message, and no file was written. | `create_atlas` refuses with the reason. |
| Filter naming a missing field | `"nope" = 1` evaluates to NULL **without an error**, so there are zero pages. | The referenced columns are checked: `invalid_expression` listing the fields. |
| Point coverage, Auto scaling | Kept the previous extent, so there was no zoom. | Points need `scale` and use Fixed scaling, centred on each point. The test checks 1:25,000 and that the centre is within 1 m of the point. |
| Scale per page | Varies: Alpha 1:74,324, Beta 1:29,730, Gamma 1:53,471. | The scale bar uses FitWidth (25 to 60 mm) in a strip kept under the map, so it is never over changing data. Each page's scale is reported. |
| Single PDF | `exportToPdf(atlas, ...)` wrote one file. The test counted 3 `/Type /Page` objects. | `path=*.pdf` writes one file with all pages. |

## Bookmarks and map themes

| Case | Measured | What MCP for QGIS does now |
| --- | --- | --- |
| Theme styles | `createThemeFromCurrentState` records only the style **name** ("default"). After a restyle, the theme shows the new colours: a red theme rendered blue. | `themes.create` pins a copy of each style ("theme: <name>"), so the theme keeps its look. The render was red in the test. `pin_styles=false` gives QGIS's behaviour. Removing the theme removes its pinned styles. |
| Creating a theme | Needs a `QgsLayerTreeModel`. It reads the current visibility. | Visibility is set to the requested layers (and their groups), then restored. The project view does not change. |
| Drawing a theme | `mapThemeVisibleLayers` plus `mapThemeStyleOverrides` on `QgsMapSettings`. | `map.render(theme=...)` draws the theme without changing the project. `layout.create_map(theme=...)` uses `setFollowVisibilityPreset`. |
| Duplicate bookmark names | `QgsBookmarkManager` accepts two "Kedarnath" entries with different ids. | `bookmarks.add` refuses duplicates (case-insensitive). A name that finds two bookmarks gives `ambiguous`. |
| Whose bookmarks | The project manager is separate from the application (profile) manager. | Only project bookmarks are read or written. The test checks the profile manager is untouched. |
| Bookmarks as extents | Each bookmark stores a `QgsReferencedRectangle` with its CRS. | Any `extent` that takes a layer name also takes a bookmark name, transformed to the map CRS. In a fitted layout the frame is exactly the bookmark. |

## 3D views

| Case | Measured |
| --- | --- |
| Python API | `qgis._3d` has no `QgsOffscreen3DEngine` or `Qgs3DUtils`. `QgsLayoutItem3DMap` exists. When exported it builds an offscreen engine and waits, via `Qgs3DUtils::captureSceneImage`, for the scene to be Ready. |
| Offscreen Qt platform, no display | The export never returned (killed after 150 s). |
| Offscreen platform with `DISPLAY` set | X error `GLXBadFBConfig` **killed the process**. |
| Xvfb, xcb, `LIBGL_ALWAYS_SOFTWARE=1` | 0.2 to 0.4 s per 841 x 595 export. Three repeat exports were identical (same non-white share): the first export is complete, with no warm-up. |
| Camera heading | Heading 0 looks north. Heading 90 looks **west**: it turns anticlockwise. The compass azimuth is therefore minus the heading. A red marker at the south-west corner showed up bottom-left (azimuth 0), top-right (180) and bottom-right (90). |
| Terrain surface | The terrain is drawn only where draped 2D layers draw. With no layers the view was blank. With only a point layer the marker floated in white. |
| Greyscale drape | Correct. A first "black terrain" was the test raster itself: 80 % of cells at the stretch minimum, and the white strip was the same colour as the sky. |
| Axis convention | `Qgs3DMapSettings.mapToWorldCoordinates` places the camera centre whichever world axes the QGIS version uses. |

Design:

- The host never renders 3D in-process. It writes a spec (layers by source with their QML style; memory layers copied to GeoPackage) to a private temp folder.
- It runs `python -m mcp_for_qgis_host.scene3d` under `xvfb-run`, or under the existing display, in its own process group. On timeout the whole group is killed, so Xvfb and QGIS are not orphaned.
- It reads back one PNG and deletes the folder.
- The child uses the host's QGIS profile.
- With neither Xvfb nor a display, the tool fails with `gl_unavailable` and the install hint.
- By default the visible layers are draped with the DEM under them. When no raster is draped, `terrain_transparent` says why the surface is missing.
