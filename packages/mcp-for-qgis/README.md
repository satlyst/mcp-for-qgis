# MCP for QGIS

<!-- mcp-name: io.github.satlyst/mcp-for-qgis -->

**Let AI agents do real GIS work in QGIS, and get it right.**

MCP for QGIS is a [Model Context Protocol](https://modelcontextprotocol.io/) server for
[QGIS](https://qgis.org/). Agents such as Claude Code use it to load data, run analysis, check
their results and produce maps, either headless or live inside QGIS Desktop.

## Requirements

- **QGIS 3.40 or newer**, installed on the same machine (3.44 LTR and 4.x are tested). This
  package does not install QGIS.
- Linux or Windows, Python 3.10 or newer.

## Use

```bash
uvx mcp-for-qgis doctor    # finds QGIS and checks it
uvx mcp-for-qgis serve     # speaks MCP on stdio
```

`mcp-for-qgis serve` starts QGIS in a separate host process and exposes its tools with
progressive disclosure (`list_toolsets`, `search_tools`, `describe_tools`, `call_tool`). The
server never imports QGIS itself; the wheel carries the host code and runs it on QGIS's own
Python. If QGIS is not found, pass `--qgis-python` or set `QGIS_PYTHON`.

Setup for MCP clients, QGIS Desktop live mode and the full documentation:
<https://github.com/satlyst/mcp-for-qgis>

Licence: GPL-2.0-or-later, see `LICENSE`.
