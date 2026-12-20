# ADR-0005: Process architecture: one server, headless and live backends

- **Status:** Superseded by [ADR-0012](0012-process-architecture-v2.md)
- **Date:** 2026-12-10

## Context

We need the same tools to work in two runtimes: **headless** (no GUI; servers, CI, batch) and
**live** (inside QGIS Desktop, where the user watches and approves). Options for where the MCP
server lives:

1. **Embedded in QGIS** (as Epic does for Unreal 5.8: an HTTP MCP server inside the editor).
2. **External server + bridge** into QGIS (as the community QGIS and Unreal MCPs do).

Constraints specific to QGIS:

- The QGIS Python environment is owned by QGIS and differs per platform (distro packages,
  OSGeo4W on Windows, a bundle on macOS). Installing the MCP SDK and its compiled dependencies
  (`pydantic-core`, `rpds-py`, …) into it is fragile, and the plugin repository expects
  plugins to install without pip.
- MCP clients default to **stdio** servers launched by the client. A GUI application can't
  serve stdio.
- Headless mode has no GUI at all, so there the server *is* the QGIS process.

## Decision

- **One server process, two backends.** `mcp-for-qgis serve` is always the process the MCP client
  talks to (stdio by default, Streamable HTTP optional).
  - `--backend headless` (default when no live QGIS is found): the server starts QGIS in-process
    (`QgsApplication`, offscreen) and runs the toolsets directly.
  - `--backend live`: the server connects to a running QGIS Desktop through the **MCP for QGIS
    plugin's local bridge** and forwards calls; schemas come from the plugin.
- **The bridge** is newline-delimited JSON-RPC 2.0 over a local socket (`QLocalServer` named
  pipe / Unix socket, TCP loopback fallback), implemented with QtNetwork on the Qt event loop.
  It is authenticated by a per-launch random token written to a user-only file in the QGIS
  profile directory. Operations: `hello`, `catalog`, `call`, `cancel`, `progress` / `log` events,
  `catalog_changed`.
- **Dependency rule:** everything that runs inside QGIS (`mcp_for_qgis.core`, `toolsets`, `skills`,
  `bridge`, `runtime`) imports **only the stdlib and `qgis`**. Third-party packages are used
  only in the server-side packages (`server`, `catalog`, `cli`). This is enforced with an
  import-linter contract in CI. The plugin zip bundles the in-QGIS packages and installs with
  no pip step.
- **Validation happens server-side** (JSON Schema validation with `jsonschema` against the
  schemas the toolsets publish). The toolsets still check semantics (layer exists, CRS valid).

## Alternatives considered

- **Embed the MCP server in QGIS:** a single process in live mode, but it needs third-party
  wheels inside QGIS's Python on every platform, cannot serve stdio, does nothing for headless
  mode, and dies with QGIS. Rejected for M1–M2; revisit after M2 user feedback (design doc §9).
- **Run QGIS headless as a subprocess of the server, even in headless mode:** an extra
  process boundary with no benefit; in headless mode we own the process anyway.

## Consequences

- The live and headless runtimes share 100% of the tool code. Only transport/bootstrap differ.
- The server outlives QGIS restarts in live mode (it reconnects), and a crash in QGIS doesn't
  kill the agent session.
- Writing schema generation and refs in pure stdlib takes slightly more work than using
  pydantic.
- The bridge protocol must be versioned (`hello` negotiates it) because the plugin and server
  can be upgraded separately.
