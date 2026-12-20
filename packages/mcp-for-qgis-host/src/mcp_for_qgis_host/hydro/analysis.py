# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Shared steps of the hydrology algorithms: one flow model, outlets, checks, morphometry.

Every check here exists because a plausible-looking result can be wrong:

- a DEM that was never conditioned has pits where water stops;
- an outlet snapped to the wrong river at a confluence;
- a catchment fed from beyond the DEM edge, so its area is too small;
- a formula used far outside the range it was calibrated for.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

import numpy as np

from mcp_for_qgis_host.hydro import flow, network
from mcp_for_qgis_host.hydro.flow import FlowDirections, Monitor, Topology
from mcp_for_qgis_host.hydro.grid import Array, Grid, read_raster
from mcp_for_qgis_protocol import ToolError

CONDITIONED_KEY = "MCP_FOR_QGIS_CONDITIONED"
D8_KEY = "MCP_FOR_QGIS_D8"
FILL_PLAUSIBLE_M = 50.0  # deeper fills are usually real lakes, reservoirs or DEM voids
BREACH_PLAUSIBLE_M = 20.0


@dataclass
class Report:
    """Warnings and numbers an algorithm returns in its ``REPORT`` output (JSON)."""

    warnings: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def warn(self, code: str, message: str, severity: str = "warning", **details: Any) -> None:
        """Add a warning (an identical one is not repeated)."""
        if any(w["code"] == code and w["message"] == message for w in self.warnings):
            return
        self.warnings.append(
            {"code": code, "message": message, "severity": severity, "details": details}
        )

    def json(self) -> str:
        """The report as JSON text."""
        return json.dumps({"warnings": self.warnings, "data": self.data}, default=_plain)


