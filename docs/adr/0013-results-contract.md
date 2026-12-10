# ADR-0013: Results contract: units, warnings, completeness

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

The stress benchmark (`docs/research/qgis-mcp-limitations-log.md`) ran eight real GIS tasks.
Its dominant finding was that **tools reported success on wrong answers**:

- WFS: 11.5 % of features returned while 100 % was reported (L-64);
- slope ≈ 90° on a geographic DEM (L-66);
- raster scale/offset applied twice (L-58);
- a stale layer overwrote a fresh output (L-61);
- sampled statistics 2× off (L-53);
- a background job reported success after a GDAL failure (L-45).

A careful agent caught these only by re-checking every number by eye. Missing units (degrees vs
metres, feet vs metres, hours vs minutes) caused most of them.

## Decision

Every tool result has the same envelope, from the host protocol up to MCP:

```json
{"is_error": false, "data": {...}, "text": null,
 "warnings": [{"code": "geographic_crs", "severity": "critical|warning|info",
               "message": "...", "details": {...}}],
 "complete": true}
```

1. **Units are data.** Descriptions state CRS horizontal units (and vertical CRS where known),
   raster data type, no-data, scale/offset, pixel size in CRS units. Measurements carry their
   unit. Nothing is unitless.
2. **Warnings, not silence.** Tools attach warnings for known traps. Severity `critical` means
   "the result is probably wrong". The MCP adapter prints warnings **first** in the text the
   model reads, sorted by severity, and also returns them in `structuredContent`.
3. **Completeness is explicit.** Paged, truncated, sampled or partial results set
   `complete: false`. The adapter prints a `PARTIAL` notice.
4. **Errors are data** with `code`, `message`, `hint` and `details` (valid choices, every
   argument problem at once), never bare tracebacks.
5. **Fail before mutating.** Tools validate paths, CRSs, overwrite rules and unsaved-work rules
   before changing anything. A failed call leaves the state as it was (benchmark L-01).
6. **Secrets never appear in results** (`sig=`, `token=`, passwords are redacted from data source
   URIs; L-67).
7. A **validation layer** (Phase 12, brought forward into M1–M3) adds post-conditions to
   analysis tools: output exists and is readable, value ranges plausible (NDVI ∈ [−1, 1], slope
   < 90°), feature counts match the source, outputs are fresh (no stale layers).

## Alternatives considered

- **Leave validation to the agent:** the benchmark showed this works only with a very careful
  agent and many extra calls. Most agents will ship the wrong number.
- **Raise errors for suspicious results:** too strict. Geographic CRSs are fine for many tasks,
  so a warning with a severity lets the agent decide.

## Consequences

- Tool authors must think about units and traps for every tool (enforced in review and in the
  PR template).
- Text results get slightly longer. In exchange, wrong numbers are much less likely to be
  reported.
- The eval suite gets explicit ground-truth checks for each silent-failure case.
