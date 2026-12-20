# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Describe QGIS objects (CRS, layers, project) as plain data, with units and warnings.

Every description states units explicitly. The stress benchmark found that missing units
(degrees vs metres, feet vs metres, scaled rasters) caused most silently wrong results.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from mcp_for_qgis_host.layerkinds import MeshInfo, PointCloudInfo, VirtualInfo
from mcp_for_qgis_protocol import Severity, ToolResult

# Keys whose values are secrets (SAS tokens, API keys, passwords), in query strings and in
# QGIS/libpq ``key=value`` URIs. Values may be quoted: ``password='s3cr et'`` (with ``\'``
# escapes) was shown in clear before.
_SECRET_KEYS = re.compile(
    r"(?i)((?<=[?&])key|\b(?:sig|signature|token|access_token|api_key|apikey|password|passwd|pwd"
    r"|secret|x-amz-signature|x-amz-credential|x-amz-security-token))"
    r"=('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[^&\s'\"|]+)"
)


def redact(uri: str) -> str:
    """Hide secrets in a data source URI before it is shown to an agent or logged.

    An ``authcfg`` id is not a secret (it names an encrypted entry in the QGIS auth database),
    and ``key=`` is redacted only in query strings: in a QGIS database URI it names the key
    column.
    """
    return _SECRET_KEYS.sub(lambda m: f"{m.group(1)}=REDACTED", uri)


@dataclass
class CrsInfo:
    """A coordinate reference system.

    Args:
        authid: Authority id such as ``EPSG:32644``; empty if the CRS has none.
        name: Human-readable name.
        valid: False if the layer or project has no usable CRS.
        is_geographic: True for latitude/longitude CRSs (units are degrees).
        units: Horizontal map units (``meters``, ``degrees``, ``feet``, ...).
        kind: CRS type (``projected``, ``geographic2d``, ``compound``, ...), when QGIS reports it.
    """

    authid: str
    name: str
    valid: bool
    is_geographic: bool
    units: str
    kind: str | None = None


def crs_info(crs: Any) -> CrsInfo:
    """Describe a ``QgsCoordinateReferenceSystem``."""
    from qgis.core import QgsUnitTypes

    if crs is None or not crs.isValid():
        return CrsInfo("", "", valid=False, is_geographic=False, units="unknown")
    kind = None
    crs_type = getattr(crs, "type", None)
    if callable(crs_type):
        try:
            kind = str(crs_type().name).lower()
        except (AttributeError, TypeError, ValueError):
            kind = None
    return CrsInfo(
        authid=crs.authid() or "",
        name=crs.description() or crs.userFriendlyIdentifier(),
        valid=True,
        is_geographic=bool(crs.isGeographic()),
        units=QgsUnitTypes.toString(crs.mapUnits()),
        kind=kind,
    )


def crs_warnings(result: ToolResult[Any], info: CrsInfo, subject: str) -> None:
    """Attach CRS-related warnings for ``subject`` (e.g. ``"layer 'dem'"``) to ``result``."""
    if not info.valid:
        result.warn(
            "missing_crs",
            f"{subject} has no valid CRS. Coordinates cannot be placed on Earth and "
            "reprojection, distances and areas will be wrong. Set the CRS if you know it.",
            Severity.CRITICAL,
        )
    elif info.is_geographic:
        result.warn(
            "geographic_crs",
            f"{subject} uses a geographic CRS ({info.authid}); units are degrees. Distances, "
            "areas, buffers and slope computed in this CRS are in degrees and usually wrong. "
            "Reproject to a projected CRS in metres (e.g. the local UTM zone) for metric work.",
            Severity.INFO,
            crs=info.authid,
        )
    elif info.units not in ("meters", "metres", "kilometers"):
        result.warn(
            "non_metric_units",
            f"{subject} uses {info.units} as map units ({info.authid}). Convert distances "
            "and areas explicitly; do not assume metres.",
            Severity.WARNING,
            crs=info.authid,
            units=info.units,
        )


@dataclass
class Extent:
    """A bounding box in the CRS given by ``crs``."""

    xmin: float
    ymin: float
    xmax: float
    ymax: float
    crs: str


def extent_of(rect: Any, crs: Any) -> Extent | None:
    """Describe a ``QgsRectangle`` (``None`` if empty)."""
    if rect is None or rect.isNull():
        return None
    return Extent(rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum(), crs.authid())


@dataclass
class FieldInfo:
    """An attribute field."""

    name: str
    type: str
    length: int = 0
    precision: int = 0


@dataclass
class BandInfo:
    """One raster band.

    Args:
        index: 1-based band number.
        data_type: Pixel type (``Float32``, ``UInt16``, ...).
        nodata: No-data value, or ``None``.
        scale: GDAL scale factor; values are ``raw * scale + offset``.
        offset: GDAL offset.
        description: Band description from the file.
    """

    index: int
    data_type: str
    nodata: float | None
    scale: float
    offset: float
    description: str = ""


