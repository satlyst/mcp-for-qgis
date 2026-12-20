# MCP for QGIS: the QGIS Desktop plugin

The plugin serves the MCP for QGIS Host Protocol from inside QGIS Desktop, on 127.0.0.1 with a
per-launch token (ADR-0012, ADR-0027). The MCP for QGIS server attaches to it with
`mcp-for-qgis serve --desktop`. The code lives in `mcp_for_qgis_host.desktop`; this folder is the thin
plugin shell QGIS loads.

Build a zip that installs with no pip step (it vendors `mcp_for_qgis_host` and `mcp_for_qgis_protocol`):

    python packages/mcp-for-qgis-host/qgis_plugin/build_plugin.py --zip dist/mcp_for_qgis_desktop.zip

Install into a QGIS profile for development (symlinks the sources, so edits apply on reload):

    python packages/mcp-for-qgis-host/qgis_plugin/build_plugin.py --install PROFILE_DIR --link

`PROFILE_DIR` is a profile folder such as `~/.local/share/QGIS/QGIS3/profiles/default`
(Windows: `%APPDATA%\QGIS\QGIS3\profiles\default`; `QGIS4` for QGIS 4). On Windows `--link`
makes directory junctions when symbolic links are not allowed.
