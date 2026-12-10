# orogen

The Orogen MCP server. Proprietary: see `LICENSE`.

`orogen serve` speaks MCP on stdio, starts a QGIS host process, and exposes its tools with
progressive disclosure (`list_toolsets`, `search_tools`, `describe_tools`, `call_tool`).
`orogen doctor` checks the QGIS installation. The server never imports QGIS (ADR-0011).
