# ADR-0004: Project name: MCP for QGIS

- **Status:** Accepted
- **Date:** 2026-12-20 (replaces the provisional name chosen on 2026-12-10)

## Context

The project started under a generic working name. Checked 2026-12-10:

- The QGIS plugin repository already lists "QGIS MCP", "QGIS Agent MCP", "WAI QGIS MCP",
  "QGIS Salah MCP", "QGIS Agent", "QGIS AI Agent", "QGIS Copilot", "GeoAgent", "AgenticGIS"
  and about 30 other AI plugins.
- On GitHub, `jjsantos01/qgis_mcp` and `nkarasiak/qgis-mcp` are well known.

A coined name was used while the project was built. Before the public release the owner chose
a descriptive name instead: people looking for an MCP server for QGIS should find the project
by searching for exactly that, and the name should say what the project is without explanation.

## Decision

The project is named **MCP for QGIS**, written `mcp-for-qgis` wherever a single token is needed.

| Where | Name |
|---|---|
| Product name in prose and in the QGIS menu | MCP for QGIS |
| GitHub repository | `satlyst/mcp-for-qgis` |
| Server distribution, CLI and default MCP server name | `mcp-for-qgis` (`mcp-for-qgis serve`, `install`, `doctor`) |
| Server import package | `mcp_for_qgis` |
| Protocol distribution / import package | `mcp-for-qgis-protocol` / `mcp_for_qgis_protocol` |
| QGIS host distribution / import package | `mcp-for-qgis-host` / `mcp_for_qgis_host` |
| QGIS plugin folder | `mcp_for_qgis_desktop` |
| MCP server name in QGIS Desktop mode | `mcp-for-qgis-desktop` |
| Processing provider id | `mcp_for_qgis` (algorithms: `mcp_for_qgis:hydro_*`) |
| Resource URI scheme | `mcp-for-qgis://` |
| Environment variables | `MCP_FOR_QGIS_*` |
| Config and state folders, project policy file | `mcp-for-qgis/`, `mcp-for-qgis.toml` |

- Tagline: "Let AI agents do real GIS work in QGIS."
- Keywords for discoverability: qgis, mcp, model context protocol, ai agent, claude, gis
  automation, hydrology, geology

Python import packages and the Processing provider id use underscores because a hyphen is not
valid in a Python identifier; everything else uses hyphens.

## Alternatives considered

| Name | Why not |
|---|---|
| `qgis-mcp`, `qgis_mcp`, `qgis-agent`, `qgis-copilot` | Taken or confusable with existing plugins and repositories |
| A coined, non-descriptive name | Distinctive, but says nothing about the product and is not what people search for |

## Consequences

- The name is close to existing "QGIS MCP" projects. The README and the plugin description must
  make clear which project this is (publisher: Satlyst).
- Not yet checked: whether `mcp-for-qgis`, `mcp-for-qgis-protocol` and `mcp-for-qgis-host` are
  free on PyPI, and whether "MCP for QGIS" is free in the QGIS plugin repository. Check both and
  reserve the names before the first public release.
- "QGIS" is a trademark of QGIS.org. Using it in a product name needs a check against the QGIS
  trademark guidelines before release.
- The name is fixed once v0.1.0 is published.
