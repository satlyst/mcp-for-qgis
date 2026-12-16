# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Small shims for differences between QGIS 3 (Qt 5) and QGIS 4 (Qt 6).

Qt 6 / PyQt6 only accept scoped enum names (``Qt.AspectRatioMode.KeepAspectRatio``); Qt 5 also
accepts the short form. QGIS 4 moved several flags into ``Qgis`` enums.
"""

from __future__ import annotations

from typing import Any


def enum(owner: Any, scope: str, name: str) -> Any:
    """``owner.scope.name`` if it exists (Qt 6 style), else ``owner.name``."""
    scoped = getattr(owner, scope, None)
    if scoped is not None and hasattr(scoped, name):
        return getattr(scoped, name)
    return getattr(owner, name)


def enum_int(value: Any) -> int:
    """An enum or flag as a number: PyQt6 enums do not convert with ``int()``."""
    return int(getattr(value, "value", value))


def geometry_equals(a: Any, b: Any) -> bool:
    """Whether two geometries have the same type and the same vertices in the same order.

    ``QgsGeometry.equals`` until QGIS 4.2, which deprecates it for ``isExactlyEqual``.
    """
    exact = getattr(a, "isExactlyEqual", None)
    return bool(exact(b) if exact is not None else a.equals(b))


def no_geometry_flag() -> Any:
    """The feature-request flag that skips geometries."""
    from qgis.core import Qgis, QgsFeatureRequest

    flags = getattr(Qgis, "FeatureRequestFlag", None)
    if flags is not None and hasattr(flags, "NoGeometry"):
        return flags.NoGeometry
    return enum(QgsFeatureRequest, "Flag", "NoGeometry")
