# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""References every tool reads the same way.

An extent is ``{"xmin", "ymin", "xmax", "ymax", "crs"?}``: the form every MCP for QGIS result
prints. Five tools each had their own reader with different checks (one accepted NaN, one a box with
xmax < xmin, Processing raised a KeyError on a missing key). They all read it here now.

The other references are text, and a tool says which kind a parameter is by its type:

==============  =======================================  ==================================
type            names                                    read with
==============  =======================================  ==================================
``LayerRef``    a project layer, by id or name           :func:`layer`
``CrsRef``      a CRS: authority id, WKT or PROJ string  :func:`crs`
``FieldRef``    a field of a layer, by name              ``attributes.canonical_fields``
``FileIn``      an existing file to read (absolute)      ``paths.existing_file``
``FileOut``     a file to write (absolute)               ``paths.writable_target``
==============  =======================================  ==================================

The types do not change what clients see (a string). They let one test check that every tool
answers a bad reference of a kind with the same error (``test_contract.py``).
"""

from __future__ import annotations

import difflib
import math
from typing import Annotated, Any

from mcp_for_qgis_protocol import Ref, ToolError

LayerRef = Annotated[str, Ref("layer")]
CrsRef = Annotated[str, Ref("crs")]
FieldRef = Annotated[str, Ref("field")]
FileIn = Annotated[str, Ref("file_in")]
FileOut = Annotated[str, Ref("file_out")]

#: The error code every tool gives for a bad reference of each kind.
REF_ERRORS = {
    "layer": ("not_found", "ambiguous_layer"),
    "crs": ("invalid_crs",),
    "field": ("not_found",),
    "file_in": ("invalid_arguments",),
    "file_out": ("invalid_arguments",),
}


def check(kind: str, value: Any) -> None:
    """Check one reference argument before its tool runs (the registry's reference checker).

    Layers and CRSs can be checked without knowing the tool; a field needs its layer and a
    file its allowed suffixes, so the tools check those themselves.

    Raises:
        ToolError: As :func:`layer` and :func:`crs`.
    """
    if kind == "layer":
        layer(value)
    elif kind == "crs":
        crs(value)
    elif kind in ("file_in", "file_out"):
        absolute_path(value)


def absolute_path(path: Any) -> None:
    """Refuse a file reference that is not an absolute path.

    A relative path would be read against the QGIS process's folder, which the caller does
    not know.

    Raises:
        ToolError: ``invalid_arguments``.
    """
    from pathlib import Path

    if not isinstance(path, str) or not Path(path).expanduser().is_absolute():
        raise ToolError(
            f"Paths must be absolute, got '{path}'.",
            code="invalid_arguments",
            hint="Pass a full path such as /data/result.gpkg.",
        )


def transform_box(rect: Any, src: Any, dest: Any, *, what: str = "extent") -> Any:
    """``rect`` in ``dest``; a null rectangle for one that has no place (an empty layer).

    Raises:
        ToolError: ``transform_failed`` when the box cannot be expressed in ``dest`` (it lies
            outside the area the CRS covers). QGIS raises QgsCsException there, which used to
            reach the caller as an internal error.
    """
    from qgis.core import QgsCoordinateTransform, QgsCsException, QgsProject, QgsRectangle

    corners = (rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
    if rect.isNull() or not all(map(math.isfinite, corners)):
        return QgsRectangle()
    if not src.isValid() or not dest.isValid() or src == dest:
        return rect
    try:
        out = QgsCoordinateTransform(src, dest, QgsProject.instance()).transformBoundingBox(rect)
    except QgsCsException as exc:
        raise ToolError(
            f"The {what} cannot be expressed in {dest.authid() or 'the target CRS'}: it lies "
            f"outside the area that CRS covers.",
            code="transform_failed",
            hint="Pass an extent inside the CRS's area, or use a CRS that covers the data "
            "(crs_suggest_projected).",
            details={"from": src.authid(), "to": dest.authid(), "qgis": str(exc)[:300]},
        ) from exc
    if not all(map(math.isfinite, (out.xMinimum(), out.yMinimum(), out.xMaximum(),
                                    out.yMaximum()))):  # fmt: skip
        return QgsRectangle()
    return out


def find_layer(ref: Any) -> Any:
    """The project layer ``ref`` names (id, exact name, else case-insensitive name), or None.

    Raises:
        ToolError: ``ambiguous_layer`` listing the ids when several layers have the name.
    """
    from qgis.core import QgsProject

    if not isinstance(ref, str) or not ref:
        return None
    project = QgsProject.instance()
    found = project.mapLayer(ref)
    if found is not None:
        return found
    candidates = project.mapLayersByName(ref) or [
        lyr for lyr in project.mapLayers().values() if lyr.name().lower() == ref.lower()
    ]
    if len(candidates) > 1:
        ids = [lyr.id() for lyr in candidates]
        raise ToolError(
            f"{len(candidates)} layers are named '{ref}'.",
            code="ambiguous_layer",
            hint=f"Use a layer id instead: {', '.join(ids)}",
            details={"ids": ids},
        )
    return candidates[0] if candidates else None


def layer(ref: Any) -> Any:
    """The project layer ``ref`` names.

    Raises:
        ToolError: ``not_found`` listing the layers (closest names first), or
            ``ambiguous_layer`` listing the ids.
    """
    from qgis.core import QgsProject

    found = find_layer(ref)
    if found is not None:
        return found
    names = sorted(lyr.name() for lyr in QgsProject.instance().mapLayers().values())
    close = difflib.get_close_matches(str(ref), names, n=3, cutoff=0.6)
    shown = ", ".join(names[:25]) + (" ..." if len(names) > 25 else "")
    hint = f"Layers in the project: {shown}" if names else "The project has no layers."
    if close:
        hint = f"Did you mean {', '.join(repr(c) for c in close)}? " + hint
    raise ToolError(
        f"No layer with id or name '{ref}'.",
        code="not_found",
        hint=hint,
        details={"layers": names[:100], "close": close},
    )


def crs(text: Any) -> Any:
    """A valid CRS from ``EPSG:32644``, a WKT string or a PROJ string.

    Raises:
        ToolError: ``invalid_crs`` if QGIS does not recognise it.
    """
    from qgis.core import QgsCoordinateReferenceSystem

    obj = QgsCoordinateReferenceSystem()
    if isinstance(text, str) and text.strip():
        obj = QgsCoordinateReferenceSystem(text)
        if not obj.isValid():
            obj = QgsCoordinateReferenceSystem.fromWkt(text)
        if not obj.isValid() and text.strip().startswith("+proj"):
            obj = QgsCoordinateReferenceSystem.fromProj(text)
    if not obj.isValid():
        raise ToolError(
            f"'{text}' is not a CRS QGIS recognises.",
            code="invalid_crs",
            hint="Use an authority id such as EPSG:4326 or EPSG:32644, or a WKT string.",
        )
    return obj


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
