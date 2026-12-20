# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Wire the change journal and the host policy into a tool registry (ADR-0026)."""

from __future__ import annotations

import logging
from typing import Any

from mcp_for_qgis_host import journal, policy, refs
from mcp_for_qgis_protocol import ToolRegistry

log = logging.getLogger(__name__)


def install(registry: ToolRegistry, *, lock_layers: bool = True) -> None:
    """Run every call through the journal; keep protected layers read-only.

    QGIS Desktop passes ``lock_layers=False``: a read-only layer would stop the *user* from
    editing too. The editing tools and the journal refuse protected layers on every call.
    """
    from qgis.core import QgsProject

    registry.add_middleware(journal.middleware)
    registry.add_middleware(_note_protected)
    registry.set_ref_checker(refs.check)
    if not lock_layers:
        return
    project = QgsProject.instance()
    protect(list(project.mapLayers().values()))
    project.layersAdded.connect(protect)


def _note_protected(spec: Any, arguments: dict[str, Any], call: Any) -> Any:
    """Before each call, learn which layers are protected: the call may rename one."""
    from qgis.core import QgsProject

    policy.current().note_protected(QgsProject.instance())
    return call()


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
