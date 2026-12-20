# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The tool registry served from QGIS Desktop."""

from __future__ import annotations

from mcp_for_qgis_host import journal, safety
from mcp_for_qgis_host.desktop.ask import AskToolset
from mcp_for_qgis_host.desktop.live import (
    CanvasToolset,
    LiveState,
    SelectionToolset,
    WorkspaceToolset,
)
from mcp_for_qgis_host.toolsets import default_toolsets
from mcp_for_qgis_host.toolsets.python import PythonToolset
from mcp_for_qgis_protocol.registry import ToolRegistry

#: Toolsets that change only what the user sees: no project snapshot for them.
LIVE_TOOLSETS = frozenset({"workspace", "canvas", "selection", "ask"})


def build_registry(state: LiveState, *, python: bool = False) -> ToolRegistry:
    """Every headless toolset plus the live ones.

    Args:
        state: Shared live state (interface, message log, highlights).
        python: Offer python_execute (the plugin setting; each call also needs the server's
            policy to allow it).
    """
    registry = ToolRegistry()
    for toolset in default_toolsets():
        registry.register(toolset)
    if python:
        registry.register(PythonToolset())
    registry.register(WorkspaceToolset(state))
    registry.register(CanvasToolset(state))
    registry.register(SelectionToolset(state))
    registry.register(AskToolset(state))
    safety.install(registry, lock_layers=False)
    journal.JOURNAL.skip_toolsets |= LIVE_TOOLSETS
    return registry


__all__ = ["LIVE_TOOLSETS", "build_registry"]
