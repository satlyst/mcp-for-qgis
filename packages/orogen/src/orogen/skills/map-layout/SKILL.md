---
name: map-layout
description: Make a finished map page (title, map, legend, scale bar, north arrow, credits) or an atlas of one page per feature, and export it to PDF/PNG.
toolsets: [layout, style, map, bookmarks, themes]
version: 1
---
# Map layouts

## 1. Style first
- Vectors: `style_vector(layer, mode="categorized"|"graduated", field=..., ramp=...)`.
  Graduated maps need a `method` (quantile, jenks, equal, pretty) and a sensible number of
  `classes` (5-7). The result lists the legend classes: read them.
- Rasters: `style_raster(layer, mode="pseudocolor", ramp=..., stretch=...)`;
  `mode="hillshade"` for relief under a semi-transparent DEM.
- Labels: `style_labels`.
- Check the look with `map_render` before building the page.

## 2. One page
`layout_create_map(name, title=..., layers=[...] or theme=..., extent=<layer name, bookmark
or {xmin,ymin,xmax,ymax,crs}>, legend_units={"dem": "m"}, credits="Data: ...")`.
- The map frame takes the extent's shape; the scale bar and north arrow avoid the data;
  raster legends get rounded values with units.
- Use `crs` for the map's projection (a projected CRS for a scale bar in metres).
- Saved views: `bookmarks_add(name, extent=...)` then `extent="<bookmark>"`; saved layer sets
  with their styles: `themes_create(name, layers=[...])` then `theme="<name>"`.

## 3. Export and look
`layout_export(layout=name, path="<absolute>.pdf"|".png", dpi=300)` returns a preview image.
Look at it: legend readable, nothing covering the data, title correct, units shown. Fix and
export again rather than handing over a flawed map.

## 4. An atlas (one page per feature)
`layout_create_atlas(name, coverage=<polygon layer>, page_name="<field or expression>",
filter=..., sort_by=...)`, then `layout_export_atlas(layout=name, path="<file>.pdf")` for one
PDF or a folder path for one file per page. Point coverages need a fixed `scale`. The result
lists every page: check the count and names.

## 5. A 3D view (optional)
`map_render_3d(dem=..., azimuth=<direction the view looks toward>, pitch=45,
vertical_scale=...)`. State the vertical exaggeration on anything you hand over.
