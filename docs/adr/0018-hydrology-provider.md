# ADR-0018: Hydrology as an MCP for QGIS Processing provider built on one D8 flow model

- **Status:** Accepted
- **Date:** 2026-12-10
- **Research:** [hydrology-toolset-research.md](../research/hydrology-toolset-research.md)

## Context

Benchmark 01 (Mandakini catchment) showed that a standard QGIS install cannot do a complete
watershed study:

- there is no stream order, no longest flow path, no main stem and no morphometry;
- outlet snapping silently picks the larger river at a confluence;
- catchments that drain from beyond the DEM are not flagged.

The usual add-ons (SAGA, GRASS `r.stream.*`, WhiteboxTools, TauDEM) cannot be assumed to be
installed, and each uses its own conventions. Every hydrology result must be scientifically
defensible: stated definitions, physical units and known artefacts reported (ADR-0013).

## Decision

1. **Own implementation, in the GPL host.** The algorithms live in `mcp_for_qgis_host.hydro`, use
   NumPy only and follow the published methods in the research note:
   - Lindsay (2016) breach-then-fill;
   - Barnes et al. (2014) priority-flood fill and flat resolution;
   - D8, plus Tarboton (1997) D∞ and Quinn et al. (1991) MFD;
   - Strahler, Shreve and Hack stream order;
   - Nobre et al. (2011) HAND;
   - Beven and Kirkby (1979) TWI;
   - Tarboton et al. (1991) drop analysis.
2. **A QGIS Processing provider, `mcp_for_qgis`.** The algorithms are Processing algorithms, so they
   inherit what `processing.run` already does:
   - validation and pre-run checks;
   - background jobs on killable workers, with atomic outputs (ADR-0017);
   - overwrite protection;
   - measured outputs.

   They also appear in QGIS Desktop's toolbox. Each algorithm returns a `REPORT`.
   `processing.run` turns the report's warnings into MCP for QGIS warnings.
3. **One flow model.** Every downstream algorithm takes the D8 direction raster (ESRI codes,
   tagged `MCP_FOR_QGIS_D8=esri`) and derives everything from it, so streams, catchments, paths and
   HAND are consistent. GRASS and TauDEM encodings are accepted explicitly.
4. **Physical units throughout.** Areas are in km², lengths in m, and thresholds are in km², so a
   threshold means the same at any resolution. For geographic DEMs, cell sizes and areas are
   computed on the CRS's ellipsoid.
5. **Edge contamination is tracked per cell.** Any result fed by water that may come from beyond
   the DEM gets a critical warning.

## Alternatives considered

- **Wrap GRASS `r.watershed` / `r.stream.*`:** the stream add-ons are not installed by default,
  GRASS mapsets add overhead, and tie-breaking and edge handling differ from tool to tool. GRASS
  stays available through `processing.run` and is used as a cross-check.
- **Dedicated tools outside Processing:** these would need their own job, staging and cancellation
  machinery.
- **Require WhiteboxTools:** it is an external binary with its own licence and not part of QGIS.

## Consequences

- Hydrology works on any QGIS 3.40+ install. Results are deterministic and documented.
- Pure-Python priority-flood is slower than C++. It is measured at about 18 s per 6 M cells, and
  DEMs over 50 M cells are refused with a hint to clip.
- MCP for QGIS owns the correctness of these algorithms. Analytic tests and cross-checks against GRASS
  on real data are required for every change.
