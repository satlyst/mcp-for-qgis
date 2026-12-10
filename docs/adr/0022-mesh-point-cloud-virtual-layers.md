# ADR-0022: Mesh, point cloud and virtual layers

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research and validation:** [layer-kinds-research.md](../research/layer-kinds-research.md)

## Context

`layers.add` opened vectors, rasters and (minimally) point clouds. Meshes (hydraulic and
ocean model results), full point-cloud support and virtual layers (SQL views) were missing.
Measured on QGIS 3.44, each of them reports success while being unusable or wrong:

- **Point clouds** are valid before they are indexed. In a read-only folder they are never
  indexed; the only message goes to stderr.
- **Mesh result files** fail to attach with a bare False. Maps show bed elevation, and
  sampling returns NaN everywhere until the layer is drawn.
- **Virtual layers** do not reproject: a spatial join across CRSs returns no rows.

## Decision

1. **Extend `layers.add`; do not add a tool per format.**
   - Meshes: `kind="mesh"` plus `datasets` for result files.
   - Point clouds: `index_dir` and `wait_s`.
   - Both are described by `layers.info` (datasets and times; index, statistics, Z and
     classes).
2. **Point clouds:**
   - Wait for the index and statistics within a budget.
   - Say where the index was written and how big it is.
   - Index through a link in a writable folder when the source folder is read-only.
   - Fail with `index_failed` rather than return an empty layer.
   - Flag sampled statistics and assumed Z units.
3. **Meshes:**
   - Check that result files really attached.
   - Build the triangular mesh before sampling.
   - Report a reason for every missing value (outside, dry).
   - Name the time step actually used.
   - `mesh.show` fixes what maps draw. The Python API lacks the setter, so the layer XML is
     used; it is atomic and restored if the read fails.
4. **Virtual layers** get their own tool, `layers.add_virtual`:
   - Sources are bound by layer id, so renames are safe.
   - Mixed CRSs without `ST_Transform` are critical; degree units are critical.
   - The SQLite error comes back as text; NULL columns and missing uids are reported.

## Alternatives considered

- **Separate `mesh.add` / `point_cloud.add` tools:** more tools for the agent to choose
  between, for the same "open this file" intent.
- **Copying point clouds to a writable folder:** this doubles disk use. A symlink costs
  nothing.
- **Reprojecting virtual-layer sources automatically:** this would change the user's SQL
  semantics silently. Flagging is honest; the agent adds `ST_Transform`.

## Consequences

- Agents can open model results and lidar, read them as numbers, and map the right quantity.
- The index cache for read-only sources lives in the QGIS profile and needs cleaning like
  any cache.
- Point-cloud processing still depends on `pdal_wrench` being installed.
