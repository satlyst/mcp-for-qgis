# ADR-0016: Build order v2: correctness and robustness before breadth

- **Status:** Accepted
- **Date:** 2026-12-10
- **Supersedes:** [ADR-0010](0010-build-order.md)

## Context

ADR-0010 put the validation layer in M3 and long-running jobs in M2. The stress benchmark showed
that these two are what separate a usable GIS agent from a dangerous one (ADR-0013). The new
process model (ADR-0012) also makes a worker-based job engine natural early on.

## Decision

1. **M1, trustworthy headless core (v0.1.0 alpha):**
   - repository and CI ✔;
   - tool SDK and host protocol ✔;
   - headless host ✔;
   - MCP server with tool search ✔;
   - results contract with units and warnings ✔;
   - CRS, data I/O and layer toolsets;
   - generated Processing toolset with output summaries;
   - map rendering as MCP images;
   - **validation post-conditions** for analysis tools;
   - **job engine v1**: worker hosts, job handles, progress, cancellation, per-item batch status;
   - **deep doctor**.
2. **M2, data and live (v0.2.0):**
   - data-access layer (STAC search, signed-URL providers with redaction, cloud-optimised GDAL
     defaults, WFS paging to completion, OGC capabilities);
   - live QGIS plugin, approvals, undo / AI-changes log;
   - Streamable HTTP.
3. **M3, capability packs and domain (v0.3.0):**
   - point clouds (PDAL);
   - classification and accuracy assessment;
   - time-series cubes and phenology;
   - SAR basics;
   - siting and viewshed;
   - network allocation;
   - styling and layouts;
   - skills for hydrology, geology and remote sensing;
   - provenance and replay.
4. **M4, v1.0.0:**
   - API freeze;
   - docs;
   - commercial packaging and licensing (EULA, licence keys, distribution channel);
   - QGIS plugin listing;
   - cross-platform support;
   - security review.

## Consequences

- M1 takes longer, but the first alpha already avoids the main failure modes we measured.
- Every new toolset is born with units, warnings and post-conditions instead of adding them
  later.
