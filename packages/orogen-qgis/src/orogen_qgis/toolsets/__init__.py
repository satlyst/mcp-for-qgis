# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Built-in toolsets implemented on PyQGIS."""

from __future__ import annotations

from orogen_protocol import Toolset
from orogen_qgis.toolsets.crs import CrsToolset
from orogen_qgis.toolsets.layers import LayersToolset
from orogen_qgis.toolsets.maps import MapToolset
from orogen_qgis.toolsets.processing import ProcessingToolset
from orogen_qgis.toolsets.project import ProjectToolset
from orogen_qgis.toolsets.raster import RasterToolset


def default_toolsets() -> list[Toolset]:
    """Instantiate every built-in toolset."""
    return [
        ProjectToolset(),
        LayersToolset(),
        ProcessingToolset(),
        MapToolset(),
        RasterToolset(),
        CrsToolset(),
    ]


__all__ = [
    "CrsToolset",
    "LayersToolset",
    "MapToolset",
    "ProcessingToolset",
    "ProjectToolset",
    "RasterToolset",
    "default_toolsets",
]
