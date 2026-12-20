# ADR-0006: MCP SDK: official `mcp` Python SDK

- **Status:** Accepted
- **Date:** 2026-12-10

## Context

Candidates (PyPI, 2026-12-10):

| Package | Version | Python | Licence |
|---|---|---|---|
| `mcp` (official SDK, modelcontextprotocol/python-sdk) | 2.3.0 | ≥3.10 | MIT |
| `fastmcp` (standalone) | 4.2.8 | ≥3.11 | Apache-2.0 |

We need Python 3.10 (ADR-0002). We also need fine control over the protocol surface:
meta-tools that dispatch to a dynamic catalogue, `structuredContent` alongside text, image
content, resource links, progress notifications driven by `QgsProcessingFeedback`,
cancellation, and `tools/list_changed`.

Verified on the development machine: `mcp==2.3.0` installs into a
`--system-site-packages` venv on QGIS's Python 3.10 with PyQGIS 3.44 importable. The SDK
provides `stdio`, `streamable_http`, `lowlevel` and `transport_security` modules.

## Decision

- Use the **official `mcp` SDK**, pinned to a compatible major version (`mcp>=2.3,<3`).
- Build on its **low-level server API** (`mcp.server.lowlevel`), not the high-level decorator API.
  Our tools come from our own registry, not from functions decorated for the SDK.
- Keep all SDK use inside `mcp_for_qgis.server`, so an SDK change affects one package.

## Alternatives considered

- **`fastmcp` standalone:** good ergonomics, but it requires Python ≥3.11 (excludes the Ubuntu 22.04
  QGIS Python) and adds a layer between us and the protocol that we would mostly bypass.
- **Write our own protocol implementation:** full control, but we would maintain transport,
  session and auth code that the SDK already handles. Epic did this in C++ and the live probe
  showed protocol bugs (unframed SSE, empty `serverInfo`, no GET stream). Not worth it.

## Consequences

- We track SDK releases (Renovate). Major upgrades are deliberate and come with an ADR if
  behaviour changes.
- The SDK brings `pydantic`, `starlette`, `anyio` and other dependencies into the server
  package only. The plugin never depends on them (ADR-0005).
