# ADR-0024: Layout polish, atlas, bookmarks, map themes and 3D views

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research and validation:** [layout-atlas-themes-3d-research.md](../research/layout-atlas-themes-3d-research.md)

## Context

Phase 7 had four map-making gaps:

1. Benchmark rerun findings: blank data edges around the map (M1), a scale bar over the outlet (M4), and a raster legend reading "Band 1 (Gray)" with raw values (M3).
2. No atlas: one page per district, basin or site.
3. No bookmarks or map themes.
4. No 3D view.

Measured on QGIS 3.44, the obvious calls fail without warning:

- atlas pages for features without geometry reuse the previous extent;
- atlas filenames overwrite each other or split at `/`;
- a filter naming a missing field gives zero pages;
- map themes change look when a layer is restyled;
- bookmark names can repeat;
- 3D rendering hangs or kills the process without OpenGL.

## Decision

1. **Layout pages are laid out, not placed:**
   - The map frame takes the extent's shape (`fit_frame`).
   - The scale bar and north arrow go outside the map when there is room. Otherwise they go in the corner with the least drawn data, with a warning above 2 % cover.
   - Scale-bar segments are at least 14 mm.
   - Raster legends are fixed per legend only, never in the layer's style: no band line, rounded ends with units, and ≤/≥ when the stretch clips the data.
2. **Atlas:**
   - `layout.create_atlas` drops features without geometry and checks the expressions, including field names.
   - Points require a fixed scale.
   - Polygons zoom with a margin.
   - The scale bar fits its width on each page.
   - `layout.export_atlas` writes one PDF, or numbered, sanitised files that never overwrite each other, and reports each page's scale.
3. **Bookmarks:** project bookmarks only, with unique names. A bookmark name works wherever an extent takes a layer name.
4. **Map themes:**
   - `themes.create` pins a copy of each style, so a theme keeps its look. It leaves project visibility unchanged.
   - `map.render(theme=)` and `layout.create_map(theme=)` draw a theme without applying it.
   - `themes.apply` changes the project.
5. **3D views (`map.render_3d`):**
   - Rendered through `QgsLayoutItem3DMap` in a child process, under Xvfb with software OpenGL or an existing display, with a timeout that kills the whole process group.
   - The camera is set by compass azimuth, pitch, distance (default: fits the extent) and vertical scale.
   - The centre sits at the DEM's mean height.

## Alternatives considered

- **Render 3D in the host process:** it hangs with the offscreen platform and dies on a GLX error. One bad call would take every tool down.
- **QGIS's atlas filename expression:** it overwrites pages silently and creates paths from page names.
- **QGIS's theme records as they are:** themes would change look after any restyle, which suits interactive work but not reproducible figures. `pin_styles=false` keeps that behaviour.
- **Rewriting the raster renderer's legend settings:** this would change the layer's style everywhere. The per-legend override leaves the project as it was.

## Consequences

- Benchmark findings M1, M3 and M4 are closed and covered by tests.
- 3D needs Xvfb on a headless server (`apt install xvfb`). CI installs it. Each 3D view costs a QGIS start in a child process, a few seconds.
- Memory layers are copied to a temporary GeoPackage for a 3D view, and the copy is removed afterwards.
- Pinned theme styles appear in each layer's style list as "theme: <name>". They are removed with the theme.

## Amendment 2026-12-12: atlas scale bars without a project ellipsoid

QGIS sizes a scale bar again on every atlas page. Without a project ellipsoid it does so from
map units, and no fixed setting of the bar corrects that, because the error changes with
latitude. `layout.create_atlas` therefore sets the project ellipsoid to the map CRS's own
when the project has none and the map CRS does not keep distances, and says so
(`project_ellipsoid_set`, warning). The change is in the changes log and reverts with the
atlas. A project that already has an ellipsoid is left alone.
