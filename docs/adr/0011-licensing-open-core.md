# ADR-0011: Licensing: open core (proprietary server, GPL QGIS host, MIT protocol)

- **Status:** Accepted (pending legal review before the first external distribution)
- **Date:** 2026-12-10
- **Supersedes:** [ADR-0003](0003-licence-gpl-2.0-or-later.md)

## Context

- Satlyst intends to **sell MCP for QGIS commercially**. ADR-0003 licensed everything GPL-2.0-or-later,
  which allows selling copies but lets any customer redistribute the whole product for free.
  That rules out licence revenue.
- QGIS and PyQGIS are GPL-2.0-or-later. Code that imports PyQGIS and runs in the QGIS process
  (the Desktop plugin, a headless QGIS worker) is generally treated as a derivative work and must
  be distributed under a GPL-compatible licence. plugins.qgis.org also requires GPL-compatible
  plugins.
- The GPL FAQ treats programs that communicate "at arm's length" (pipes, sockets, command-line
  arguments) through a generic protocol as separate works. Exchanging complex internal data
  structures can blur that line.
- No third party owns code in this repository, and no outside contributions have been accepted.
  The licence can change freely now. We will **build everything from scratch** (ADR-0014), so we
  inherit no other project's licence.
- Most of the value found in the benchmarks lives outside QGIS: result validation, the job
  engine, data access (STAC, signed URLs), capability packs (point clouds, time series) built on
  permissive libraries (GDAL is MIT, PDAL BSD, numpy BSD), skills and domain workflows,
  provenance, team and enterprise features.

## Decision

Split the product along the process boundary into three packages:

| Package | Runs in | Licence | Contents |
|---|---|---|---|
| `mcp-for-qgis` | its own process | **Proprietary** (`LicenseRef-Satlyst-Proprietary`) | MCP server, catalogue and tool search, result rendering, host management, validation, job engine, data access, skills, CLI, licensing |
| `mcp-for-qgis-host` | QGIS's Python (headless worker or Desktop plugin) | **GPL-2.0-or-later** | Tool implementations on PyQGIS, headless host, QGIS plugin |
| `mcp-for-qgis-protocol` | both sides | **MIT** | MCP for QGIS Host Protocol (JSON-RPC 2.0 over NDJSON), tool SDK (schema generation, validation, registry), stdlib only |

Rules that keep the boundary clean (enforced in CI by `scripts/ci/check_boundaries.py` and
`scripts/ci/check_licenses.py`):

1. `mcp-for-qgis` **never imports** `qgis`, `processing`, Qt, `osgeo` or `mcp_for_qgis_host`, not even in
   tests. It talks to QGIS only through the documented host protocol, in another process.
2. The host protocol is **generic and documented**: tool names, JSON arguments, JSON results.
   It is independently useful (any client can drive an `mcp-for-qgis-host` host), and its spec is MIT.
3. `mcp-for-qgis` has **no copyleft dependencies** (GPL, AGPL, LGPL, SSPL, EUPL). MPL-2.0 is allowed
   unmodified.
4. Every source file carries an SPDX header for its package's licence.
5. Contributions: Satlyst staff and contractors under IP-assignment agreements. External
   contributors sign a **CLA** (to be drafted), so that Satlyst can relicense or dual-license
   its own GPL code later. All commits carry a DCO sign-off.
6. The proprietary package is marked `Private :: Do Not Upload`, so PyPI refuses it. It will be
   distributed through a licensed channel (private index or download portal) under an EULA.

## Alternatives considered

- **Everything GPL, sell support/hosting (ADR-0003):** simplest and community-friendly, but there
  is no licence revenue, and competitors may resell our work.
- **Everything proprietary:** impossible for code that runs inside QGIS, and it would cut us off
  from plugins.qgis.org, the main distribution channel.
- **Dual licensing (GPL + commercial) of one codebase:** only possible for code we fully own that
  does not itself depend on GPL code. The QGIS-side code depends on PyQGIS, so it cannot be
  offered under a proprietary licence anyway. The open-core split gives the same commercial
  result more cleanly.
- **Source-available (BSL, Elastic) for the server:** possible later for transparency. It doesn't
  change the boundary design.

## Consequences

- The free GPL host + MIT protocol become the community on-ramp (plugin listing, trust). The paid
  server holds the differentiating value.
- Headless mode no longer runs QGIS inside the server process (see ADR-0012). This also gives
  crash isolation and parallel workers, which the benchmarks showed we need anyway.
- A competitor could write their own server against our GPL host and MIT protocol. Accepted: the
  host alone has little value without the server's validation, jobs, data access and skills.
- **Legal review required** before any external distribution: the EULA, the CLA, trademark
  clearance for "MCP for QGIS", and confirmation of the arm's-length analysis. The licence file of the
  proprietary package is a placeholder until then.
