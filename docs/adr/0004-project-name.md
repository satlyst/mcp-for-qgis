# ADR-0004: Project name: Orogen

- **Status:** Accepted (provisional until v0.1.0)
- **Date:** 2026-12-10

## Context

The working name was `qgis_mcp`. Checked 2026-12-10:

- The QGIS plugin repository already lists "QGIS MCP", "QGIS Agent MCP", "WAI QGIS MCP",
  "QGIS Salah MCP", "QGIS Agent", "QGIS AI Agent", "QGIS Copilot", "GeoAgent", "AgenticGIS"
  and about 30 other AI plugins.
- On GitHub, `jjsantos01/qgis_mcp` and `nkarasiak/qgis-mcp` are well known.
- A generic "QGIS + MCP/agent" name would be lost among these and confused with them.

We want a short, distinctive, pronounceable name that is free on PyPI, GitHub and the QGIS
plugin repository and fits the earth-science audience.

## Decision

The project is named **Orogen**. An *orogen* is a mountain belt formed by tectonic forces;
it suggests building something up from the earth's layers.

- PyPI distribution and import package: `orogen` (free on PyPI as of 2026-12-10)
- CLI: `orogen` (`orogen serve`, `orogen install`, `orogen doctor`)
- QGIS plugin name: "Orogen – AI agent bridge (MCP)", plugin folder `orogen`
- Tagline: "Let AI agents do real GIS work in QGIS."
- Keywords for discoverability: qgis, mcp, model context protocol, ai agent, claude, gis
  automation, hydrology, geology

Collision check: no PyPI package; on GitHub only `orocos-toolchain/orogen` (a 4-star robotics
code generator in an unrelated field); no QGIS plugin.

## Alternatives considered

| Name | Why not |
|---|---|
| `qgis-mcp`, `qgis-agent`, `qgis-copilot` | Taken or confusable with existing plugins |
| Strata | Klavis AI already ships an MCP product called Strata |
| Graticule | A known geocoding library uses the name |
| Isoline | Taken on PyPI; "Isoliner" plugin exists |
| `geomcp`, `gis-agent`, `cartomcp` | Generic; hard to search for |

## Consequences

- The GitHub repository `satlyst/qgis_mcp` should be renamed to `satlyst/orogen` before the
  first public release (GitHub redirects old URLs). The owner does this.
- The name can still change cheaply until v0.1.0 is published. After that it is fixed.
- PyPI name `orogen` should be reserved early, by publishing a placeholder release from CI
  (Phase 14).
