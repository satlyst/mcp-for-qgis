# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""New empty vector layers (memory or GeoPackage) to digitise into."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from mcp_for_qgis_protocol import ToolError

GeometryKind = Literal[
    "point", "multipoint", "line", "multiline", "polygon", "multipolygon", "none"
]  # fmt: skip
_WKB = {"point": "Point", "multipoint": "MultiPoint", "line": "LineString",
        "multiline": "MultiLineString", "polygon": "Polygon", "multipolygon": "MultiPolygon",
        "none": "NoGeometry"}  # fmt: skip


class FieldSpec(TypedDict, total=False):
    """A field of a new layer.

    Args:
        name: Field name.
        type: integer, integer64, double, string, date, datetime or boolean.
        length: Text length or number width (0: the format's default).
        precision: Decimals of a double (0: the format's default).
    """

    name: str
    type: str
    length: int
    precision: int


def create_layer(
    name: str,
    geometry: GeometryKind,
    *,
    crs: str,
    fields: list[FieldSpec] | None,
    path: str | None,
    z: bool,
    overwrite: bool,
) -> Any:
    """Create an empty vector layer (memory, or a new GeoPackage) and add it to the project."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFields,
        QgsMemoryProviderUtils,
        QgsProject,
        QgsVectorFileWriter,
        QgsVectorLayer,
        QgsWkbTypes,
    )

    from mcp_for_qgis_host.paths import writable_target
    from mcp_for_qgis_host.processing_params import refuse_if_open
    from mcp_for_qgis_host.toolsets.fields import _make_field
    from mcp_for_qgis_host.toolsets.project import parse_crs

    if not name or not name.strip():
        raise ToolError("The layer name is empty.", code="invalid_arguments")
    if geometry not in _WKB:
        raise ToolError(f"geometry must be one of {', '.join(_WKB)}.", code="invalid_arguments")
    wkb = getattr(QgsWkbTypes, _WKB[geometry])
    if z and geometry != "none":
        wkb = QgsWkbTypes.addZ(wkb)
    target_crs = parse_crs(crs) if geometry != "none" else QgsCoordinateReferenceSystem()
    qfields = QgsFields()
    seen: set[str] = set()
    for n, spec in enumerate(fields or []):
        fname = str(spec.get("name") or "").strip()
        if not fname:
            raise ToolError(f"Field {n} has no name.", code="invalid_arguments")
        if fname.lower() in seen or (path and fname.lower() == "fid"):
            raise ToolError(f"Field name '{fname}' is used twice (or is the GeoPackage key "
                            "'fid').", code="invalid_arguments")  # fmt: skip
        seen.add(fname.lower())
        qfields.append(_make_field(fname, str(spec.get("type") or "string"),
                                   int(spec.get("length") or 0),
                                   int(spec.get("precision") or 0)))  # fmt: skip
    memory = QgsMemoryProviderUtils.createMemoryLayer(name, qfields, wkb, target_crs)
    if path is None:
        layer = memory
    else:
        out = writable_target(path, suffixes=(".gpkg",), overwrite=overwrite, what="layer file")
        refuse_if_open(out, "path")  # replacing a file a layer reads leaves that layer broken
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "GPKG"
        options.layerName = name
        error, message, _file, _layer = QgsVectorFileWriter.writeAsVectorFormatV3(
            memory, str(out), QgsProject.instance().transformContext(), options
        )
        if error != QgsVectorFileWriter.NoError:
            raise ToolError(f"Could not create {out}: {message}", code="write_failed")
        layer = QgsVectorLayer(f"{out}|layername={name}", name, "ogr")
        if not layer.isValid():
            raise ToolError(f"Created {out} but could not open it.", code="open_failed")
    QgsProject.instance().addMapLayer(layer)
    QgsProject.instance().setDirty(True)
    return layer


__all__ = ["FieldSpec", "GeometryKind", "create_layer"]
