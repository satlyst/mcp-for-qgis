# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""MCP for QGIS, the QGIS Desktop plugin: lets an AI assistant work in this QGIS (live mode).

The plugin carries its own copies of ``mcp_for_qgis_host`` and ``mcp_for_qgis_protocol`` in ``lib/``
(added by ``build_plugin.py``), so it installs from a zip with no pip step.
"""

from __future__ import annotations

import os
import sys
from typing import Any


def classFactory(iface: Any) -> Any:  # noqa: N802 - QGIS plugin API
    """Create the plugin (called by QGIS)."""
    lib = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if os.path.isdir(lib) and lib not in sys.path:
        sys.path.insert(0, lib)
    # Plugin Reloader drops only this package's modules. The plugin's code lives in
    # mcp_for_qgis_host.desktop, so drop those too, or a reload would keep running the old code.
    for name in [n for n in sys.modules if n == "mcp_for_qgis_host.desktop" or
                 n.startswith("mcp_for_qgis_host.desktop.")]:  # fmt: skip
        del sys.modules[name]
    from mcp_for_qgis_host.desktop.plugin import McpForQgisPlugin

    return McpForQgisPlugin(iface)
