# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Mesh toolset: read values from mesh results and choose what a map of them shows."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from mcp_for_qgis_host.compat import enum_int
from mcp_for_qgis_host.layerkinds import (
    ensure_triangular_mesh,
    find_group,
    inside_mesh,
    set_static_datasets,
    step_at,
)
from mcp_for_qgis_host.refs import CrsRef, LayerRef
from mcp_for_qgis_host.toolsets.layers import resolve_layer
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool

#: Most point x time-step values one call returns.
MAX_VALUES = 20_000


@dataclass
class MeshValue:
    """A value at one time step (None where there is no value, with the reason)."""

    time_h: float
    value: float | list[float] | None
    reason: str | None = None


@dataclass
class MeshPointValues:
    """Values at one point."""

    x: float
    y: float
    values: list[MeshValue] = field(default_factory=list)


@dataclass
class MeshSample:
    """Values of one dataset group at points."""

    layer: str
    dataset: str
    location: str
    type: str
    crs: str
    points: list[MeshPointValues]


@dataclass
class MeshShown:
    """What a map of the mesh now draws."""

    layer: str
    scalar: str | None
    vector: str | None
    time_h: float | None
    minimum: float | None
    maximum: float | None


def _mesh(layer: LayerRef) -> Any:
    from mcp_for_qgis_host.describe import layer_kind

    lyr = resolve_layer(layer)
    if layer_kind(lyr) != "mesh":
        raise ToolError(f"'{lyr.name()}' is not a mesh layer.", code="invalid_arguments")
    return lyr