def _plain(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    return str(value)


def r(value: float | None, digits: int = 3) -> float | None:
    """Round for reports; NaN and infinity become ``None``."""
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


# ----------------------------------------------------------------------------- the model


class Model:
    """One D8 flow model and everything derived from it, computed on first use."""

    def __init__(self, fd: FlowDirections, grid: Grid) -> None:
        self.fd = fd
        self.grid = grid

    @cached_property
    def topo(self) -> Topology:
        """Topological order of the D8 graph."""
        return flow.topology(self.fd.rcv, self.fd.valid)

    @cached_property
    def area_km2(self) -> Array:
        """D8 contributing area per cell (km², including the cell)."""
        return network.d8_area(self.fd, self.topo, self.grid)

    @cached_property
    def contaminated(self) -> Array:
        """Cells that may receive water from beyond the DEM edge."""
        return flow.contamination(self.fd, self.topo)

    @cached_property
    def donors(self) -> network.Donors:
        """Cells draining directly into each cell."""
        return network.donors(self.fd.rcv)

    @cached_property
    def cell_km2(self) -> Array:
        """Area of each valid cell (km²; 0 for no-data)."""
        return np.where(self.fd.valid, self.grid.cell_area(), 0.0).ravel() / 1e6


def load_dem(path: str) -> tuple[Array, Array, Grid]:
    """Elevations, validity and grid; refuses rasters with no valid cells."""
    z, valid, grid = read_raster(path)
    if not valid.any():
        raise ToolError("The DEM has no valid cells.", code="invalid_arguments")
    return z, valid, grid


def load_d8(path: str, encoding: str) -> Model:
    """A flow model from a D8 direction raster."""
    codes, valid, grid = read_raster(path)
    tagged = grid.metadata.get(D8_KEY)
    if tagged and tagged != encoding:
        raise ToolError(
            f"The direction raster is tagged as {tagged} D8 codes, not {encoding}.",
            code="invalid_arguments",
            hint=f"Set D8_ENCODING to {tagged}.",
        )
    fd = flow.directions_from_codes(codes, valid, encoding)
    return Model(fd, grid)


def same_grid(a: Grid, b: Grid, what: str) -> None:
    """Refuse rasters that are not on exactly the same grid."""
    same = a.rows == b.rows and a.cols == b.cols
    same = same and all(
        math.isclose(x, y, rel_tol=0, abs_tol=1e-9 * max(1, abs(x)))
        for x, y in zip(a.transform, b.transform, strict=True)
    )
    if not same:
        raise ToolError(
            f"The {what} is not on the same grid as the flow directions.",
            code="invalid_arguments",
            hint="Use the DEM the directions were computed from (same extent, cell size and CRS).",
        )


def conditioned_method(metadata: dict[str, str]) -> str:
    """The method a DEM's tag says it was conditioned with, or "" when it was not.

    Older outputs of ``hydro_flow`` with CONDITION = none carry the tag ``none``.
    """
    tag = str(metadata.get(CONDITIONED_KEY) or "").strip().lower()
    return "" if tag == "none" else tag


def flow_from_dem(
    z: Array,
    valid: Array,
    grid: Grid,
    *,
    condition: str,
    report: Report,
    mon: Monitor,
    max_breach_depth: float = 0.0,
    max_breach_length: float = 0.0,
) -> tuple[Array, FlowDirections]:
    """Condition (unless already done) and compute D8 directions, reporting what changed.

    A DEM tagged as conditioned is trusted only if it really has no sinks: the tag survives
    clipping and warping, which can bring depressions back.
    """
    zc = z
    fd = None
    tagged = conditioned_method(grid.metadata)
    if condition != "none" and tagged:
        fd = flow.d8_directions(z, valid, grid, mon.part(0, 0.3))
        if fd.sinks.size:
            report.warn(
                "conditioned_tag_stale",
                f"The DEM is tagged as conditioned ({tagged}) but {fd.sinks.size:,} interior "
                "cell(s) do not drain (it was probably clipped, resampled or reprojected since). "
                f"It was conditioned again ({condition}).",
                "info",
                cells=int(fd.sinks.size),
            )
            fd = None
        else:
            report.data["conditioning"] = {"method": "skipped: the DEM is already conditioned"}
    if condition != "none" and fd is None:
        zc, cr = flow.condition(
            z,
            valid,
            grid,
            method=condition,
            max_breach_depth=max_breach_depth,
            max_breach_length=max_breach_length,
            monitor=mon.part(0.3 if tagged else 0, 0.7),
        )
        condition_report(cr, report)
    if fd is None:
        fd = flow.d8_directions(zc, valid, grid, mon.part(0.7, 1.0))
    report.data["flats_resolved_cells"] = fd.flats_resolved
    if fd.sinks.size:
        claimed = f" although it is tagged as conditioned ({tagged})" if tagged else ""
        report.warn(
            "undrained_sinks",
            f"{fd.sinks.size:,} interior cell(s) have no outflow: water stops there and "
            "catchments, streams and accumulation break at them. The DEM was not conditioned"
            f"{claimed}.",
            "critical" if condition == "none" else "warning",
            cells=int(fd.sinks.size),
            hint="Run with CONDITION = breach (or fill), or condition the DEM first.",
        )
    return zc, fd


def condition_report(cr: flow.ConditionReport, report: Report) -> None:
    """Record what conditioning changed and warn about implausible changes."""
    report.data["conditioning"] = {
        "method": cr.method,
        "pits_breached": cr.pits_breached,
        "breaches_abandoned_then_filled": cr.breaches_abandoned,
        "cells_lowered": cr.cells_lowered,
        "max_breach_depth_m": r(cr.max_breach_depth),
        "longest_breach_cells": cr.longest_breach_cells,
        "cells_raised": cr.cells_raised,
        "max_fill_depth_m": r(cr.max_fill_depth),
        "fill_volume_m3": r(cr.fill_volume_m3, 0),
    }
    if cr.max_fill_depth > FILL_PLAUSIBLE_M:
        report.warn(
            "deep_fill",
            f"A depression was filled by up to {cr.max_fill_depth:.1f} m. That is usually a real "
            "lake or reservoir, or a DEM void, not an artefact. Check it, or use breach with a "
            "depth limit.",
            max_fill_depth_m=r(cr.max_fill_depth),
        )
    if cr.max_breach_depth > BREACH_PLAUSIBLE_M:
        report.warn(
            "deep_breach",
            f"A breach channel cuts up to {cr.max_breach_depth:.1f} m into the DEM. Real "
            "barriers (moraines, dams) may have been cut; set MAX_BREACH_DEPTH to fill those "
            "depressions instead.",
            max_breach_depth_m=r(cr.max_breach_depth),
        )


# ----------------------------------------------------------------------------- outlets


@dataclass
class OutletPoint:
    """An outlet as given: id, map coordinates in the grid's CRS, optional expected area."""

    id: Any
    x: float
    y: float
    expected_km2: float | None = None


@dataclass
class Outlet:
    """An outlet on the grid, after snapping."""

    id: Any
    cell: int
    x: float
    y: float
    moved_m: float
    area_km2: float


def resolve_outlets(
    model: Model,
    points: list[OutletPoint],
    *,
    radius_m: float,
    mode: str,
    stream_km2: float,
    report: Report,
) -> list[Outlet]:
    """Snap outlet points (if ``radius_m`` > 0) and warn about likely mistakes."""
    if not points:
        raise ToolError("No outlet points were given.", code="invalid_arguments")
    out: list[Outlet] = []
    for p in points:
        point_mode = mode
        if mode == "expected_area" and not (p.expected_km2 and p.expected_km2 > 0):
            point_mode = "nearest_stream"
            report.warn(
                "snap_fallback",
                f"Outlet {p.id} has no known drainage area, so it was snapped to the nearest "
                "stream instead of by expected area.",
                "info",
                outlet=p.id,
            )
        snap = network.snap_outlet(
            p.x,
            p.y,
            model.fd,
            model.area_km2,
            model.grid,
            radius_m=max(radius_m, 0.0),
            mode=point_mode if radius_m > 0 else "max_area",  # radius 0: the cell under it
            stream_km2=stream_km2,
            expected_km2=p.expected_km2,
        )
        x, y = model.grid.xy(snap.index)
        out.append(Outlet(p.id, snap.index, float(x), float(y), snap.distance_m, snap.area_km2))
        details = {"outlet": p.id, "moved_m": r(snap.distance_m, 1), "area_km2": r(snap.area_km2)}
        if snap.alternatives:
            report.warn(
                "outlet_other_river",
                f"Outlet {p.id}: a clearly larger river lies within the snap radius "
                f"({snap.alternatives[0]['area_km2']:.1f} km² vs {snap.area_km2:.1f} km² chosen). "
                "Check the outlet is on the intended river.",
                alternatives=snap.alternatives,
                **details,
            )
        if snap.confluences:
            joins = "; ".join(
                " + ".join(f"{a:,.1f}" for a in c["inflow_km2"]) + " km²" for c in snap.confluences
            )
            report.warn(
                "outlet_near_confluence",
                f"Outlet {p.id}: confluence(s) of significant rivers within the snap radius "
                f"(inflows {joins}); the snapped cell drains {snap.area_km2:,.1f} km². A few "
                "cells decide which river the catchment follows: check it is the intended one, "
                "or snap with mode nearest_stream or expected_area, or a smaller radius.",
                confluences=snap.confluences,
                **details,
            )
        if snap.area_km2 < max(stream_km2, 100 * float(model.cell_km2.max())):
            report.warn(
                "outlet_off_stream",
                f"Outlet {p.id} drains only {snap.area_km2:.3g} km²: it is probably not on the "
                "stream. Snap it (SNAP_RADIUS) or move it onto the channel.",
                "critical",
                **details,
            )
    return out


def contamination_check(model: Model, mask: Array, outlet: Outlet, report: Report) -> bool:
    """Critical warning when a catchment may receive water from beyond the DEM."""
    bad = mask & model.contaminated
    if not bad.any():
        return False
    share = float(model.cell_km2[bad].sum() / max(model.cell_km2[mask].sum(), 1e-12))
    report.warn(
        "catchment_contaminated",
        f"Catchment {outlet.id} receives flow from beyond the edge of the DEM (or a no-data "
        f"hole): {share:.1%} of its area is downstream of it. The catchment continues outside "
        "the DEM, so its area and statistics are too small. Extend the DEM past the divides.",
        "critical",
        outlet=outlet.id,
        contaminated_share=r(share, 4),
    )
    return True


# ------------------------------------------------------------------------- morphometry


def basin_length(model: Model, mask: Array, outlet: Outlet) -> float:
    """Longest straight-line distance (m) from the outlet to any cell of the catchment."""
    cells = np.flatnonzero(mask)
    x, y = model.grid.xy(cells)
    return float(model.grid.distance(outlet.x, outlet.y, x, y).max()) if cells.size else 0.0


def morphometry(
    model: Model,
    z: Array,
    mask: Array,
    outlet: Outlet,
    *,
    perimeter_km: float | None,
    net: network.Network | None,
    lfp: network.FlowPath,
    tan_b: Array,
    threshold_km2: float,
    report: Report,
) -> dict[str, Any]:
    """Morphometric parameters of one catchment (definitions: research note 3.11)."""
    area = float(model.cell_km2[mask].sum())
    zs = z.ravel()[mask]
    weights = model.cell_km2[mask]
    zmin, zmax = float(zs.min()), float(zs.max())
    relief = zmax - zmin
    lb_km = basin_length(model, mask, outlet) / 1000
    hi, curve = network.hypsometry(zs, weights)
    slope_deg = np.degrees(np.arctan(tan_b.ravel()[mask]))
    out: dict[str, Any] = {
        "outlet": outlet.id,
        "area_km2": r(area),
        "perimeter_km": r(perimeter_km),
        "basin_length_km": r(lb_km),
        "longest_flow_path_km": r(lfp.channel_m / 1000),
        "longest_flow_path_d8_km": r(lfp.length_m / 1000),
        "elevation_min_m": r(zmin, 1),
        "elevation_max_m": r(zmax, 1),
        "elevation_mean_m": r(network.weighted_mean(zs, weights), 1),
        "relief_m": r(relief, 1),
        "relief_ratio": r(relief / (lb_km * 1000)) if lb_km else None,
        "hypsometric_integral": r(hi),
        "mean_slope_deg": r(network.weighted_mean(slope_deg, weights), 2),
        "form_factor": r(area / lb_km**2) if lb_km else None,
        "elongation_ratio": r(2 * math.sqrt(area / math.pi) / lb_km) if lb_km else None,
    }
    if perimeter_km:
        out["circularity_ratio"] = r(4 * math.pi * area / perimeter_km**2)
        out["compactness_coefficient"] = r(perimeter_km / (2 * math.sqrt(math.pi * area)))
    if net is not None and net.links:
        total_km = sum(link.length_m for link in net.links) / 1000
        stats, ratios = network.horton_stats(net)
        dd = total_km / area if area else None
        out.update(
            {
                "stream_threshold_km2": threshold_km2,
                "stream_length_km": r(total_km),
                "drainage_density_km_per_km2": r(dd),
                "stream_frequency_per_km2": r(sum(s.streams for s in stats) / area)
                if area
                else None,
                "constant_of_channel_maintenance_km2_per_km": r(1 / dd) if dd else None,
                "length_of_overland_flow_km": r(1 / (2 * dd)) if dd else None,
                "max_strahler_order": max(s.order for s in stats),
                "mean_bifurcation_ratio": r(ratios["mean_bifurcation_ratio"]),
                "bifurcation_ratio_regression": r(ratios["bifurcation_ratio_regression"]),
                "mean_length_ratio": r(ratios["mean_length_ratio"]),
            }
        )
        report.data.setdefault("orders_by_outlet", {})[str(outlet.id)] = [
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
        ]
    tc = network.kirpich_minutes(lfp.channel_m, lfp.slope)
    out["kirpich_tc_min"] = r(tc, 1)
    report.data.setdefault("hypsometric_curve", {})[str(outlet.id)] = curve
    if tc is not None and (area > 1.0 or not 0.03 <= lfp.slope <= 0.10):
        report.warn(
            "kirpich_out_of_range",
            f"Kirpich's (1940) time of concentration ({tc:.0f} min) is given for reference only: "
            f"the formula was fitted on small agricultural catchments (about 0.5-45 ha, slopes "
            f"3-10 %); this one is {area:.3g} km² with a {lfp.slope:.1%} flow-path slope.",
            "info",
            outlet=outlet.id,
        )
    return out


def perimeter_note(report: Report) -> None:
    """Add the definitions of the morphometric quantities to the report."""
    report.data["definitions"] = {
        "area": "sum of cell areas (planimetric in a projected CRS, ellipsoidal in a "
        "geographic one)",
        "perimeter": "catchment polygon simplified by one cell to remove raster stair-steps",
        "basin_length": "longest straight line from the outlet to any cell of the catchment",
        "longest_flow_path": "longest D8 path from the divide to the outlet (cell centres), "
        "without D8 stair-steps (Douglas-Peucker at one cell); _d8 is the raw D8 length",
        "hypsometric_integral": "(mean - min) / (max - min) elevation (Pike & Wilson 1971)",
        "mean_slope": "area-weighted Horn (1981) slope",
        "stream_order": "Strahler (1957) streams; Horton ratios from stream counts and lengths",
    }
