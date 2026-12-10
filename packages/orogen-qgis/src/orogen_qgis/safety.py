# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Wire the change journal and the host policy into a tool registry (ADR-0026)."""

from __future__ import annotations

import logging
from typing import Any

from orogen_protocol import ToolRegistry
from orogen_qgis import journal, policy

log = logging.getLogger(__name__)


def install(registry: ToolRegistry) -> None:
    """Run every call through the journal; keep protected layers read-only."""
    from qgis.core import QgsProject

    registry.add_middleware(journal.middleware)
    project = QgsProject.instance()
    protect(list(project.mapLayers().values()))
    project.layersAdded.connect(protect)


def protect(layers: list[Any]) -> None:
    """Make protected vector layers read-only, so nothing can edit them."""
    rules = policy.current()
    if not rules.protected_layers:
        return
    for layer in layers:
        if hasattr(layer, "setReadOnly") and rules.is_protected(layer):
            layer.setReadOnly(True)
            log.info("layer %s is protected (read-only)", layer.name())


__all__ = ["install", "protect"]
