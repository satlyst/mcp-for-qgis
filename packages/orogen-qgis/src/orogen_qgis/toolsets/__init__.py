# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Built-in toolsets implemented on PyQGIS."""

from __future__ import annotations

from orogen_protocol import Toolset
from orogen_qgis.toolsets.changes import ChangesToolset
from orogen_qgis.toolsets.crs import CrsToolset
from orogen_qgis.toolsets.db import DatabaseToolset
from orogen_qgis.toolsets.editing import EditsToolset, FeaturesToolset
from orogen_qgis.toolsets.expressions import ExpressionsToolset
from orogen_qgis.toolsets.fields import FieldsToolset
from orogen_qgis.toolsets.layers import LayersToolset
from orogen_qgis.toolsets.layout import LayoutToolset
from orogen_qgis.toolsets.maps import MapToolset
from orogen_qgis.toolsets.mesh import MeshToolset
from orogen_qgis.toolsets.models import ModelsToolset
from orogen_qgis.toolsets.processing import ProcessingToolset
from orogen_qgis.toolsets.project import ProjectToolset
from orogen_qgis.toolsets.raster import RasterToolset
from orogen_qgis.toolsets.stac import StacToolset
from orogen_qgis.toolsets.style import StyleToolset
from orogen_qgis.toolsets.system import SystemToolset
from orogen_qgis.toolsets.views import BookmarksToolset, ThemesToolset
from orogen_qgis.toolsets.web import WebToolset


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
