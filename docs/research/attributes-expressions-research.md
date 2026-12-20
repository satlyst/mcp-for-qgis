# Attributes and expressions: research and validation

QGIS 3.44.16, 2026-12-10. Probes on memory layers, GeoPackage, Shapefile, GeoJSON and CSV
copies, and the real Mandakini catchment (EPSG:32644, 1 polygon). Tests:
`packages/mcp-for-qgis-host/tests/test_attributes_expressions.py`. They check areas against the closed-form area
of a lon/lat cell on WGS 84 (within 0.01 %) and pin QGIS's value, which matches GeographicLib
(checked with pyproj during the research).

## What goes wrong without anyone noticing

### Measuring

| Case | Measured | Consequence |
| --- | --- | --- |
| `$area` on EPSG:4326, project with **no ellipsoid** | 1 x 1 degree cell at 30 N: **12,392 km²**; true 10,642 km² (+16 %); at 60 N 12,392 vs 6,123 (+102 %) | Square degrees times the equator's scale, labelled m² |
| A new MCP for QGIS project | Ellipsoid NONE, CRS invalid; **adding an EPSG:4326 layer sets neither** | Every `$area` is wrong as above until the project CRS is set |
| `QgsProject.setEllipsoid()` without a project CRS | `ellipsoid()` still returns NONE | Virtual `$area` fields stay wrong |
| `area($geometry)` on EPSG:4326 | 1.0 (square degrees) | — |
| `area(transform($geometry, 'EPSG:32644', 'EPSG:4326'))` on Mandakini | **0.154** | Square degrees, with no warning (found in the real-data run) |
| `buffer($geometry, 100)` on EPSG:4326 | A 100-degree buffer | — |
| `$length` of a polygon | NULL, no error | `$perimeter` was meant |
| `1/0` | NULL, no error | — |
| `$area` of a cell | Matches GeographicLib's geodesic polygon area to every digit; differs from the parallel-bounded cell by at most 0.003 % | QGIS treats polygon edges as geodesics |

### Expressions

| Case | Measured | Consequence |
| --- | --- | --- |
| `'name' = 'Tehri'` (field name in single quotes) | Always false | Compares two pieces of text |
| `to_int('abc')`, an unknown field | Per-feature evaluation errors | The field calculator writes NULL |
| `"code" = 1` where code is the text `'01'` | True | Expressions convert text to numbers; table joins do not |

### Writing fields

| Format | Measured |
| --- | --- |
| Shapefile | A 22-character name is cut to `a_very_lon`. The commit then fails ("field with index 3 is not the same") **after the fields were added: every value is NULL**. DateTime fields are refused. |
| GeoPackage | 2.7 in an integer field is stored as **3**. Text longer than the field length is stored anyway. A local datetime comes back in UTC. |
| GeoJSON | 2.7 becomes 3. |
| Memory | Text longer than the field: the **whole commit fails**. |
| CSV (OGR) | Editable; every field is text. |

### Joins

| Case | Measured | Consequence |
| --- | --- | --- |
| Table join, integer key vs text `'01'`, `'03'` | No match | Silent NULLs |
| Table join, duplicate keys | Takes one row: the **last** with the memory cache, the **first** without | — |
| Spatial join, one-to-many | 4 districts become 5 rows | Sums double count |
| Spatial join, `JOINED_COUNT` / non-matching output | Report what happened | Only if someone reads them |

## Design (ADR-0023)

- **`expressions.evaluate`:**
  - Checks the expression: parse errors with a hint, unknown fields with did-you-mean, field
    names in single quotes found by walking the expression tree.
  - Evaluates it once, or on features (`filter`, `fids`, `limit`).
  - Counts errors and NULLs, and states the type.
- **`expressions.aggregate`:**
  - count, count_distinct, count_missing, sum, mean, median, min, max, range, stdev,
    majority, minority.
  - Optional `group_by` and `filter`; NULLs and errors are counted and left out.
- **Units and ellipsoid:**
  - Every evaluation measures on an ellipsoid: the project's, otherwise the layer CRS's
    (`ellipsoid_from_layer`), in `area_units` / `distance_units`.
  - `measures` says what each measurement means, e.g. "$area: ellipsoidal on WGS 84
    (EPSG:7030), in km²".
  - Planar `area()`, `perimeter()`, `length()`, `distance()` and `buffer()` on geometry in a
    geographic CRS are critical. The CRS is that of the layer, or the target of a
    `transform()` inside the call.
- **`fields.calculate`:**
  1. Computes every value first.
  2. Converts each to the field type with `QgsField.convertCompatible`. It refuses values
     that cannot be stored and writes nothing; it warns about rounding.
  3. Refuses names the format would cut (Shapefile, 10 characters).
  4. Writes in one edit session, rolling back on failure; a field it created is removed again.
  5. **Reads the values back from the data source** and reports any that changed.

  Other rules:
  - Existing fields are replaced only with `overwrite=true`. Joined fields are refused.
  - A layer the user is editing keeps the change in its edit session (`in_edit_session`).
  - `virtual=true` adds an expression field; when the project has no ellipsoid it sets the
    project CRS and ellipsoid from the layer, as QGIS desktop does.
- **`fields.add` / `rename` / `delete`:**
  - Check the provider's capabilities, name clashes, format limits and the primary key.
  - Report styles, labels, filters, virtual fields and joins that use the field.
  - Verify the data source afterwards.
- **`fields.join`:**
  - Reports matched / unmatched / NULL keys and duplicate keys (only the last row is used).
  - `key_format` counts unmatched keys that would match ignoring leading zeros, spaces or case.
  - Refuses joining a layer to itself, joining twice, and circular joins.
- **`fields.unjoin`** removes a join.
- **`fields.spatial_join`:**
  - Runs `native:joinattributesbylocation`, or `joinbylocationsummary` for `method=summary`,
    into a new layer.
  - Reports joined, unmatched and extra rows, and a CRS difference.

## Validation

| Check | Result |
| --- | --- |
| `$area` of four cells (30 N, 30 N, 60 N, equator), project without ellipsoid | Matches GeographicLib to every digit (pyproj, research) and the parallel-bounded cell to 1e-4; 10,642.456 km² (QGIS alone: 12,392) |
| `sum($area)` by district | Equal to the sum of the reference areas |
| Mandakini, `sum($area)` | **1,642.152 km²** (the hydrology toolset measured 1,642.17 km² from cells); planar UTM 1,642.243; the same in an EPSG:4326 copy |
| Written into GeoPackage and reopened | Values identical |
| `"pop" / 3` into an integer field | `rounded` warning; 667 stored |
| Text longer than the field | Refused, nothing written |
| 19-character name on a Shapefile | Refused before writing, file unchanged |
| DateTime field on a Shapefile | `not_supported`, listing the supported types |
| Virtual `$area` | Project CRS and ellipsoid set; live values correct |
| Layer already in an edit session | Change stays in the session, not saved |
| Table join 1/1/2/3 vs '01'/'2'/'2'/'03'/'99' | 1 matched, 3 unmatched, `key_format` (3), `duplicate_keys` (1); value 250 = the last row |
| Key fixed with `fields.calculate(to_int("code"))` | 4 of 4 match |
| Spatial join, wells in EPSG:32644 on cells in EPSG:4326 | first: 2 joined, 2 unmatched; all: 5 rows (+1); summary: depth sums 30 and 40 |
