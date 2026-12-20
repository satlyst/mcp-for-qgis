# mcp-for-qgis-protocol

The MCP for QGIS Host Protocol and tool-definition SDK. Pure standard library (Python ≥ 3.10), MIT.

- `jsonrpc`, `framing`: JSON-RPC 2.0 over newline-delimited JSON.
- `schema`: JSON Schema from type hints and Google-style docstrings.
- `validation`: strict argument validation that reports every problem at once.
- `tooling`: `@tool`, `Toolset`, `ToolResult` (data + warnings + completeness), `ToolError`.
- `registry`: name resolution (qualified or short), filters, dispatch with errors as data.
- `dispatcher`: the host side of the protocol (`host.hello`, `tools.list`, `tools.call`, ...).
