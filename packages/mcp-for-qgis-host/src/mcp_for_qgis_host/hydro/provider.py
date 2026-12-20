# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""The ``mcp_for_qgis`` QGIS Processing provider: hydrology algorithms (ADR-0018).

Every algorithm returns a ``REPORT`` output: JSON with warnings and the numbers a hydrologist
needs to judge the result. ``processing.run`` turns those warnings into MCP for QGIS warnings.
"""

from __future__ import annotations

from typing import Any, ClassVar

import numpy as np
from qgis.core import (
    Qgis,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingOutputString,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterString,
    QgsProcessingProvider,
)

from mcp_for_qgis_host.hydro import flow, network
from mcp_for_qgis_host.hydro import qgis_io as io
from mcp_for_qgis_host.hydro.analysis import (
    CONDITIONED_KEY,
    D8_KEY,
    Model,
    Outlet,
    Report,
    condition_report,
    contamination_check,
    flow_from_dem,
    load_d8,
    load_dem,
    morphometry,
    perimeter_note,
    r,
    resolve_outlets,
    same_grid,
)
from mcp_for_qgis_host.hydro.flow import Cancelled, Monitor
from mcp_for_qgis_host.hydro.grid import Array, Grid, read_raster, write_raster
from mcp_for_qgis_protocol import ToolError

PROVIDER_ID = "mcp_for_qgis"
CONDITION_METHODS = ["breach", "fill", "none"]
ACC_METHODS = ["d8", "dinf", "mfd"]
ENCODINGS = ["esri", "grass", "taudem"]
SNAP_MODES = ["max_area", "nearest_stream", "expected_area"]
D8_LENGTH_NOTE = (
    "length_m follows D8 cell-to-cell steps (45° zig-zags), typically ~5 % longer than the "
    "channel. length_smoothed_m removes the stair-steps (Douglas-Peucker, one-cell tolerance) "
    "and is used for slope, sinuosity and Kirpich; compare with a mapped river where one exists."
)

# ------------------------------------------------------------------------------ base class


class HydroAlgorithm(QgsProcessingAlgorithm):  # type: ignore[misc]
    """Shared parameters, error handling and the ``REPORT`` output."""

    ID: ClassVar[str] = ""
    NAME: ClassVar[str] = ""
    HELP: ClassVar[str] = ""
    TAGS: ClassVar[str] = ""

    def name(self) -> str:
        return self.ID

    def displayName(self) -> str:  # noqa: N802 - QGIS API
        return self.NAME

    def group(self) -> str:
        return "Hydrology"

    def groupId(self) -> str:  # noqa: N802
        return "hydrology"

    def shortHelpString(self) -> str:  # noqa: N802
        return self.HELP

    def tags(self) -> list[str]:
        return [t.strip() for t in self.TAGS.split(",") if t.strip()]

    def createInstance(self) -> HydroAlgorithm:  # noqa: N802
        return type(self)()

    def initAlgorithm(self, config: Any = None) -> None:  # noqa: N802
        self.define()
        self.addOutput(QgsProcessingOutputString("REPORT", "Report (JSON: warnings and numbers)"))

    def define(self) -> None:
        raise NotImplementedError

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        raise NotImplementedError

    def processAlgorithm(self, parameters: Any, context: Any, feedback: Any) -> dict[str, Any]:  # noqa: N802
        rep = Report()
        mon = Monitor(feedback.setProgress, feedback.isCanceled)
        try:
            outputs = self.compute(dict(parameters), context, feedback, rep, mon)
        except ToolError as exc:
            raise QgsProcessingException(
                exc.message + (f" Hint: {exc.hint}" if exc.hint else "")
            ) from exc
        except Cancelled as exc:
            raise QgsProcessingException("Cancelled.") from exc
        for w in rep.warnings:
            feedback.pushWarning(f"{w['code']}: {w['message']}")
        outputs["REPORT"] = rep.json()
        return outputs

    # ------------------------------------------------------------------- parameter helpers

    def p_raster(self, name: str, desc: str, *, optional: bool = False) -> None:
        self.addParameter(QgsProcessingParameterRasterLayer(name, desc, optional=optional))

    def p_enum(self, name: str, desc: str, options: list[str], default: int = 0) -> None:
        self.addParameter(
            QgsProcessingParameterEnum(name, desc, options=options, defaultValue=default)
        )

    def p_number(
        self,
        name: str,
        desc: str,
        default: float,
        *,
        minimum: float | None = 0.0,
        optional: bool = False,
    ) -> None:
        param = QgsProcessingParameterNumber(
            name,
            desc,
            Qgis.ProcessingNumberParameterType.Double,
            defaultValue=default,
            optional=optional,
        )
        if minimum is not None:
            param.setMinimum(minimum)
        self.addParameter(param)

    def p_points(self, name: str, desc: str, *, optional: bool = False) -> None:
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                name, desc, [Qgis.ProcessingSourceType.VectorPoint], optional=optional
            )
        )

    def p_field(self, name: str, desc: str, parent: str, *, numeric: bool = False) -> None:
        kind = (
            Qgis.ProcessingFieldParameterDataType.Numeric
            if numeric
            else Qgis.ProcessingFieldParameterDataType.Any
        )
        self.addParameter(
            QgsProcessingParameterField(name, desc, None, parent, kind, optional=True)
        )

    def p_raster_out(self, name: str, desc: str, *, optional: bool = False) -> None:
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                name, desc, optional=optional, createByDefault=not optional
            )
        )

    def p_sink(self, name: str, desc: str, kind: str, *, optional: bool = False) -> None:
        types = {
            "point": Qgis.ProcessingSourceType.VectorPoint,
            "line": Qgis.ProcessingSourceType.VectorLine,
            "polygon": Qgis.ProcessingSourceType.VectorPolygon,
            "table": Qgis.ProcessingSourceType.Vector,
        }
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                name, desc, types[kind], optional=optional, createByDefault=not optional
            )
        )

    def d8_inputs(self) -> None:
        self.p_raster("DIRECTION", "D8 flow directions (from mcp_for_qgis:hydro_flow)")
        self.p_enum("D8_ENCODING", "Direction encoding", ENCODINGS)

    def outlet_inputs(self, *, radius: float = 0.0) -> None:
        self.p_points("OUTLETS", "Outlet points")
        self.p_field("ID_FIELD", "Outlet id field (default: feature id)", "OUTLETS")
        self.p_number(
            "SNAP_RADIUS", "Snap outlets within this distance (m; 0 = no snapping)", radius
        )
        self.p_enum("SNAP_MODE", "Snap mode", SNAP_MODES)
        self.p_field(
            "EXPECTED_AREA_FIELD",
            "Known drainage area field (km², expected_area mode)",
            "OUTLETS",
            numeric=True,
        )

    def enum(self, p: dict[str, Any], name: str, options: list[str], ctx: Any) -> str:
        return options[self.parameterAsEnum(p, name, ctx)]

    def num(self, p: dict[str, Any], name: str, ctx: Any) -> float:
        return float(self.parameterAsDouble(p, name, ctx))

    def text(self, p: dict[str, Any], name: str, ctx: Any) -> str | None:
        value = self.parameterAsString(p, name, ctx)
        return str(value) if value else None

    def model(self, p: dict[str, Any], ctx: Any) -> tuple[Model, Any]:
        path, crs = io.raster_source(self, p, "DIRECTION", ctx)
        return load_d8(path, self.enum(p, "D8_ENCODING", ENCODINGS, ctx)), crs

    def dem_on(self, p: dict[str, Any], ctx: Any, grid: Grid, name: str = "DEM") -> Array:
        path, _ = io.raster_source(self, p, name, ctx)
        z, valid, g = load_dem(path)
        same_grid(g, grid, "DEM")
        return np.where(valid, z, np.nan)

    def outlets(
        self, p: dict[str, Any], ctx: Any, model: Model, crs: Any, rep: Report, *, stream_km2: float
    ) -> list[Outlet]:
        points = io.outlet_points(
            self,
            p,
            ctx,
            crs,
            id_field=self.text(p, "ID_FIELD", ctx),
            expected_field=self.text(p, "EXPECTED_AREA_FIELD", ctx),
        )
        return resolve_outlets(
            model,
            points,
            radius_m=self.num(p, "SNAP_RADIUS", ctx),
            mode=self.enum(p, "SNAP_MODE", SNAP_MODES, ctx),
            stream_km2=stream_km2,
            report=rep,
        )

    def sink(
        self, p: dict[str, Any], name: str, ctx: Any, flds: Any, kind: str, *, crs: Any
    ) -> tuple[Any, str | None]:
        """The feature sink of an output, or ``(None, None)`` if it was not requested."""
        if p.get(name) in (None, ""):
            return None, None
        sink, dest = self.parameterAsSink(p, name, ctx, flds, io.wkb(kind), crs)
        if sink is None:
            raise QgsProcessingException(self.invalidSinkError(p, name))
        return sink, dest


# ------------------------------------------------------------------------ run context


class Run:
    """What the output writers need from one algorithm run."""

    def __init__(self, alg: HydroAlgorithm, p: dict[str, Any], ctx: Any, crs: Any, rep: Report):
        self.alg, self.p, self.ctx, self.crs, self.rep = alg, p, ctx, crs, rep

    def sink(self, name: str, flds: Any, kind: str) -> tuple[Any, str | None]:
        """The feature sink of an output, or ``(None, None)`` if it was not requested."""
        return self.alg.sink(self.p, name, self.ctx, flds, kind, crs=self.crs)


# ------------------------------------------------------------------------ catchment helper


class Catchments:
    """Exclusive labels, the outlet tree and full upstream masks for a set of outlets."""

    def __init__(self, model: Model, outlets: list[Outlet]) -> None:
        self.model = model
        self.outlets = outlets
        self.labels = network.label_catchments(model.fd, model.topo, [o.cell for o in outlets])
        self.down = network.outlet_tree(model.fd, self.labels, [o.cell for o in outlets])

    def upstream(self, i: int) -> list[int]:
        """Positions of outlet ``i`` and every outlet upstream of it."""
        out = [i]
        for j in range(len(self.outlets)):
            k = self.down[j]
            while k >= 0 and k != i:
                k = self.down[k]
            if k == i and j != i:
                out.append(j)
        return out

    def mask(self, i: int) -> Array:
        return np.isin(self.labels, [j + 1 for j in self.upstream(i)])

    def polygons(self, nesting: str) -> dict[int, Any]:
        from qgis.core import QgsGeometry

        parts = io.polygons_by_label(self.labels, self.model.grid)
        if nesting == "exclusive":
            return {i: parts[i + 1] for i in range(len(self.outlets)) if i + 1 in parts}
        out: dict[int, Any] = {}
        for i in range(len(self.outlets)):
            geoms = [parts[j + 1] for j in self.upstream(i) if j + 1 in parts]
            out[i] = QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else geoms[0]
        return out


def _write_d8(path: str, fd: flow.FlowDirections, grid: Grid) -> None:
    write_raster(
        path,
        fd.codes("esri").reshape(grid.rows, grid.cols),
        fd.valid,
        grid,
        dtype="uint8",
        metadata={
            D8_KEY: "esri",
            "MCP_FOR_QGIS_D8_CODES": "1 E, 2 SE, 4 S, 8 SW, 16 W, 32 NW, 64 N, 128 NE, 0 none",
        },
        description="D8 flow direction (ESRI codes)",
    )


def _write_values(
    path: str,
    values: Array,
    grid: Grid,
    valid: Array,
    *,
    units: str,
    desc: str,
    dtype: str = "float32",
) -> None:
    write_raster(
        path,
        values.reshape(grid.rows, grid.cols),
        valid.reshape(grid.rows, grid.cols),
        grid,
        dtype=dtype,
        metadata={"MCP_FOR_QGIS_UNITS": units},
        description=desc,
    )


# ------------------------------------------------------------------------------ algorithms


class ConditionDem(HydroAlgorithm):
    ID = "hydro_condition"
    NAME = "Condition DEM (breach / fill depressions)"
    TAGS = (
        "hydrology,dem,sink,pit,depression,fill,breach,hydrologically conditioned,wang liu,lindsay"
    )
    HELP = (
        "Removes depressions so every cell drains to the DEM edge. breach (default) follows "
        "Lindsay (2016): each pit is drained by carving its flood path to a strictly decreasing "
        "profile; breaches deeper or longer than the limits are abandoned and those depressions "
        "are filled. fill raises depressions to their spill level (priority-flood, Barnes et al. "
        "2014); the flats are resolved later by D8. The output is float64 and tagged as "
        "conditioned. REPORT gives cells changed, depths and filled volume."
    )

    def define(self) -> None:
        self.p_raster("DEM", "DEM (elevations in metres)")
        self.p_enum("METHOD", "Method", ["breach", "fill"])
        self.p_number("MAX_BREACH_DEPTH", "Maximum breach depth (m; 0 = no limit)", 0.0)
        self.p_number("MAX_BREACH_LENGTH", "Maximum breach length (m; 0 = no limit)", 0.0)
        self.p_raster_out("OUTPUT", "Conditioned DEM")
        self.p_raster_out(
            "CHANGE", "Change in elevation (m, conditioned - original)", optional=True
        )

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        path, _ = io.raster_source(self, p, "DEM", ctx)
        z, valid, grid = load_dem(path)
        method = self.enum(p, "METHOD", ["breach", "fill"], ctx)
        zc, cr = flow.condition(
            z,
            valid,
            grid,
            method=method,
            max_breach_depth=self.num(p, "MAX_BREACH_DEPTH", ctx),
            max_breach_length=self.num(p, "MAX_BREACH_LENGTH", ctx),
            monitor=mon.part(0, 0.85),
        )
        condition_report(cr, rep)
        fd = flow.d8_directions(zc, valid, grid, mon.part(0.85, 0.95))
        rep.data["undrained_cells_after"] = int(fd.sinks.size)
        if fd.sinks.size:  # pragma: no cover - the algorithms guarantee drainage
            rep.warn("undrained_sinks", f"{fd.sinks.size} cells still do not drain.", "critical")
        out = io.output_path(self, p, "OUTPUT", ctx)
        assert out is not None
        write_raster(
            out,
            zc,
            valid,
            grid,
            dtype="float64",
            metadata={CONDITIONED_KEY: method, "MCP_FOR_QGIS_UNITS": "m"},
            description="Conditioned DEM",
        )
        result: dict[str, Any] = {"OUTPUT": out}
        change = io.output_path(self, p, "CHANGE", ctx)
        if change:
            write_raster(
                change,
                zc - z,
                valid,
                grid,
                metadata={"MCP_FOR_QGIS_UNITS": "m"},
                description="Elevation change (m)",
            )
            result["CHANGE"] = change
        return result


class FlowRouting(HydroAlgorithm):
    ID = "hydro_flow"
    NAME = "Flow direction and accumulation"
    TAGS = (
        "hydrology,flow direction,flow accumulation,d8,d-infinity,dinf,mfd,"
        "contributing area,upslope area,drainage area"
    )
    HELP = (
        "Conditions the DEM (unless it is already tagged as conditioned or CONDITION is none), "
        "computes D8 flow directions (ESRI codes; flats resolved with Barnes et al. 2014) and "
        "the contributing area by D8, D∞ (Tarboton 1997) or MFD (Quinn et al. 1991). Area "
        "includes each cell itself, in km² (default), m² or cells, measured on the ellipsoid for "
        "geographic DEMs. Use the D8 output for every later step (streams, catchments, HAND). "
        "REPORT gives undrained cells and the share of the DEM fed from beyond its edge."
    )

    def define(self) -> None:
        self.p_raster("DEM", "DEM (elevations in metres)")
        self.p_enum("CONDITION", "Condition the DEM first", CONDITION_METHODS)
        self.p_enum("ACC_METHOD", "Accumulation method", ACC_METHODS)
        self.p_number(
            "MFD_EXPONENT", "MFD slope exponent (1 = Quinn et al. 1991)", 1.0, minimum=0.01
        )
        self.p_enum("UNITS", "Accumulation units", ["km2", "m2", "cells"])
        self.p_raster(
            "WEIGHT", "Weight per cell (multiplies each cell's contribution)", optional=True
        )
        self.p_raster_out("DIRECTION", "D8 flow direction")
        self.p_raster_out("ACCUMULATION", "Flow accumulation")
        self.p_raster_out("CONDITIONED_DEM", "Conditioned DEM", optional=True)

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        path, _ = io.raster_source(self, p, "DEM", ctx)
        z, valid, grid = load_dem(path)
        cond = self.enum(p, "CONDITION", CONDITION_METHODS, ctx)
        zc, fd = flow_from_dem(z, valid, grid, condition=cond, report=rep, mon=mon.part(0, 0.7))
        model = Model(fd, grid)
        units = self.enum(p, "UNITS", ["km2", "m2", "cells"], ctx)
        scale = {"km2": 1e-6, "m2": 1.0, "cells": None}[units]
        weights = (grid.cell_area().ravel() * scale) if scale else np.ones(grid.size)
        weights = np.where(valid.ravel(), weights, 0.0)
        if p.get("WEIGHT") not in (None, ""):
            wpath, _ = io.raster_source(self, p, "WEIGHT", ctx)
            w, wvalid, wgrid = read_raster(wpath)
            same_grid(wgrid, grid, "weight raster")
            missing = int((valid & ~wvalid).sum())
            if missing:
                rep.warn(
                    "weight_missing",
                    f"{missing:,} cells have no weight and contribute 0.",
                    cells=missing,
                )
            weights = weights * np.where(wvalid, w, 0.0).ravel()
        method = self.enum(p, "ACC_METHOD", ACC_METHODS, ctx)
        if method == "d8":
            acc = flow.accumulate(model.topo, fd.rcv, weights)
        else:
            if method == "dinf":
                rcv, frac = flow.dinf_receivers(zc, valid, grid, fd)
            else:
                rcv, frac = flow.mfd_receivers(
                    zc, valid, grid, fd, self.num(p, "MFD_EXPONENT", ctx)
                )
            acc = flow.accumulate(flow.topology(rcv, valid), rcv, weights, frac)
        mon(0.9)
        contaminated = model.contaminated
        share = float(model.cell_km2[contaminated].sum() / max(model.cell_km2.sum(), 1e-12))
        rep.data.update(
            {
                "accumulation_method": method,
                "units": units + (" x weight" if p.get("WEIGHT") else ""),
                "max_accumulation": r(float(acc[valid.ravel()].max()), 4),
                "outlet_cells": int(((fd.rcv < 0) & valid.ravel()).sum() - fd.sinks.size),
                "edge_fed_share": r(share, 4),
                "d8_encoding": "esri: 1 E, 2 SE, 4 S, 8 SW, 16 W, 32 NW, 64 N, 128 NE, 0 none",
            }
        )
        if share > 0:
            rep.warn(
                "edge_inflow",
                f"{share:.1%} of the DEM may receive water from beyond its edge (or no-data "
                "holes), so accumulation there is a lower bound. Catchment and stream tools flag "
                "results that depend on it.",
                "info",
                edge_fed_share=r(share, 4),
            )
        d8_path = io.output_path(self, p, "DIRECTION", ctx)
        acc_path = io.output_path(self, p, "ACCUMULATION", ctx)
        assert d8_path is not None
        assert acc_path is not None
        _write_d8(d8_path, fd, grid)
        _write_values(
            acc_path,
            acc,
            grid,
            valid,
            units=units,
            desc=f"Flow accumulation ({method}, {units})",
            dtype="float64",
        )
        result = {"DIRECTION": d8_path, "ACCUMULATION": acc_path}
        dem_out = io.output_path(self, p, "CONDITIONED_DEM", ctx)
        if dem_out:
            write_raster(
                dem_out,
                zc,
                valid,
                grid,
                dtype="float64",
                # tagged only when it was conditioned: later runs skip conditioning on the tag
                metadata={"MCP_FOR_QGIS_UNITS": "m"}
                | ({CONDITIONED_KEY: cond} if cond != "none" else {}),
            )
            result["CONDITIONED_DEM"] = dem_out
        return result


class SnapOutlets(HydroAlgorithm):
    ID = "hydro_snap_outlets"
    NAME = "Snap outlets to streams (confluence-aware)"
    TAGS = "hydrology,snap pour point,outlet,gauge,pour point,confluence"
    HELP = (
        "Moves outlet points onto the flow network: max_area (largest contributing area within "
        "the radius), nearest_stream (nearest cell above the stream threshold: stays on a "
        "tributary next to a big river) or expected_area (area closest to a known drainage area, "
        "e.g. a gauge's). Each point gets the distance moved and the area. REPORT warns when a "
        "larger river or a confluence lies within the radius, the classic silent mistake."
    )

    def define(self) -> None:
        self.d8_inputs()
        self.outlet_inputs(radius=300.0)
        self.p_number("THRESHOLD", "Stream threshold (km²)", 1.0)
        self.p_sink("OUTPUT", "Snapped outlets", "point")

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, crs = self.model(p, ctx)
        outs = self.outlets(p, ctx, model, crs, rep, stream_km2=self.num(p, "THRESHOLD", ctx))
        flds = io.fields(
            [
                ("outlet_id", "string"),
                ("x", "double"),
                ("y", "double"),
                ("moved_m", "double"),
                ("area_km2", "double"),
            ]
        )
        sink, dest = self.sink(p, "OUTPUT", ctx, flds, "Point", crs=crs)
        for o in outs:
            io.add_feature(
                sink,
                flds,
                [str(o.id), o.x, o.y, r(o.moved_m, 1), r(o.area_km2, 4)],
                io.point(o.x, o.y),
            )
        rep.data["outlets"] = [
            {"id": o.id, "moved_m": r(o.moved_m, 1), "area_km2": r(o.area_km2, 4)} for o in outs
        ]
        return {"OUTPUT": dest}


class Watershed(HydroAlgorithm):
    ID = "hydro_watershed"
    NAME = "Watershed (catchments of outlets)"
    TAGS = "hydrology,watershed,catchment,basin,drainage basin,delineate,subbasin,upslope"
    HELP = (
        "Delineates the catchment of each outlet from D8 directions. Nested outlets give "
        "incremental subbasins (exclusive) or each outlet's whole upstream area (full). Outlets "
        "can be snapped first. Each polygon has its area in km² (sum of cell areas; also on the "
        "ellipsoid), its perimeter, the outlet's position and how far it moved. REPORT warns, "
        "critically, when a catchment is fed from beyond the DEM edge (its area is too small) or "
        "an outlet is off the stream or near a confluence."
    )

    def define(self) -> None:
        self.d8_inputs()
        self.outlet_inputs()
        self.p_number("THRESHOLD", "Stream threshold (km², for snapping and checks)", 1.0)
        self.p_enum("NESTING", "Nested outlets", ["exclusive", "full"])
        self.p_sink("OUTPUT", "Catchments", "polygon")
        self.p_raster_out("OUTPUT_RASTER", "Catchment raster (exclusive labels)", optional=True)

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, crs = self.model(p, ctx)
        outs = self.outlets(p, ctx, model, crs, rep, stream_km2=self.num(p, "THRESHOLD", ctx))
        mon(0.4)
        cat = Catchments(model, outs)
        nesting = self.enum(p, "NESTING", ["exclusive", "full"], ctx)
        dest = write_catchments(Run(self, p, ctx, crs, rep), "OUTPUT", cat, nesting)
        result: dict[str, Any] = {"OUTPUT": dest}
        raster = io.output_path(self, p, "OUTPUT_RASTER", ctx)
        if raster:
            _write_values(
                raster,
                cat.labels,
                model.grid,
                cat.labels > 0,
                units="outlet number",
                desc="Catchment",
                dtype="int32",
            )
            result["OUTPUT_RASTER"] = raster
        return result


def write_catchments(run: Run, name: str, cat: Catchments, nesting: str) -> str | None:
    """Write catchment polygons with their measures; warn about edge-fed ones."""
    grid = cat.model.grid
    flds = io.fields(
        [
            ("outlet_id", "string"),
            ("area_km2", "double"),
            ("area_ellipsoid_km2", "double"),
            ("perimeter_km", "double"),
            ("perimeter_raster_km", "double"),
            ("outlet_x", "double"),
            ("outlet_y", "double"),
            ("moved_m", "double"),
            ("downstream_id", "string"),
            ("edge_fed", "bool"),
            ("cells", "int"),
        ]
    )
    sink, dest = run.sink(name, flds, "MultiPolygon")
    polys = cat.polygons(nesting)
    da = io.measurer(run.crs, run.ctx)
    summary = []
    for i, o in enumerate(cat.outlets):
        mask = cat.mask(i) if nesting == "full" else cat.labels == i + 1
        area = float(cat.model.cell_km2[mask].sum())
        contaminated = contamination_check(cat.model, cat.mask(i), o, run.rep)
        geom = polys.get(i)
        perim, raw = io.perimeter_km(geom, grid, da) if geom is not None else (None, None)
        ell = da.measureArea(geom) / 1e6 if geom is not None else None
        down = cat.down[i]
        attrs = [
            str(o.id),
            r(area, 4),
            r(ell, 4),
            r(perim, 3),
            r(raw, 3),
            o.x,
            o.y,
            r(o.moved_m, 1),
            str(cat.outlets[down].id) if down >= 0 else None,
            contaminated,
            int(mask.sum()),
        ]
        if sink is not None and geom is not None:
            from qgis.core import QgsGeometry

            io.add_feature(
                sink,
                flds,
                attrs,
                QgsGeometry(geom).convertToType(Qgis.GeometryType.Polygon, True) or geom,
            )
        summary.append(
            {
                "outlet": o.id,
                "area_km2": r(area, 3),
                "perimeter_km": r(perim, 2),
                "edge_fed": contaminated,
                "moved_m": r(o.moved_m, 1),
            }
        )
    run.rep.data["catchments"] = summary
    run.rep.data["nesting"] = nesting
    return dest


class Streams(HydroAlgorithm):
    ID = "hydro_streams"
    NAME = "Stream network with Strahler, Shreve and Hack order"
    TAGS = (
        "hydrology,stream,channel,river network,drainage network,strahler,shreve,hack,"
        "stream order,horton,bifurcation ratio,vectorize streams"
    )
    HELP = (
        "Extracts channels where the contributing area reaches THRESHOLD km² and writes one line "
        "per link (head or confluence to the next confluence; lines meet at confluences). "
        "Attributes: Strahler (1957), Shreve (1966) and Hack (1957) order, downstream link, "
        "contributing area (km²), length (m), end elevations, drop and slope (with a DEM). With "
        "outlets, only their catchments are analysed. REPORT gives Horton statistics per order "
        "(stream counts, lengths, bifurcation and length ratios) and drainage density."
    )

    def define(self) -> None:
        self.d8_inputs()
        self.p_raster("DEM", "DEM (for elevations, drop and slope)", optional=True)
        self.p_number("THRESHOLD", "Channel initiation threshold (km²)", 1.0, minimum=0.0)
        self.p_points("OUTLETS", "Only the catchments of these outlets", optional=True)
        self.p_field("ID_FIELD", "Outlet id field", "OUTLETS")
        self.p_number("SNAP_RADIUS", "Snap outlets within this distance (m)", 0.0)
        self.p_enum("SNAP_MODE", "Snap mode", SNAP_MODES)
        self.p_field(
            "EXPECTED_AREA_FIELD", "Known drainage area field (km²)", "OUTLETS", numeric=True
        )
        self.p_sink("OUTPUT", "Streams", "line")
        self.p_raster_out("OUTPUT_RASTER", "Strahler order raster", optional=True)

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, crs = self.model(p, ctx)
        z = self.dem_on(p, ctx, model.grid) if p.get("DEM") not in (None, "") else None
        thr = self.num(p, "THRESHOLD", ctx)
        if thr <= 0:
            raise ToolError("THRESHOLD must be greater than 0 km².", code="invalid_arguments")
        region = None
        if p.get("OUTLETS") not in (None, ""):
            outs = self.outlets(p, ctx, model, crs, rep, stream_km2=thr)
            cat = Catchments(model, outs)
            region = cat.labels > 0
            for i, o in enumerate(outs):
                contamination_check(model, cat.mask(i), o, rep)
        mon(0.5)
        net = network.extract_network(
            model.fd, model.topo, model.area_km2, thr, model.grid, region=region
        )
        if not net.links:
            raise ToolError(
                f"No cell reaches {thr:g} km², so there are no streams.",
                code="not_found",
                hint="Lower THRESHOLD.",
            )
        dest = write_streams(
            Run(self, p, ctx, crs, rep), "OUTPUT", model, net, z, region=region, threshold=thr
        )
        result: dict[str, Any] = {"OUTPUT": dest}
        raster = io.output_path(self, p, "OUTPUT_RASTER", ctx)
        if raster:
            order = np.zeros(model.grid.size)
            for link in net.links:
                order[link.cells] = link.strahler
            _write_values(
                raster,
                order,
                model.grid,
                order > 0,
                units="Strahler order",
                desc="Strahler order",
                dtype="int32",
            )
            result["OUTPUT_RASTER"] = raster
        return result


def write_streams(
    run: Run,
    name: str,
    model: Model,
    net: network.Network,
    z: Array | None,
    *,
    region: Array | None,
    threshold: float,
) -> str | None:
    """Write stream links with orders and measures; report Horton statistics."""
    flds = io.fields(
        [
            ("link_id", "int"), ("down_id", "int"), ("strahler", "int"), ("shreve", "int"),
            ("hack", "int"), ("stream_id", "int"), ("area_km2", "double"), ("length_m", "double"),
            ("length_smoothed_m", "double"), ("z_up", "double"), ("z_down", "double"),
            ("drop_m", "double"), ("slope", "double"),
            ("main_stem", "bool"), ("edge_fed", "bool"),
        ]
    )  # fmt: skip
    sink, dest = run.sink(name, flds, "LineString")
    zf = z.ravel() if z is not None else None
    fed = model.contaminated
    edge_links = 0
    smoothed_total = 0.0
    for link in net.links:
        start, end = network.link_endpoints(link, model.fd.rcv)
        cells = list(link.cells) + ([end] if link.joins else [])
        if len(cells) < 2:
            continue
        zu = float(zf[start]) if zf is not None else None
        zd = float(zf[end]) if zf is not None else None
        drop = zu - zd if zu is not None and zd is not None else None
        edge = bool(fed[link.cells].any())
        edge_links += edge
        smooth = network.smoothed_length(model.grid, cells)
        smoothed_total += smooth
        attrs = [
            link.id, link.down, link.strahler, link.shreve, link.hack, link.stream,
            r(link.area_km2, 4), r(link.length_m, 1), r(smooth, 1), r(zu, 2), r(zd, 2),
            r(drop, 2), r(drop / smooth, 5) if drop is not None and smooth else None,
            link.hack == 1, edge,
        ]  # fmt: skip
        if sink is not None:
            io.add_feature(sink, flds, attrs, io.polyline(model.grid, cells))
    stats, ratios = network.horton_stats(net)
    area = (
        float(model.cell_km2[region].sum()) if region is not None else float(model.cell_km2.sum())
    )
    total = sum(link.length_m for link in net.links) / 1000
    run.rep.data.update(
        {
            "threshold_km2": threshold,
            "links": len(net.links),
            "max_strahler_order": max(s.order for s in stats),
            "total_length_km": r(total),
            "total_length_smoothed_km": r(smoothed_total / 1000),
            "analysed_area_km2": r(area),
            "drainage_density_km_per_km2": r(total / area) if area else None,
            "orders": [
                {
                    "order": s.order,
                    "streams": s.streams,
                    "links": s.links,
                    "length_km": r(s.length_km),
                    "mean_length_km": r(s.mean_length_km),
                    "bifurcation_ratio": r(s.bifurcation_ratio),
                    "length_ratio": r(s.length_ratio),
                }
                for s in stats
            ],
            **{k: r(v) for k, v in ratios.items()},
            "length_note": D8_LENGTH_NOTE,
        }
    )
    if edge_links:
        run.rep.warn(
            "streams_edge_fed",
            f"{edge_links} link(s) may be fed from beyond the DEM edge: their contributing area "
            "and order are lower bounds (edge_fed = true). Analyse a catchment that lies inside "
            "the DEM (OUTLETS) for complete orders.",
            "warning" if region is None else "critical",
            links=edge_links,
        )
    return dest


class FlowPaths(HydroAlgorithm):
    ID = "hydro_flow_paths"
    NAME = "Longest flow path and main stem"
    TAGS = (
        "hydrology,longest flow path,main stem,main channel,mainstream,river length,"
        "profile,longitudinal profile,hack,sinuosity"
    )
    HELP = (
        "For each outlet: the longest flow path (longest D8 path from the divide to the outlet) "
        "and the main stem (upstream along the largest contributing area, Hack 1957, to the "
        "divide). Each line has its length, straight-line distance, sinuosity, end elevations, "
        "drop and mean slope; channel_length_m is the main stem's part above the stream "
        "threshold. REPORT includes a 101-point longitudinal profile of each line."
    )

    def define(self) -> None:
        self.d8_inputs()
        self.p_raster("DEM", "DEM (conditioned, the one the directions came from)")
        self.outlet_inputs()
        self.p_number("THRESHOLD", "Stream threshold (km², for the channel part)", 1.0)
        self.p_sink("OUTPUT", "Flow paths", "line")

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, crs = self.model(p, ctx)
        z = self.dem_on(p, ctx, model.grid)
        thr = self.num(p, "THRESHOLD", ctx)
        outs = self.outlets(p, ctx, model, crs, rep, stream_km2=thr)
        cat = Catchments(model, outs)
        dest = write_paths(Run(self, p, ctx, crs, rep), "OUTPUT", model, cat, z, thr=thr)
        return {"OUTPUT": dest}


def flow_paths(
    model: Model, cat: Catchments, i: int, z: Array, thr: float
) -> tuple[network.FlowPath, network.FlowPath, float]:
    """(longest flow path, main stem, main stem channel length in m) of outlet ``i``."""
    o = cat.outlets[i]
    mask = cat.mask(i)
    lup = model_upstream_length(model)
    step = flow.step_to_receiver(model.fd, model.grid)
    lfp_cells = network.trace_up(o.cell, model.donors, lup + step, mask)
    main_cells = network.trace_up(o.cell, model.donors, model.area_km2, mask)
    lfp = network.make_path(lfp_cells, model.fd, z, model.grid)
    main = network.make_path(main_cells, model.fd, z, model.grid)
    chan = [c for c in main_cells if model.area_km2[c] >= thr]
    channel = float(step[np.asarray(chan[:-1], dtype=np.int64)].sum()) if len(chan) > 1 else 0.0
    return lfp, main, channel


def model_upstream_length(model: Model) -> Array:
    """Upstream flow length (m), computed once per model."""
    cached = getattr(model, "_lup", None)
    if cached is None:
        cached = network.upstream_length(model.fd, model.topo, model.grid)
        model._lup = cached  # type: ignore[attr-defined]
    return cached


def write_paths(
    run: Run, name: str, model: Model, cat: Catchments, z: Array, *, thr: float
) -> str | None:
    """Write the longest flow path and main stem of each outlet, with profiles."""
    flds = io.fields(
        [
            ("outlet_id", "string"), ("kind", "string"), ("length_m", "double"),
            ("length_smoothed_m", "double"), ("straight_m", "double"), ("sinuosity", "double"),
            ("z_start", "double"),
            ("z_end", "double"), ("drop_m", "double"), ("slope", "double"),
            ("channel_length_m", "double"),
        ]
    )  # fmt: skip
    sink, dest = run.sink(name, flds, "LineString")
    paths = []
    for i, o in enumerate(cat.outlets):
        lfp, main, channel = flow_paths(model, cat, i, z, thr)
        for kind, path, chan in (("longest_flow_path", lfp, None), ("main_stem", main, channel)):
            attrs = [
                str(o.id),
                kind,
                r(path.length_m, 1),
                r(path.smoothed_m, 1),
                r(path.straight_m, 1),
                r(path.sinuosity, 3),
                r(path.z_start, 2),
                r(path.z_end, 2),
                r(path.drop_m, 2),
                r(path.slope, 5),
                r(chan, 1),
            ]
            if sink is not None and len(path.cells) > 1:
                io.add_feature(sink, flds, attrs, io.polyline(model.grid, path.cells))
            paths.append(
                {
                    "outlet": o.id,
                    "kind": kind,
                    "length_km": r(path.length_m / 1000),
                    "length_smoothed_km": r(path.smoothed_m / 1000),
                    "drop_m": r(path.drop_m, 1),
                    "slope": r(path.slope, 5),
                    "sinuosity": r(path.sinuosity, 3),
                    "channel_length_km": r(chan / 1000) if chan is not None else None,
                    "profile_m": path.profile,
                }
            )
    run.rep.data["paths"] = paths
    run.rep.data["length_note"] = D8_LENGTH_NOTE
    return dest


class Hand(HydroAlgorithm):
    ID = "hydro_hand"
    NAME = "Height above nearest drainage (HAND) and flood-prone areas"
    TAGS = (
        "hydrology,hand,height above nearest drainage,flood,inundation,floodplain,"
        "relative elevation,riparian"
    )
    HELP = (
        "HAND (Rennó et al. 2008; Nobre et al. 2011): each cell's elevation minus that of the "
        "stream cell its D8 path reaches first (m). With STAGE > 0, also the cells below that "
        "water level above the channel and their depth: a static, terrain-only estimate (no "
        "hydraulics, uniform stage along every reach), not a flood model. Use the conditioned "
        "DEM the directions came from."
    )

    def define(self) -> None:
        self.d8_inputs()
        self.p_raster("DEM", "DEM (conditioned, the one the directions came from)")
        self.p_number("THRESHOLD", "Stream threshold (km²)", 1.0)
        self.p_number(
            "STAGE", "Water level above the channel for flood-prone areas (m; 0 = none)", 0.0
        )
        self.p_raster_out("OUTPUT", "HAND (m)")
        self.p_raster_out("DEPTH", "Water depth at STAGE (m)", optional=True)
        self.p_raster_out("DISTANCE", "Flow distance to the stream (m)", optional=True)

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, _ = self.model(p, ctx)
        z = self.dem_on(p, ctx, model.grid)
        thr = self.num(p, "THRESHOLD", ctx)
        stream = (model.area_km2 >= thr) & model.fd.valid.ravel()
        if not stream.any():
            raise ToolError(
                f"No cell reaches {thr:g} km², so there are no streams.",
                code="not_found",
                hint="Lower THRESHOLD.",
            )
        hand, dist, reached = network.hand(model.fd, model.topo, z, stream, model.grid)
        valid = model.fd.valid.ravel()
        unreached = int((valid & ~reached).sum())
        negative = reached & (hand < -1e-6)
        rep.data.update(
            {
                "threshold_km2": thr,
                "hand_max_m": r(float(np.nanmax(np.where(reached, hand, np.nan))), 2),
                "hand_mean_m": r(network.weighted_mean(hand[reached], model.cell_km2[reached]), 2),
                "cells_not_draining_to_a_stream": unreached,
            }
        )
        if unreached:
            rep.warn(
                "hand_unreached",
                f"{unreached:,} cells drain off the DEM without meeting a stream; they have no "
                "HAND value.",
                "info",
                cells=unreached,
            )
        if negative.any():
            rep.warn(
                "hand_negative",
                f"{int(negative.sum()):,} cells lie below the stream they drain to: the DEM is "
                "not the conditioned one the directions came from. Use that DEM.",
                cells=int(negative.sum()),
            )
        out = io.output_path(self, p, "OUTPUT", ctx)
        assert out is not None
        _write_values(
            out, hand, model.grid, reached, units="m", desc="Height above nearest drainage (m)"
        )
        result: dict[str, Any] = {"OUTPUT": out}
        stage = self.num(p, "STAGE", ctx)
        depth_path = io.output_path(self, p, "DEPTH", ctx)
        if stage > 0:
            wet = reached & (hand < stage)
            depth = np.where(wet, stage - hand, 0.0)
            area = float(model.cell_km2[wet].sum())
            rep.data["flood"] = {
                "stage_m": stage,
                "area_km2": r(area, 4),
                "max_depth_m": r(float(depth.max()), 2),
                "volume_m3": r(float((depth * model.cell_km2 * 1e6).sum()), 0),
            }
            rep.warn(
                "hand_static_model",
                "Flood-prone areas from HAND are a static, terrain-only estimate: no hydraulics, "
                "no "
                "backwater, the same stage along every reach. Use them for screening, not design.",
                "info",
            )
            if depth_path:
                _write_values(
                    depth_path,
                    depth,
                    model.grid,
                    wet,
                    units="m",
                    desc=f"Water depth at {stage:g} m stage",
                )
                result["DEPTH"] = depth_path
        elif depth_path:
            raise ToolError("DEPTH needs STAGE > 0.", code="invalid_arguments")
        dist_path = io.output_path(self, p, "DISTANCE", ctx)
        if dist_path:
            _write_values(
                dist_path, dist, model.grid, reached, units="m", desc="Flow distance to stream (m)"
            )
            result["DISTANCE"] = dist_path
        return result


class TerrainIndices(HydroAlgorithm):
    ID = "hydro_terrain_indices"
    NAME = "Topographic wetness and stream power indices (TWI, SPI, STI)"
    TAGS = (
        "hydrology,twi,topographic wetness index,cti,compound topographic index,spi,"
        "stream power index,sti,sediment transport index,ls factor,"
        "specific catchment area"
    )
    HELP = (
        "TWI = ln(a / tan β) (Beven & Kirkby 1979), SPI = a·tan β and STI = (a/22.13)^0.6 "
        "(sin β/0.0896)^1.3 (Moore & Burch 1986), with a the specific catchment area (contributing "
        "area / √cell area, m) and β the Horn (1981) slope in metric units. tan β is floored at "
        "0.001 on flats. MFD (default) or D∞ routing avoids the streaky TWI of D8."
    )

    def define(self) -> None:
        self.p_raster("DEM", "DEM (elevations in metres)")
        self.p_enum("CONDITION", "Condition the DEM for routing", CONDITION_METHODS)
        self.p_enum("ACC_METHOD", "Routing", ["mfd", "dinf", "d8"])
        self.p_number("MFD_EXPONENT", "MFD slope exponent", 1.0, minimum=0.01)
        self.p_raster_out("TWI", "Topographic wetness index")
        self.p_raster_out("SPI", "Stream power index", optional=True)
        self.p_raster_out("STI", "Sediment transport index", optional=True)
        self.p_raster_out("SCA", "Specific catchment area (m)", optional=True)

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        path, _ = io.raster_source(self, p, "DEM", ctx)
        z, valid, grid = load_dem(path)
        cond = self.enum(p, "CONDITION", CONDITION_METHODS, ctx)
        zc, fd = flow_from_dem(z, valid, grid, condition=cond, report=rep, mon=mon.part(0, 0.6))
        weights = np.where(valid, grid.cell_area(), 0.0).ravel()
        method = self.enum(p, "ACC_METHOD", ["mfd", "dinf", "d8"], ctx)
        if method == "d8":
            acc = flow.accumulate(flow.topology(fd.rcv, valid), fd.rcv, weights)
        else:
            rcv, frac = (
                flow.mfd_receivers(zc, valid, grid, fd, self.num(p, "MFD_EXPONENT", ctx))
                if method == "mfd"
                else flow.dinf_receivers(zc, valid, grid, fd)
            )
            acc = flow.accumulate(flow.topology(rcv, valid), rcv, weights, frac)
        tan_b = network.horn_slope(z, valid, grid)
        floored = int((valid & (tan_b < 0.001)).sum())
        idx = network.terrain_indices(acc, tan_b, grid)
        rep.data.update(
            {
                "routing": method,
                "slope": "Horn (1981), metric",
                "flat_cells_floored": floored,
                "min_tan_beta": 0.001,
            }
        )
        if floored:
            rep.warn(
                "flat_cells",
                f"{floored:,} cells are flatter than tan β = 0.001; their indices use 0.001.",
                "info",
                cells=floored,
            )
        result: dict[str, Any] = {}
        units = {"TWI": "ln(m)", "SPI": "m", "STI": "dimensionless", "SCA": "m"}
        for key in ("TWI", "SPI", "STI", "SCA"):
            out = io.output_path(self, p, key, ctx)
            if out:
                values = idx[key.lower()]
                _write_values(out, values, grid, valid, units=units[key], desc=key)
                result[key] = out
                finite = values[valid.ravel()]
                rep.data[key.lower()] = {
                    "min": r(float(finite.min())),
                    "mean": r(float(finite.mean())),
                    "max": r(float(finite.max())),
                }
        return result


class Morphometry(HydroAlgorithm):
    ID = "hydro_morphometry"
    NAME = "Basin morphometry"
    TAGS = (
        "hydrology,morphometry,morphometric,basin parameters,drainage density,"
        "form factor,elongation ratio,circularity ratio,relief ratio,"
        "hypsometric integral,hypsometry,bifurcation ratio,time of concentration,kirpich"
    )
    HELP = (
        "Morphometric parameters of each outlet's whole catchment: area, perimeter, basin "
        "length, longest flow path, relief and relief ratio, hypsometric integral and curve, mean "
        "slope, form factor, elongation and circularity ratios, compactness, drainage density, "
        "stream frequency, maximum Strahler order, Horton bifurcation and length ratios, length "
        "of overland flow and Kirpich time of concentration (with its validity range). "
        "Definitions and sources are listed in REPORT."
    )

    def define(self) -> None:
        self.d8_inputs()
        self.p_raster("DEM", "DEM (the one the directions came from)")
        self.outlet_inputs()
        self.p_number("THRESHOLD", "Stream threshold (km²)", 1.0)
        self.p_sink("OUTPUT", "Morphometry table", "table")

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, crs = self.model(p, ctx)
        z = self.dem_on(p, ctx, model.grid)
        thr = self.num(p, "THRESHOLD", ctx)
        outs = self.outlets(p, ctx, model, crs, rep, stream_km2=thr)
        cat = Catchments(model, outs)
        rows = morphometry_rows(
            Run(self, p, ctx, crs, rep), model, cat, z_elev=z, z_flow=z, thr=thr, mon=mon
        )
        return {"OUTPUT": write_table(Run(self, p, ctx, crs, rep), "OUTPUT", rows)}


MORPH_FIELDS = [
    ("outlet", "string"), ("area_km2", "double"), ("perimeter_km", "double"),
    ("basin_length_km", "double"), ("longest_flow_path_km", "double"),
    ("longest_flow_path_d8_km", "double"),
    ("elevation_min_m", "double"), ("elevation_max_m", "double"), ("elevation_mean_m", "double"),
    ("relief_m", "double"), ("relief_ratio", "double"), ("hypsometric_integral", "double"),
    ("mean_slope_deg", "double"), ("form_factor", "double"), ("elongation_ratio", "double"),
    ("circularity_ratio", "double"), ("compactness_coefficient", "double"),
    ("stream_threshold_km2", "double"), ("stream_length_km", "double"),
    ("drainage_density_km_per_km2", "double"), ("stream_frequency_per_km2", "double"),
    ("constant_of_channel_maintenance_km2_per_km", "double"),
    ("length_of_overland_flow_km", "double"),
    ("max_strahler_order", "int"), ("mean_bifurcation_ratio", "double"),
    ("bifurcation_ratio_regression", "double"), ("mean_length_ratio", "double"),
    ("kirpich_tc_min", "double"), ("edge_fed", "bool"),
]  # fmt: skip


def morphometry_rows(
    run: Run,
    model: Model,
    cat: Catchments,
    *,
    z_elev: Array,
    z_flow: Array,
    thr: float,
    mon: Monitor,
) -> list[dict[str, Any]]:
    """One row of morphometric parameters per outlet (elevations from ``z_elev``)."""
    tan_b = network.horn_slope(z_elev, np.isfinite(z_elev), model.grid)
    polys = cat.polygons("full")
    da = io.measurer(run.crs, run.ctx)
    rows = []
    for i, o in enumerate(cat.outlets):
        mon(0.5 + 0.5 * i / max(len(cat.outlets), 1))
        mask = cat.mask(i)
        geom = polys.get(i)
        perim = io.perimeter_km(geom, model.grid, da)[0] if geom is not None else None
        net = network.extract_network(
            model.fd, model.topo, model.area_km2, thr, model.grid, region=mask
        )
        lfp, _, _ = flow_paths(model, cat, i, z_flow, thr)
        row = morphometry(
            model,
            z_elev,
            mask,
            o,
            perimeter_km=perim,
            net=net,
            lfp=lfp,
            tan_b=tan_b,
            threshold_km2=thr,
            report=run.rep,
        )
        row["edge_fed"] = contamination_check(model, mask, o, run.rep)
        rows.append(row)
    perimeter_note(run.rep)
    run.rep.data["morphometry"] = rows
    return rows


def write_table(
    run: Run, name: str, rows: list[dict[str, Any]], spec: list[tuple[str, str]] | None = None
) -> str | None:
    """Write rows to a table output (no geometry)."""
    spec = spec or MORPH_FIELDS
    flds = io.fields(spec)
    sink, dest = run.sink(name, flds, "NoGeometry")
    if sink is not None:
        for row in rows:
            io.add_feature(
                sink,
                flds,
                [
                    str(row.get(k)) if t == "string" and row.get(k) is not None else row.get(k)
                    for k, t in spec
                ],
            )
    return dest


class StreamThreshold(HydroAlgorithm):
    ID = "hydro_stream_threshold"
    NAME = "Choose the stream threshold (drop analysis)"
    TAGS = (
        "hydrology,stream threshold,channel initiation,drop analysis,constant drop,"
        "tarboton,support area,drainage density"
    )
    HELP = (
        "Drop analysis (Tarboton, Bras & Rodriguez-Iturbe 1991): for each candidate threshold "
        "the network is built, and the mean drop of first-order Strahler streams is compared with "
        "that of higher orders (Welch t-test). The smallest threshold with |t| < 2 gives the "
        "finest network obeying the constant-drop law. The table also lists drainage density and "
        "maximum order per threshold."
    )

    def define(self) -> None:
        self.d8_inputs()
        self.p_raster("DEM", "DEM (the one the directions came from)")
        self.addParameter(
            QgsProcessingParameterString(
                "THRESHOLDS",
                "Candidate thresholds in km², comma-separated (default: 12 log-spaced)",
                optional=True,
            )
        )
        self.p_points("OUTLETS", "Only the catchments of these outlets", optional=True)
        self.p_field("ID_FIELD", "Outlet id field", "OUTLETS")
        self.p_number("SNAP_RADIUS", "Snap outlets within this distance (m)", 0.0)
        self.p_enum("SNAP_MODE", "Snap mode", SNAP_MODES)
        self.p_field(
            "EXPECTED_AREA_FIELD", "Known drainage area field (km²)", "OUTLETS", numeric=True
        )
        self.p_sink("OUTPUT", "Drop analysis table", "table")

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, crs = self.model(p, ctx)
        z = self.dem_on(p, ctx, model.grid)
        region = None
        if p.get("OUTLETS") not in (None, ""):
            outs = self.outlets(p, ctx, model, crs, rep, stream_km2=0.0)
            region = Catchments(model, outs).labels > 0
        area = (
            float(model.cell_km2[region].sum())
            if region is not None
            else float(model.cell_km2.sum())
        )
        text = self.text(p, "THRESHOLDS", ctx)
        if text:
            try:
                thresholds = sorted(
                    {float(t) for t in text.replace(";", ",").split(",") if t.strip()}
                )
            except ValueError as exc:
                raise ToolError(
                    "THRESHOLDS must be numbers in km², comma-separated.", code="invalid_arguments"
                ) from exc
        else:
            low = 25 * float(model.cell_km2.max())
            high = max(min(100.0, area / 20), low * 10)
            thresholds = [float(v) for v in np.geomspace(low, high, 12)]
        rows = []
        for n, thr in enumerate(thresholds):
            mon(n / len(thresholds))
            net = network.extract_network(
                model.fd, model.topo, model.area_km2, thr, model.grid, region=region
            )
            if not net.links:
                continue
            drops = network.stream_drops(net, z.ravel(), model.fd.rcv)
            t, n1, n2 = network.drop_test(drops)
            first = drops.get(1, [])
            higher = [d for o, ds in drops.items() if o > 1 for d in ds]
            total = sum(link.length_m for link in net.links) / 1000
            rows.append(
                {
                    "threshold_km2": r(thr, 5),
                    "first_order_streams": n1,
                    "higher_order_streams": n2,
                    "mean_drop_first_m": r(sum(first) / len(first), 2) if first else None,
                    "mean_drop_higher_m": r(sum(higher) / len(higher), 2) if higher else None,
                    "t_statistic": r(t, 3),
                    "drainage_density_km_per_km2": r(total / area) if area else None,
                    "max_strahler_order": max(link.strahler for link in net.links),
                }
            )
        ok = [row for row in rows if row["t_statistic"] is not None and abs(row["t_statistic"]) < 2]
        best = ok[0]["threshold_km2"] if ok else None
        rep.data.update(
            {
                "recommended_threshold_km2": best,
                "rule": "smallest threshold with |t| < 2 (Tarboton et al. 1991)",
                "table": rows,
            }
        )
        if best is None:
            rep.warn(
                "no_threshold_passed",
                "No candidate threshold gave first-order drops consistent with higher orders "
                "(|t| < 2). Try a wider range of thresholds.",
            )
        spec = [
            ("threshold_km2", "double"),
            ("first_order_streams", "int"),
            ("higher_order_streams", "int"),
            ("mean_drop_first_m", "double"),
            ("mean_drop_higher_m", "double"),
            ("t_statistic", "double"),
            ("drainage_density_km_per_km2", "double"),
            ("max_strahler_order", "int"),
        ]
        return {"OUTPUT": write_table(Run(self, p, ctx, crs, rep), "OUTPUT", rows, spec)}


class FlowLength(HydroAlgorithm):
    ID = "hydro_flow_length"
    NAME = "Flow length (downstream or upstream)"
    TAGS = (
        "hydrology,flow length,flow distance,distance to outlet,distance to stream,"
        "travel distance,upslope length"
    )
    HELP = (
        "D8 flow length in metres: downstream to where water leaves the DEM, downstream to the "
        "nearest stream (area ≥ THRESHOLD km²), or upstream (the longest path from the divide "
        "to each cell)."
    )

    MODES: ClassVar[list[str]] = ["downstream", "to_stream", "upstream"]

    def define(self) -> None:
        self.d8_inputs()
        self.p_enum("MODE", "Direction", self.MODES)
        self.p_number("THRESHOLD", "Stream threshold (km², to_stream)", 1.0)
        self.p_raster_out("OUTPUT", "Flow length (m)")

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        model, _ = self.model(p, ctx)
        mode = self.enum(p, "MODE", self.MODES, ctx)
        if mode == "upstream":
            length = model_upstream_length(model)
        else:
            stop = (
                (model.area_km2 >= self.num(p, "THRESHOLD", ctx)) if mode == "to_stream" else None
            )
            length = network.downstream_length(model.fd, model.topo, model.grid, stop)
        valid = model.fd.valid.ravel()
        rep.data.update(
            {"mode": mode, "max_m": r(float(length[valid].max()), 1), "length_note": D8_LENGTH_NOTE}
        )
        out = io.output_path(self, p, "OUTPUT", ctx)
        assert out is not None
        _write_values(out, length, model.grid, valid, units="m", desc=f"Flow length ({mode}, m)")
        return {"OUTPUT": out}


class BasinAnalysis(HydroAlgorithm):
    ID = "hydro_basin_analysis"
    NAME = "Basin analysis (DEM to catchment, streams, flow paths and morphometry)"
    TAGS = (
        "hydrology,watershed analysis,catchment analysis,basin analysis,river basin,"
        "one step,strahler,morphometry,longest flow path"
    )
    HELP = (
        "The whole workflow in one run, on one consistent flow model: condition the DEM, D8 "
        "directions and accumulation, snap the outlets, delineate catchments, extract streams "
        "with Strahler/Shreve/Hack order inside them, trace the longest flow path and main stem, "
        "and compute morphometry. Elevation statistics use the original DEM; flow and profiles "
        "use the conditioned one. Every warning of the individual steps is in REPORT."
    )

    def define(self) -> None:
        self.p_raster("DEM", "DEM (elevations in metres; extend it past the divides)")
        self.outlet_inputs(radius=300.0)
        self.p_number("THRESHOLD", "Stream threshold (km²)", 1.0)
        self.p_enum("CONDITION", "Conditioning", ["breach", "fill"])
        self.p_enum("NESTING", "Nested outlets", ["exclusive", "full"], default=1)
        self.p_sink("CATCHMENTS", "Catchments", "polygon")
        self.p_sink("STREAMS", "Streams", "line")
        self.p_sink("FLOW_PATHS", "Longest flow path and main stem", "line")
        self.p_sink("MORPHOMETRY", "Morphometry table", "table")
        self.p_raster_out("DIRECTION", "D8 flow direction", optional=True)
        self.p_raster_out("ACCUMULATION", "Flow accumulation (km²)", optional=True)
        self.p_raster_out("CONDITIONED_DEM", "Conditioned DEM", optional=True)

    def compute(
        self, p: dict[str, Any], ctx: Any, feedback: Any, rep: Report, mon: Monitor
    ) -> dict[str, Any]:
        path, crs = io.raster_source(self, p, "DEM", ctx)
        z, valid, grid = load_dem(path)
        cond = self.enum(p, "CONDITION", ["breach", "fill"], ctx)
        zc, fd = flow_from_dem(z, valid, grid, condition=cond, report=rep, mon=mon.part(0, 0.55))
        model = Model(fd, grid)
        thr = self.num(p, "THRESHOLD", ctx)
        if thr <= 0:
            raise ToolError("THRESHOLD must be greater than 0 km².", code="invalid_arguments")
        outs = self.outlets(p, ctx, model, crs, rep, stream_km2=thr)
        mon(0.6)
        cat = Catchments(model, outs)
        nesting = self.enum(p, "NESTING", ["exclusive", "full"], ctx)
        run = Run(self, p, ctx, crs, rep)
        result: dict[str, Any] = {"CATCHMENTS": write_catchments(run, "CATCHMENTS", cat, nesting)}
        region = cat.labels > 0
        net = network.extract_network(fd, model.topo, model.area_km2, thr, grid, region=region)
        z_elev = np.where(valid, z, np.nan)
        z_flow = np.where(valid, zc, np.nan)
        if net.links:
            result["STREAMS"] = write_streams(
                run, "STREAMS", model, net, z_flow, region=region, threshold=thr
            )
        else:
            rep.warn("no_streams", f"No cell in the catchments reaches {thr:g} km².")
        mon(0.75)
        result["FLOW_PATHS"] = write_paths(run, "FLOW_PATHS", model, cat, z_flow, thr=thr)
        rows = morphometry_rows(
            run, model, cat, z_elev=z_elev, z_flow=z_flow, thr=thr, mon=mon.part(0.8, 1.0)
        )
        result["MORPHOMETRY"] = write_table(run, "MORPHOMETRY", rows)
        writers: tuple[tuple[str, Any], ...] = (
            ("DIRECTION", lambda out: _write_d8(out, fd, grid)),
            (
                "ACCUMULATION",
                lambda out: _write_values(
                    out,
                    model.area_km2,
                    grid,
                    valid,
                    units="km2",
                    desc="Flow accumulation (D8, km²)",
                    dtype="float64",
                ),
            ),
            (
                "CONDITIONED_DEM",
                lambda out: write_raster(
                    out,
                    zc,
                    valid,
                    grid,
                    dtype="float64",
                    metadata={CONDITIONED_KEY: cond, "MCP_FOR_QGIS_UNITS": "m"},
                ),
            ),
        )
        for key, writer in writers:
            out = io.output_path(self, p, key, ctx)
            if out:
                writer(out)
                result[key] = out
        return result


# ------------------------------------------------------------------------------ provider


def algorithms() -> list[HydroAlgorithm]:
    """Every hydrology algorithm of the provider."""
    from mcp_for_qgis_host.hydro.precip import ArealPrecipitation

    return [
        ConditionDem(), FlowRouting(), SnapOutlets(), Watershed(), Streams(), FlowPaths(),
        Hand(), TerrainIndices(), Morphometry(), StreamThreshold(), FlowLength(),
        BasinAnalysis(), ArealPrecipitation(),
    ]  # fmt: skip


class McpForQgisProvider(QgsProcessingProvider):  # type: ignore[misc]
    """Processing provider ``mcp_for_qgis``."""

    def id(self) -> str:
        return PROVIDER_ID

    def name(self) -> str:
        return "MCP for QGIS"

    def longName(self) -> str:  # noqa: N802
        return "MCP for QGIS hydrology"

    def loadAlgorithms(self) -> None:  # noqa: N802
        for alg in algorithms():
            self.addAlgorithm(alg)


_PROVIDER: list[
    McpForQgisProvider
] = []  # keeps the provider alive (QGIS does not own Python objects)


def register() -> None:
    """Add the ``mcp_for_qgis`` provider to the Processing registry once."""
    from qgis.core import QgsApplication

    registry = QgsApplication.processingRegistry()
    if registry.providerById(PROVIDER_ID) is None:
        provider = McpForQgisProvider()
        if registry.addProvider(provider):
            _PROVIDER.append(provider)
