# ADR-0023: Attributes and expressions

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research and validation:** [attributes-expressions-research.md](../research/attributes-expressions-research.md)

## Context

Agents could read attributes (`layers.features`, `layers.field_stats`) but could not
evaluate an expression, aggregate one, calculate fields, change fields or join tables.

- In the benchmark rerun, an area per catchment needed "Add geometry attributes" plus a read
  (B8). The result was shown next to `units: degrees` (B9).
- Measured on QGIS 3.44, these operations fail quietly. `$area` in a project without an
  ellipsoid (the default here) is off by cos(latitude). Shapefile name truncation loses
  every value. Numbers are rounded into integer fields. Join keys that differ only in
  format do not match. Duplicate join keys pick an arbitrary row.

## Decision

1. **Two toolsets:**
   - `expressions` (read-only): `evaluate`, `aggregate`.
   - `fields` (writes): `calculate`, `add`, `rename`, `delete`, `join`, `unjoin`,
     `spatial_join`.
2. **Measure on an ellipsoid, always:**
   - The project's ellipsoid, otherwise the layer CRS's, in the units the call asks for.
   - Every result states the method, the ellipsoid and the units.
   - Planar measures (and buffers) on geographic geometry are critical. The tool walks the
     expression tree, so a `transform()` into degrees is caught too.
3. **Check, write, verify:**
   - Values are computed and converted to the field type before anything is written. Values
     that cannot be stored stop the call; rounding is reported.
   - A write is one edit session, rolled back on failure.
   - Values are read back from the data source and differences reported.
4. **Protect data:**
   - Existing values are replaced only with `overwrite=true`.
   - A layer the user is editing keeps the change in its session.
   - Format limits are checked before writing.
   - Virtual fields are offered as a no-write alternative.
5. **Joins report their quality:** matched, unmatched, key-format near misses, duplicate
   keys, and extra rows from one-to-many joins.

## Alternatives considered

- **Leave it to `processing.run` (field calculator, join algorithms):** this writes new
  layers only, and has no unit statements, read-back or key diagnostics.
- **QGIS aggregate functions (`sum($area)`):** they work and are accepted by
  `expressions.evaluate`. `aggregate` iterates itself so that group-by, NULL and error counts
  and units are explicit.
- **Silently set the project ellipsoid for every evaluation:** this changes project state as
  a side effect of a read. Only virtual fields, which QGIS evaluates later with project
  settings, set it, and they say so.

## Consequences

- Areas and lengths come with their units and method, and agree across CRSs (Mandakini:
  1,642.152 km² in UTM and in EPSG:4326).
- In-place edits are limited by format (Shapefile names, CSV text fields). Errors say so
  and suggest a GeoPackage copy.
- Rule-based labeling and some renderers are not inspected for field use (best effort).
