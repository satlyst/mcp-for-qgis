# mcp-for-qgis-host

The MCP for QGIS host: tools implemented on PyQGIS, served over the MCP for QGIS Host Protocol.
GPL-2.0-or-later, like QGIS. Runs inside QGIS's own Python with no third-party dependencies.

- `python -m mcp_for_qgis_host.headless`: headless host on stdin/stdout (started by `mcp-for-qgis serve`).
- `mcp_for_qgis_host.toolsets`: `project`, `layers` (more to come).
- `qgis_plugin/`: QGIS Desktop plugin (live mode, Phase 9).
