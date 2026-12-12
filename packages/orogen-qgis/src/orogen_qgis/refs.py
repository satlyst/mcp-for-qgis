# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""References every tool reads the same way.

An extent is ``{"xmin", "ymin", "xmax", "ymax", "crs"?}``: the form every Orogen result prints.
Five tools each had their own reader with different checks (one accepted NaN, one a box with
xmax < xmin, Processing raised a KeyError on a missing key). They all read it here now.
"""

from __future__ import annotations

import math
from typing import Any

from orogen_protocol import ToolError

EXTENT_KEYS = ("xmin", "ymin", "xmax", "ymax")
EXTENT_HINT = (
    'An extent is {"xmin": .., "ymin": .., "xmax": .., "ymax": .., "crs": "EPSG:.."} '
    "(crs optional), as results print it."
)


def read_box(extent: Any, *, what: str = "extent") -> tuple[float, float, float, float, str | None]:
    """Check an extent object: ``(xmin, ymin, xmax, ymax, crs text or None)``.

    Raises:
        ToolError: ``invalid_arguments`` for a missing or non-numeric key, a value that is not
            finite, an unknown key, or a box whose minimum is above its maximum.
    """
    if not isinstance(extent, dict):
        raise ToolError(f"{what} must be an object.", code="invalid_arguments", hint=EXTENT_HINT)
    unknown = sorted(set(extent) - {*EXTENT_KEYS, "crs"})
    if unknown:
        raise ToolError(
            f"{what} has unknown key(s) {unknown}.", code="invalid_arguments", hint=EXTENT_HINT
        )
    try:
        xmin, ymin, xmax, ymax = (float(extent[k]) for k in EXTENT_KEYS)
    except (KeyError, TypeError, ValueError) as exc:
        raise ToolError(
            f"{what} needs numeric xmin, ymin, xmax and ymax.",
            code="invalid_arguments",
            hint=EXTENT_HINT,
        ) from exc
    if not all(map(math.isfinite, (xmin, ymin, xmax, ymax))):
        raise ToolError(f"{what} has a value that is not a finite number.",
                        code="invalid_arguments")  # fmt: skip
    if xmin > xmax or ymin > ymax:
        raise ToolError(
            f"{what} has its minimum above its maximum (x {xmin:g} to {xmax:g}, y {ymin:g} to "
            f"{ymax:g}).",
            code="invalid_arguments",
            hint="xmin <= xmax and ymin <= ymax; for longitude/latitude, x is longitude.",
        )
    crs = extent.get("crs")
    return xmin, ymin, xmax, ymax, (str(crs) if crs else None)


def read_rectangle(extent: Any, *, what: str = "extent") -> tuple[Any, str | None]:
    """An extent object as a ``QgsRectangle`` and its CRS text (``None`` if not given)."""
    from qgis.core import QgsRectangle

    xmin, ymin, xmax, ymax, crs = read_box(extent, what=what)
    return QgsRectangle(xmin, ymin, xmax, ymax), crs


__all__ = ["EXTENT_HINT", "EXTENT_KEYS", "read_box", "read_rectangle"]
