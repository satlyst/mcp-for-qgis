# Orogen

**Let AI agents do real GIS work in QGIS, and get it right.**

Orogen is a [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) server for
[QGIS](https://qgis.org/). Agents such as Claude Code use it to load data, run analysis, check
their results and produce maps, either headless (servers, batch jobs, CI) or live inside QGIS
Desktop.

> **Status: pre-alpha.** The first end-to-end slice works: `orogen serve` speaks MCP over stdio,
> runs QGIS in a separate headless host process, and offers `project` and `layers` tools with
> units and warnings in every result. See the [roadmap](docs/design.md#7-milestones).

## Why another QGIS MCP?

We ran nine real GIS tasks with the leading open-source QGIS MCP and logged 79 limitations
(12 in the [pilot](docs/research/benchmark-01-nkarasiak-qgis-mcp.md), 67 in the
[stress benchmark](docs/research/qgis-mcp-limitations-log.md)). The dominant failure was **silent
wrong answers**: the WFS reported 100 % of features while returning 11.5 %, slope computed in
degrees came out near 90°, and scaling was applied twice. Orogen is designed around that finding:

- **Results carry units and warnings.** CRS units, raster scale/offset and no-data are stated in
  every description; known traps are flagged with a severity the agent cannot miss.
- **QGIS runs in a separate host process.** A crash or out-of-memory kill in QGIS does not end the
  agent's session. Long jobs move to workers (planned).
- **Tools fail before they change anything.** Paths, CRSs and overwrite rules are checked
  first, and unsaved work is never discarded silently.
- **Schemas come from the code.** Each tool's schema is generated from its typed signature, so
  the schema and the runtime cannot drift apart. Tool search keeps the agent's context small.

## Quick start (development)

```bash
scripts/dev/setup.sh            # venv on QGIS's Python, installs the workspace
uv run orogen doctor            # checks QGIS and starts the headless host
uv run orogen install --client claude-code   # or cursor, vscode, codex, gemini
```

`orogen install` writes the client's own config format (project scope by default, `--scope
user` for all projects, `--print` to see it first). Other transports:

```bash
uv run orogen serve --transport http          # Streamable HTTP on 127.0.0.1:8410/mcp
# prints the bearer token; set OROGEN_HTTP_BEARER to fix it for client configs:
uv run orogen install --client cursor --transport http
```

The HTTP server listens on loopback only and needs the bearer token on every request. Besides
tools, Orogen offers workflow guides (`list_skills`, or as MCP prompts), and resources for the
project, layers and Processing algorithms (`orogen://project`, `orogen://layers/{layer}`,
`orogen://algorithms/{id}`).

## Repository layout

| Path | What | Licence |
|---|---|---|
| `packages/orogen/` | MCP server: catalogue, tool search, results, host management, CLI | Proprietary |
| `packages/orogen-qgis/` | QGIS host: tools on PyQGIS, headless worker, (later) Desktop plugin | GPL-2.0-or-later |
| `packages/orogen-protocol/` | Host protocol + tool SDK (schemas, validation, registry); stdlib only | MIT |
| `docs/` | Design, ADRs, research | Proprietary |

Why three licences: [ADR-0011](docs/adr/0011-licensing-open-core.md). Architecture:
[design document](docs/design.md) and [ADRs](docs/adr/).

## Licence

Multi-licensed; see [LICENSE](LICENSE). Copyright (c) 2026 Satlyst.
