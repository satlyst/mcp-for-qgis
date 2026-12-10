# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""QGIS Desktop live mode: the Orogen plugin's host server, live tools and panel (ADR-0027).

The plugin serves the Orogen Host Protocol from inside the user's QGIS. The Orogen MCP server
attaches to it (``orogen serve --desktop``) and the agent then works in the window the user is
looking at, with the same tools as headless mode plus tools for the map view, the selection,
the message bar and asking the user to point at the map.
"""