@dataclass
class LayerInfo:
    """A layer's identity, CRS, extent and type-specific facts."""

    id: str
    name: str
    kind: str
    provider: str
    source: str
    crs: CrsInfo
    extent: Extent | None
    geometry_type: str | None = None
    feature_count: int | None = None
    fields: list[FieldInfo] = field(default_factory=list)
    width: int | None = None
    height: int | None = None
    pixel_size_x: float | None = None
    pixel_size_y: float | None = None
    bands: list[BandInfo] = field(default_factory=list)
    mesh: MeshInfo | None = None
    point_cloud: PointCloudInfo | None = None
    virtual: VirtualInfo | None = None


def layer_kind(layer: Any) -> str:
    """Return ``vector``, ``raster``, ``mesh``, ``point_cloud``, ``vector_tile`` or ``other``."""
    from qgis.core import Qgis

    # Qgis.LayerType (QGIS >= 3.30) survives into QGIS 4; QgsMapLayerType is deprecated.
    mapping = {
        Qgis.LayerType.Vector: "vector",
        Qgis.LayerType.Raster: "raster",
        Qgis.LayerType.Mesh: "mesh",
        Qgis.LayerType.PointCloud: "point_cloud",
        Qgis.LayerType.VectorTile: "vector_tile",
    }
    return mapping.get(layer.type(), "other")


def describe_layer(layer: Any) -> ToolResult[LayerInfo]:
    """Describe a layer and attach the warnings an analyst should see before using it."""
    kind = layer_kind(layer)
    crs = crs_info(layer.crs())
    info = LayerInfo(
        id=layer.id(),
        name=layer.name(),
        kind=kind,
        provider=layer.providerType() or "",
        source=redact(layer.source()),
        crs=crs,
        extent=extent_of(layer.extent(), layer.crs()),
    )
    result: ToolResult[LayerInfo] = ToolResult(data=info)
    if kind == "vector" and not layer.isSpatial():
        info.kind = "table"  # attributes only: no CRS to worry about
        _describe_vector(layer, info, result)
        if info.provider == "virtual":
            from mcp_for_qgis_host.layerkinds import describe_virtual

            info.virtual = describe_virtual(layer)
        return result
    crs_warnings(result, crs, f"Layer '{layer.name()}'")
    if kind == "vector":
        _describe_vector(layer, info, result)
        if info.provider == "virtual":
            from mcp_for_qgis_host.layerkinds import describe_virtual

            info.virtual = describe_virtual(layer)
    elif kind == "raster":
        _describe_raster(layer, info, result)
    elif kind == "mesh":
        from mcp_for_qgis_host.layerkinds import describe_mesh

        info.mesh = describe_mesh(layer, result)
    elif kind == "point_cloud":
        from mcp_for_qgis_host.layerkinds import describe_point_cloud

        info.point_cloud = describe_point_cloud(layer, result)
    return result


def _describe_vector(layer: Any, info: LayerInfo, result: ToolResult[LayerInfo]) -> None:
    from qgis.core import QgsWkbTypes

    info.geometry_type = QgsWkbTypes.displayString(layer.wkbType())
    count = int(layer.featureCount())
    info.feature_count = count if count >= 0 else None
    info.fields = [
        FieldInfo(f.name(), f.typeName(), int(f.length()), int(f.precision()))
        for f in layer.fields()
    ]
    if count < 0:
        result.warn(
            "unknown_feature_count",
            f"The provider cannot report how many features '{layer.name()}' has (common for "
            "web services). Do not assume a page of results is the whole layer.",
        )
    elif count == 0:
        result.warn("empty_layer", f"Layer '{layer.name()}' has no features.", Severity.WARNING)


def _describe_raster(layer: Any, info: LayerInfo, result: ToolResult[LayerInfo]) -> None:
    from qgis.core import Qgis

    provider = layer.dataProvider()
    info.width = int(layer.width())
    info.height = int(layer.height())
    if info.width and info.height:
        info.pixel_size_x = layer.rasterUnitsPerPixelX()
        info.pixel_size_y = layer.rasterUnitsPerPixelY()
    scaled: list[int] = []
    for band in range(1, layer.bandCount() + 1):
        nodata = provider.sourceNoDataValue(band) if provider.sourceHasNoDataValue(band) else None
        scale = float(provider.bandScale(band))
        offset = float(provider.bandOffset(band))
        dtype = provider.dataType(band)
        type_name = getattr(dtype, "name", None) or Qgis.DataType(dtype).name
        info.bands.append(
            BandInfo(band, str(type_name), nodata, scale, offset, layer.bandName(band) or "")
        )
        if scale != 1.0 or offset != 0.0:
            scaled.append(band)
    if scaled:
        result.warn(
            "scaled_raster",
            f"Bands {scaled} of '{layer.name()}' carry a scale/offset (value = raw * scale + "
            "offset). Some tools apply it on read and others do not. Check which one you use "
            "and never apply the scale twice.",
            Severity.WARNING,
            bands=scaled,
        )
    if all(b.nodata is None for b in info.bands):
        result.warn(
            "no_nodata",
            f"'{layer.name()}' declares no no-data value. Fill values (0, -9999, ...) will be "
            "treated as real data in statistics.",
            Severity.INFO,
        )