class MeshToolset(Toolset):
    """Values and display of mesh layers (hydraulic and ocean models, UGRID, GRIB)."""

    name = "mesh"
    description = (
        "Read values from mesh layers (flood depth, velocity, water level over time) at points "
        "and pick which quantity and time step a map shows."
    )

    @tool(read_only=True, idempotent=True)
    def sample(
        self,
        layer: LayerRef,
        dataset: str,
        points: list[list[float]],
        *,
        crs: CrsRef | None = None,
        time: float | str | None = None,
        all_times: bool = False,
    ) -> ToolResult[MeshSample]:
        """Values of a mesh dataset at points, at one time step or all of them.

        Vertex data are interpolated within the face; face data are the face's value. A point
        outside the mesh, or on a face that is dry/inactive at that time, gets no value and a
        reason. A time between two steps uses the earlier step (QGIS does not interpolate in
        time); the result says so. Vector datasets give [x, y] components.

        Args:
            layer: Mesh layer id or name.
            dataset: Dataset group name or index (layers.info lists them).
            points: [[x, y], ...] in crs.
            crs: CRS of the points (default: the layer's).
            time: Hours from the start, or an ISO date-time when the dataset has a reference
                time. Default: the first step.
            all_times: Every time step (a time series per point).
        """
        from qgis.core import (
            QgsCoordinateTransform,
            QgsMeshDatasetIndex,
            QgsPointXY,
            QgsProject,
        )

        lyr = _mesh(layer)
        if not points or any(len(p) != 2 for p in points):
            raise ToolError("points must be [[x, y], ...].", code="invalid_arguments")
        dp = lyr.dataProvider()
        g = find_group(lyr, dataset)
        md = dp.datasetGroupMetadata(g)
        steps = list(range(dp.datasetCount(g))) if all_times else [step_at(lyr, g, time)[0]]
        if len(points) * len(steps) > MAX_VALUES:
            raise ToolError(
                f"{len(points)} points x {len(steps)} steps is over {MAX_VALUES:,} values.",
                code="too_large",
                hint="Fewer points or one time.",
            )
        result: ToolResult[MeshSample] = ToolResult()
        if not all_times and time is not None:
            note = step_at(lyr, g, time)[2]
            if note:
                result.warn("time_step_used", note + ".", Severity.WARNING)
        if not lyr.crs().isValid():
            result.warn("no_crs", "The mesh has no CRS; points are taken as mesh coordinates.",
                        Severity.WARNING)  # fmt: skip
        xform = None
        if crs and lyr.crs().isValid():
            from mcp_for_qgis_host.toolsets.project import parse_crs

            src = parse_crs(crs)
            if src != lyr.crs():
                xform = QgsCoordinateTransform(src, lyr.crs(), QgsProject.instance())
        ensure_triangular_mesh(lyr)
        outside = inactive = 0
        out = []
        for x, y in points:
            pt = QgsPointXY(x, y)
            if xform is not None:
                pt = xform.transform(pt)
            inside = inside_mesh(lyr, pt)
            pv = MeshPointValues(x=x, y=y)
            for d in steps:
                idx = QgsMeshDatasetIndex(g, d)
                t = float(dp.datasetMetadata(idx).time())
                if not inside:
                    pv.values.append(MeshValue(t, None, "outside the mesh"))
                    outside += 1
                    continue
                v = lyr.datasetValue(idx, pt)
                if md.isScalar():
                    s = v.scalar()
                    value: float | list[float] | None = None if math.isnan(s) else round(s, 6)
                else:
                    value = None if math.isnan(v.x()) else [round(v.x(), 6), round(v.y(), 6)]
                if value is None:
                    inactive += 1
                    pv.values.append(MeshValue(t, None, "no value: face inactive (dry) or "
                                               "undefined at this time"))  # fmt: skip
                else:
                    pv.values.append(MeshValue(t, value))
            out.append(pv)
        if outside:
            result.warn("outside_mesh", f"{outside} value(s) are for points outside the mesh.",
                        Severity.WARNING)  # fmt: skip
        if inactive:
            result.warn("inactive_faces", f"{inactive} value(s) fall on faces that are inactive "
                        "(dry) at that time; they are not zero.", Severity.INFO)  # fmt: skip
        from mcp_for_qgis_host.layerkinds import MESH_LOCATIONS

        result.data = MeshSample(
            layer=lyr.name(), dataset=md.name(),
            location=MESH_LOCATIONS.get(enum_int(md.dataType()), "?"),
            type="scalar" if md.isScalar() else "vector",
            crs=lyr.crs().authid() if xform is None else str(crs), points=out,
        )  # fmt: skip
        return result

    @tool(destructive=False, idempotent=True)
    def show(
        self,
        layer: LayerRef,
        dataset: str,
        *,
        time: float | str | None = None,
        vector: str | None = None,
        minimum: float | None = None,
        maximum: float | None = None,
    ) -> ToolResult[MeshShown]:
        """Choose the quantity and time step a map of the mesh draws.

        By default QGIS draws the first dataset group (usually bed elevation) at the first time
        step. This fixes the step for maps (it turns off time animation for the layer) and
        stretches the colours over that step's range unless minimum/maximum are given.

        Args:
            layer: Mesh layer id or name.
            dataset: Scalar dataset to colour the mesh by (name or index).
            time: Hours from the start, or an ISO date-time. Default: the first step.
            vector: Vector dataset to draw as arrows (e.g. velocity), optional.
            minimum: Colour range minimum (default: the step's minimum).
            maximum: Colour range maximum (default: the step's maximum).
        """
        from qgis.core import QgsMeshDatasetIndex

        lyr = _mesh(layer)
        dp = lyr.dataProvider()
        result: ToolResult[MeshShown] = ToolResult()
        g = find_group(lyr, dataset)
        d, t, note = step_at(lyr, g, time)
        if note:
            result.warn("time_step_used", note + ".", Severity.WARNING)
        idx = QgsMeshDatasetIndex(g, d)
        meta = dp.datasetMetadata(idx)
        lo = minimum if minimum is not None else meta.minimum()
        hi = maximum if maximum is not None else meta.maximum()
        vg = vd = None
        vname = None
        if vector is not None:
            vg = find_group(lyr, vector)
            if dp.datasetGroupMetadata(vg).isScalar():
                raise ToolError(f"'{vector}' is a scalar dataset, not a vector.",
                                code="invalid_arguments")  # fmt: skip
            vname = dp.datasetGroupMetadata(vg).name()
            vd = step_at(lyr, vg, time)[0]
        settings = lyr.rendererSettings()
        settings.setActiveScalarDatasetGroup(g)
        scalar = settings.scalarSettings(g)
        scalar.setClassificationMinimumMaximum(lo, hi)
        settings.setScalarSettings(g, scalar)
        if vg is not None:
            settings.setActiveVectorDatasetGroup(vg)
        lyr.setRendererSettings(settings)
        scalar_name = dp.datasetGroupMetadata(g).name()
        set_static_datasets(lyr, d, vd)  # replaces the data provider: do not reuse dp
        lyr.temporalProperties().setIsActive(False)
        lyr.triggerRepaint()
        if hi <= lo:
            result.warn("flat_range", f"The step's values are all {lo:g}; the map will be one "
                        "colour.", Severity.INFO)  # fmt: skip
        from qgis.core import QgsProject

        QgsProject.instance().setDirty(True)
        result.data = MeshShown(layer=lyr.name(), scalar=scalar_name,
                                vector=vname, time_h=t, minimum=lo, maximum=hi)  # fmt: skip
        return result
