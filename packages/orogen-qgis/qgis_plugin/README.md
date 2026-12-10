# QGIS Desktop plugin (Phase 9)

The live-mode plugin will serve the same Orogen Host Protocol from inside QGIS Desktop over a
local, token-authenticated socket, reusing `orogen_qgis.toolsets`. Its build step vendors
`orogen_protocol` (stdlib only) so the plugin installs from plugins.qgis.org with no pip step.
