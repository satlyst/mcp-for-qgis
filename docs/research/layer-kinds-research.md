# Mesh, point cloud and virtual layers: research and validation

**Setup:** QGIS 3.44.16 / GDAL 3.4 / PDAL provider with untwine, 2026-12-10.

**Data:**
- PDAL test files `1.2-with-color.las` (no CRS) and `autzen_trim.laz` (EPSG:2994, feet).
- The remote COPC `autzen-classified.copc.laz` (10.65 million points).
- A synthetic 2DM mesh with ASCII DAT results that include a dry face.
- Memory layers in EPSG:4326 and EPSG:32644.

Tests are in `packages/mcp-for-qgis-host/tests/test_layer_kinds.py`. They write their own LAS and
mesh files, so every count and value is known exactly.

## What goes wrong without anyone noticing

| Layer kind | Measured behaviour | Consequence | Guard |
| --- | --- | --- | --- |
| Point cloud (PDAL) | Valid at once; untwine indexes in the background into `<name>.copc.laz` **next to the source** (705 KB for a 603 KB LAZ) | An agent reads statistics or renders before the index exists; disk fills in the data folder | Wait for index and statistics (`wait_s`); report `index_written` with path and size |
| Point cloud, read-only folder | Indexing fails with "Can't open file … for output" **on stderr only**; layer stays valid, no index, no statistics, draws nothing | A layer that looks fine and is empty | Index via a link in `index_dir` / profile cache (`index_elsewhere`); `index_failed` if it still fails |
| Remote COPC | Statistics from **963,719 of 10,653,336** points (9 %) | Rare classes and Z extremes can be missing; counts are of the sample | `statistics_sampled` (warning) |
| LAS | No Z units; LAS 1.2 often has no CRS | Heights in feet read as metres | `missing_crs` (critical), `z_units_assumed` |
| Point cloud statistics | `statisticsOf("Z").mean` is 0.0 | A wrong mean height | Mean not reported |
| Mesh result file | `addDataset` returns only False; reason on stderr | Results silently missing | Check the group count rose; else `dataset_failed` |
| Mesh rendering | Draws group 0 (usually "Bed Elevation") at the first step | A "flood depth" map shows terrain | `mesh_shows_first_group`; `mesh.show` |
| Mesh values | `datasetValue` is **NaN for every point** until the triangular mesh is built (normally by drawing) | Headless sampling returns nothing | Build it before sampling |
| Mesh time | A time between steps returns the earlier step (no interpolation); DAT times are hours with no reference | Values from the wrong time | `time_step_used`; `relative_times` |
| Mesh dry faces | NaN for inactive faces | NaN read as 0, or dry as missing | Reason per value; `inactive_faces` |
| Virtual layer, two CRSs | `ST_Intersects` across EPSG:4326 and EPSG:32644 returns **0 rows**, no error | Spatial joins silently empty | `mixed_crs` (critical without `ST_Transform`), `empty_result` |
| Virtual layer units | `ST_Area` on EPSG:4326 gives 0.000314 (square degrees); `ST_Area(geom, 1)` returns **NULL** | Areas in degrees; NULL columns | `degrees_in_sql` (critical); `null_column` |
| Virtual layer errors | Reason only in the provider's HTML error; `layer.error()` is empty | "No reason given" | HTML stripped into `sql_error` |
| Virtual layer ids | Without `uid`, ids are row numbers (0, 1, …), not source ids | Selections and joins back to sources misalign | `no_uid` (info); `uid` |

## Python API gaps (QGIS 3.44)

- **`QgsMeshLayer.triangularMesh()`** is not exposed. "Inside the mesh" is decided with
  `snapOnElement(Face, point, 0)`.
- **`setStaticScalarDatasetIndex` / `setStaticVectorDatasetIndex`** are not exposed. The time
  step to draw is set in the layer XML (`static-active-dataset`) and read back with
  `readLayerXml`. Two details:
  - Renderer settings must be set first, because the XML re-reads them.
  - The data provider object is replaced, so references to it must be re-fetched.
  - Result files must be attached through the layer (`addDatasets`), not the provider: the
    layer keeps the list it re-attaches on reload. With the list in memory and in the XML,
    **QGIS 3.40 attaches each file twice** (3.44 skips duplicates; found by CI). The tool
    leaves the list out of the XML it reads back. A test reloads three times, then saves
    and reopens the project.
- **PDAL Processing algorithms** (`pdal:*`) need the `pdal_wrench` binary, which is absent
  on this build. The tools do not depend on them.

## Design

- **`layers.add`:**
  - New `kind="mesh"` (auto for .2dm, .sww, .slf, .xmdf, …; NetCDF/GRIB meshes need
    `kind="mesh"`) and `datasets` for mesh result files.
  - Point clouds get `index_dir` and `wait_s`, and are described with: point count,
    attributes, index state and file, statistics state and sample size, Z range and assumed
    units, and ASPRS classes with counts.
- **`layers.add_virtual`:** one `SELECT`, with sources bound **by layer id** (renaming a
  source afterwards is safe; tested). It checks the CRSs and units first, then reports NULL
  columns and missing uids.
- **`mesh.sample`:** values at points, at one step or all steps, with the reason when there
  is no value (outside the mesh, dry face) and the step actually used.
- **`mesh.show`:** the dataset group and step to draw, with a colour range from that step;
  turns off time animation for the layer.
- **`layers.info`:** describes meshes, point clouds and virtual layers the same way.

## Validation (QGIS 3.44)

| Check | Result |
| --- | --- |
| Synthetic LAS, 1,000 points | Indexed beside the source (`index_written`); count 1,000; classes {1: 100, 2: 600, 6: 300}; Z 100.25–199.75 exact; `missing_crs` critical; `crs=` fixes it |
| Same LAS in a read-only folder | Indexed in `index_dir`; nothing written to the folder |
| autzen_trim.laz | EPSG:2994 (feet): `non_metric_units`, `z_units_assumed`; classes 1: 83,893, 2: 26,107 |
| Remote COPC | 10,653,336 points; `statistics_sampled` |
| 2DM + DAT | 6 vertices, 3 faces; Depth on vertices, 2 steps 0–1.5 h; `mesh_shows_first_group`, `relative_times`; a wrong result file gives `dataset_failed` |
| `mesh.sample` | Dry face: no value at 0 h, 4.333 at 1.5 h (mean of 2, 6, 5); quad centre 3.0; outside point flagged; 1.2 h uses the 0 h step (`time_step_used`); points in EPSG:4326 transformed |
| `mesh.show` | Map at 0 h one colour, at 1.5 h a gradient; result file still attached |
| Virtual join across CRSs | 0 rows, `mixed_crs` critical + `empty_result`; with `ST_Transform` 1 row |
| Virtual units | Degrees critical; `ST_Area(g, 1)` gives `null_column`; projected buffer area 31,393 m² (π·100² with polygon segments) |
| Virtual errors | Syntax error message from SQLite; missing layer lists the layers; `DELETE` refused; CTE works; uid keeps ids 10, 11, 12; source renamed afterwards still resolves |

## Not done

- Point-cloud processing (clip, filter, to raster) needs PDAL Processing (`pdal_wrench`).
  The processing toolset runs it where it is installed.
- Mesh: 3D layered (volume) datasets are only described, not sampled; edge (1D) meshes are
  described but not sampled.
- Virtual layers over layers from other projects or files (`QgsVirtualLayerDefinition`
  sources by provider URI) are not exposed yet.
