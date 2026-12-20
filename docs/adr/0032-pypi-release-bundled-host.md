# ADR-0032: PyPI release with the host bundled in the server wheel

- **Status:** Accepted
- **Date:** 2026-12-20

## Context

- MCP for QGIS is to be listed on the MCP Registry, which lists only servers that anyone can
  install from a public package index. Clients then run `uvx mcp-for-qgis serve`.
- Such an install lives in its own environment, on any Python. The host code must run on
  QGIS's Python, which cannot see that environment. Until now the host was installed into a
  virtual environment built on QGIS's Python (`scripts/dev/setup.sh`).
- Putting the server environment's whole `site-packages` on the host's `PYTHONPATH` would also
  expose the server's dependencies, built for another Python version, to QGIS.

## Decision

1. The `mcp-for-qgis` wheel carries a copy of `mcp_for_qgis_host` and `mcp_for_qgis_protocol` in
   `mcp_for_qgis/_hostlib`, a folder that holds nothing else.
2. When the server starts or probes a QGIS Python, it puts that folder first on `PYTHONPATH`
   (`mcp_for_qgis.hostlib`). Child processes of the host inherit it. The server still never
   imports the host (ADR-0012).
3. A development checkout has no `_hostlib` next to the server sources and works as before.
4. PyPI gets `mcp-for-qgis` and `mcp-for-qgis-protocol` (a dependency of the server), as wheels
   only: the bundle is built from the workspace, which a source distribution would not hold.
   `mcp-for-qgis-host` is not published.
5. The release workflow publishes to PyPI with trusted publishing, then publishes `server.json`
   to the MCP Registry under `io.github.satlyst/mcp-for-qgis` with GitHub OIDC.

## Alternatives considered

- Publish the host and ask users to `pip install` it into QGIS's Python: an extra manual step
  that breaks on externally managed Pythons, and versions can drift apart.
- Copy or link the host into a cache folder at start: more moving parts, and stale copies.

## Consequences

- `uvx mcp-for-qgis doctor` works on a machine that has only QGIS and uv.
- The host always matches the server's version.
- The server wheel must be built from the workspace (`uv build --wheel --package mcp-for-qgis`).
