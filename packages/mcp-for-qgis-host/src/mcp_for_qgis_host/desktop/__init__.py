# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""QGIS Desktop live mode: the MCP for QGIS plugin's host server, live tools and panel (ADR-0027).

The plugin serves the MCP for QGIS Host Protocol from inside the user's QGIS. The MCP for QGIS
server attaches to it (``mcp-for-qgis serve --desktop``) and the agent then works in the window the
user is looking at, with the same tools as headless mode plus tools for the map view, the selection,
the message bar and asking the user to point at the map.
"""
