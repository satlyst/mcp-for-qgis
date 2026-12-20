# mcp-for-qgis

The MCP for QGIS server. Licence: GPL-2.0-or-later, see `LICENSE`.

`mcp-for-qgis serve` speaks MCP on stdio, starts a QGIS host process, and exposes its tools with
progressive disclosure (`list_toolsets`, `search_tools`, `describe_tools`, `call_tool`).
`mcp-for-qgis doctor` checks the QGIS installation. The server never imports QGIS (ADR-0012).
