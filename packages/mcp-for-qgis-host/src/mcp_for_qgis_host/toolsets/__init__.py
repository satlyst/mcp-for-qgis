# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Built-in toolsets implemented on PyQGIS."""

from __future__ import annotations

from mcp_for_qgis_host.toolsets.changes import ChangesToolset
from mcp_for_qgis_host.toolsets.crs import CrsToolset
from mcp_for_qgis_host.toolsets.db import DatabaseToolset
from mcp_for_qgis_host.toolsets.editing import EditsToolset, FeaturesToolset
from mcp_for_qgis_host.toolsets.expressions import ExpressionsToolset
from mcp_for_qgis_host.toolsets.fields import FieldsToolset
from mcp_for_qgis_host.toolsets.layers import LayersToolset
from mcp_for_qgis_host.toolsets.layout import LayoutToolset
from mcp_for_qgis_host.toolsets.maps import MapToolset
from mcp_for_qgis_host.toolsets.mesh import MeshToolset
from mcp_for_qgis_host.toolsets.models import ModelsToolset
from mcp_for_qgis_host.toolsets.processing import ProcessingToolset
from mcp_for_qgis_host.toolsets.project import ProjectToolset
from mcp_for_qgis_host.toolsets.raster import RasterToolset
from mcp_for_qgis_host.toolsets.stac import StacToolset
from mcp_for_qgis_host.toolsets.style import StyleToolset
from mcp_for_qgis_host.toolsets.system import SystemToolset
from mcp_for_qgis_host.toolsets.views import BookmarksToolset, ThemesToolset
from mcp_for_qgis_host.toolsets.web import WebToolset
from mcp_for_qgis_protocol import Toolset


def default_toolsets() -> list[Toolset]:
    """Instantiate every built-in toolset."""
    return [
        ProjectToolset(),
        LayersToolset(),
        ProcessingToolset(),
        ModelsToolset(),
        MapToolset(),
        RasterToolset(),
        CrsToolset(),
        SystemToolset(),
        StyleToolset(),
        LayoutToolset(),
        DatabaseToolset(),
        WebToolset(),
        StacToolset(),
        MeshToolset(),
        ExpressionsToolset(),
        FieldsToolset(),
        FeaturesToolset(),
        EditsToolset(),
        ChangesToolset(),
        BookmarksToolset(),
        ThemesToolset(),
    ]


__all__ = [
    "BookmarksToolset",
    "ChangesToolset",
    "CrsToolset",
    "DatabaseToolset",
    "EditsToolset",
    "ExpressionsToolset",
    "FeaturesToolset",
    "FieldsToolset",
    "LayersToolset",
    "LayoutToolset",
    "MapToolset",
    "MeshToolset",
    "ModelsToolset",
    "ProcessingToolset",
    "ProjectToolset",
    "RasterToolset",
    "StacToolset",
    "StyleToolset",
    "SystemToolset",
    "ThemesToolset",
    "WebToolset",
    "default_toolsets",
]
