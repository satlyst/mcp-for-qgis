# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Everything derived from one D8 flow model: streams, orders, catchments, paths, HAND.

Definitions are those of the research note (docs/research/hydrology-toolset-research.md,
section 3). In particular:

- A **link** is the run of stream cells from a channel head or confluence to the next
  confluence or outlet. Its line ends at the confluence point, so lines connect.
- **Strahler** (1957), **Shreve** (1966) and **Hack** (1957) orders are computed per link.
  Hack's main stream follows the inflow with the larger contributing area.
- **Longest flow path:** the longest D8 path from the divide to the outlet (cell centre to cell
  centre). **Main stem:** from the outlet upstream along the largest contributing area.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from mcp_for_qgis_host.hydro.flow import (
    FlowDirections,
    Topology,
    accumulate,
    neighbour,
    propagate_up,
    step_to_receiver,
)
from mcp_for_qgis_host.hydro.grid import Array, Grid
from mcp_for_qgis_protocol import ToolError

# ---------------------------------------------------------------------------- donors


@dataclass
class Donors:
    """For each cell, the cells that drain directly into it (compressed sparse rows)."""

    start: Array
    cells: Array

    def of(self, i: int) -> Array:
        """The donors of cell ``i``."""
        return self.cells[self.start[i] : self.start[i + 1]]


def donors(rcv: Array) -> Donors:
    """Donor lists of every cell from the receiver array."""
    has = np.flatnonzero(rcv >= 0)
    order = has[np.argsort(rcv[has], kind="stable")]
    counts = np.bincount(rcv[has], minlength=rcv.size)
    start = np.zeros(rcv.size + 1, dtype=np.int64)
    np.cumsum(counts, out=start[1:])
    return Donors(start, order)


# --------------------------------------------------------------------------- streams


@dataclass
class Link:
    """One stream link, upstream to downstream."""

    id: int
    cells: Array  # flat indices, upstream first
    down: int  # downstream link id, -1 at an outlet
    joins: bool  # the line continues to the confluence cell of ``down``
    strahler: int = 0
    shreve: int = 0
    hack: int = 0
    stream: int = 0  # Strahler stream (chain of links of one order) id
    length_m: float = 0.0
    area_km2: float = 0.0
    up: list[int] = field(default_factory=list)


@dataclass
class Network:
    """A stream network: links in upstream-to-downstream order and per-order statistics."""

    links: list[Link]
    stream_mask: Array
    link_of: Array  # link id per cell (-1 off the network)
    outlets: list[int]  # link ids of outlet links

    def by_id(self) -> dict[int, Link]:
        """Links keyed by id."""
        return {link.id: link for link in self.links}


def extract_network(
    fd: FlowDirections,
    topo: Topology,
    area_km2: Array,
    threshold_km2: float,
    grid: Grid,
    *,
    region: Array | None = None,
) -> Network:
    """Channels where the contributing area reaches ``threshold_km2``, split into links.

    Args:
        fd: D8 directions.
        topo: Their topology.
        area_km2: Contributing area per cell (km², including the cell).
        threshold_km2: Channel-initiation area.
        grid: Grid geometry (for lengths).
        region: Optional flat mask; only stream cells inside it are kept (e.g. a catchment).
    """
    rcv = fd.rcv
    stream = (area_km2 >= threshold_km2) & fd.valid.ravel()
    if region is not None:
        stream &= region
    has = (rcv >= 0) & stream
    tgt = np.where(has, rcv, 0)
    to_stream = has & stream[tgt]
    n_in = np.bincount(rcv[to_stream], minlength=rcv.size)
    start = stream & (n_in != 1)
    link_of = np.full(rcv.size, -1, dtype=np.int64)
    starts = np.flatnonzero(start)
    starts = starts[np.argsort(topo.rank[starts], kind="stable")]
    link_of[starts] = np.arange(starts.size)
    for level in topo.levels:
        s = level[to_stream[level]]
        r = rcv[s]
        m = ~start[r]
        link_of[r[m]] = link_of[s[m]]
    cells = np.flatnonzero(stream)
    if cells.size == 0:  # no cell reaches the threshold: an empty network, not an error
        return Network([], stream, link_of, [])
    cells = cells[np.lexsort((topo.rank[cells], link_of[cells]))]
    bounds: Array = np.flatnonzero(np.diff(link_of[cells])) + 1
    groups = np.split(cells, bounds)
    step = step_to_receiver(fd, grid)
    links: list[Link] = []
    for lid, group in enumerate(groups):
        last = int(group[-1])
        r = int(rcv[last])
        joins = r >= 0 and bool(stream[r])
        down = int(link_of[r]) if joins else -1
        length = float(step[group[:-1]].sum()) + (float(step[last]) if joins else 0.0)
        links.append(Link(lid, group, down, joins, length_m=length, area_km2=float(area_km2[last])))
    for link in links:
        if link.down >= 0:
            links[link.down].up.append(link.id)
    _orders(links)
    outlets = [link.id for link in links if link.down < 0]
    return Network(links, stream, link_of, outlets)


def _orders(links: list[Link]) -> None:
    """Strahler, Shreve, Hack and Strahler-stream ids (links are upstream-first)."""
    for link in links:  # upstream first: every inflow is done before its receiver
        if not link.up:
            link.strahler, link.shreve = 1, 1
            continue
        orders = [links[u].strahler for u in link.up]
        top = max(orders)
        link.strahler = top + 1 if orders.count(top) >= 2 else top
        link.shreve = sum(links[u].shreve for u in link.up)
    for link in reversed(links):  # downstream first
        if link.down < 0:
            link.hack = 1
            continue
        down = links[link.down]
        main = max(down.up, key=lambda u: (links[u].area_km2, -u))
        link.hack = down.hack if link.id == main else down.hack + 1
    next_stream = 0
    for link in links:
        same = [u for u in link.up if links[u].strahler == link.strahler]
        if same:
            link.stream = links[same[0]].stream
        else:
            link.stream = next_stream
            next_stream += 1


def link_endpoints(link: Link, rcv: Array) -> tuple[int, int]:
    """Flat indices of a link's first cell and its downstream end point."""
    end = int(rcv[link.cells[-1]]) if link.joins else int(link.cells[-1])
    return int(link.cells[0]), end


@dataclass
class OrderStats:
    """Horton-Strahler statistics of one stream order."""

    order: int
    streams: int
    links: int
    length_km: float
    mean_length_km: float
    bifurcation_ratio: float | None
    length_ratio: float | None


def horton_stats(net: Network) -> tuple[list[OrderStats], dict[str, float | None]]:
    """Per-order counts and lengths of Strahler streams, and mean Horton ratios."""
    by_order: dict[int, dict[int, float]] = {}
    link_counts: dict[int, int] = {}
    for link in net.links:
        by_order.setdefault(link.strahler, {}).setdefault(link.stream, 0.0)
        by_order[link.strahler][link.stream] += link.length_m
        link_counts[link.strahler] = link_counts.get(link.strahler, 0) + 1
    orders = sorted(by_order)
    stats: list[OrderStats] = []
    for u in orders:
        streams = by_order[u]
        total = sum(streams.values()) / 1000
        stats.append(
            OrderStats(u, len(streams), link_counts[u], total, total / len(streams), None, None)
        )
    for a, b in itertools.pairwise(stats):
        a.bifurcation_ratio = a.streams / b.streams if b.streams else None
        b.length_ratio = b.mean_length_km / a.mean_length_km if a.mean_length_km else None
    rb = [s.bifurcation_ratio for s in stats if s.bifurcation_ratio]
    rl = [s.length_ratio for s in stats if s.length_ratio]
    summary: dict[str, float | None] = {
        "mean_bifurcation_ratio": sum(rb) / len(rb) if rb else None,
        "mean_length_ratio": sum(rl) / len(rl) if rl else None,
        "bifurcation_ratio_regression": _regression_ratio([(s.order, s.streams) for s in stats]),
    }
    return stats, summary


def _regression_ratio(points: list[tuple[int, int]]) -> float | None:
    """Rb from the slope of log10(N) against order (Horton's law of stream numbers)."""
    pts = [(u, math.log10(n)) for u, n in points if n > 0]
    if len(pts) < 2:
        return None
    mu = sum(u for u, _ in pts) / len(pts)
    mv = sum(v for _, v in pts) / len(pts)
    den = sum((u - mu) ** 2 for u, _ in pts)
    slope = sum((u - mu) * (v - mv) for u, v in pts) / den
    return float(10 ** (-slope))


def stream_drops(net: Network, z: Array, rcv: Array) -> dict[int, list[float]]:
    """Drop (m) of each Strahler stream, grouped by order (for drop analysis)."""
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    order: dict[int, int] = {}
    for link in net.links:  # upstream first
        start, end = link_endpoints(link, rcv)
        first.setdefault(link.stream, start)
        last[link.stream] = end
        order[link.stream] = link.strahler
    out: dict[int, list[float]] = {}
    for sid, o in order.items():
        out.setdefault(o, []).append(float(z[first[sid]] - z[last[sid]]))
    return out


def drop_test(drops: dict[int, list[float]]) -> tuple[float | None, int, int]:
    """Welch t statistic of first-order drops against higher-order drops (Tarboton 1991).

    Returns:
        ``(t, n_first, n_higher)``; ``t`` is ``None`` with fewer than two streams on a side.
    """
    a = drops.get(1, [])
    b = [d for o, ds in drops.items() if o > 1 for d in ds]
    if len(a) < 2 or len(b) < 2:
        return None, len(a), len(b)
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    va = sum((x - ma) ** 2 for x in a) / (len(a) - 1)
    vb = sum((x - mb) ** 2 for x in b) / (len(b) - 1)
    se = math.sqrt(va / len(a) + vb / len(b))
    if se == 0:
        return 0.0, len(a), len(b)
    return (ma - mb) / se, len(a), len(b)


# -------------------------------------------------------------------------- outlets


@dataclass
class Snap:
    """Where one outlet point was moved, and why it may be wrong."""

    index: int  # flat cell index
    distance_m: float
    area_km2: float
    original_area_km2: float
    alternatives: list[dict[str, float]] = field(default_factory=list)
    confluences: list[dict[str, Any]] = field(default_factory=list)


def snap_outlet(
    x: float,
    y: float,
    fd: FlowDirections,
    area_km2: Array,
    grid: Grid,
    *,
    radius_m: float,
    mode: str = "max_area",
    stream_km2: float = 0.0,
    expected_km2: float | None = None,
) -> Snap:
    """Move an outlet point onto the flow network.

    Modes: ``max_area`` (largest contributing area within the radius), ``nearest_stream``
    (nearest cell with at least ``stream_km2``) and ``expected_area`` (area closest to
    ``expected_km2`` by log ratio).

    Raises:
        ToolError: point outside the DEM, or no candidate cell within the radius.
    """
    cell = grid.cell_of(x, y)
    if cell is None or not fd.valid[cell]:
        raise ToolError(
            f"The outlet ({x:.6g}, {y:.6g}) is outside the DEM or on no-data.",
            code="invalid_arguments",
            hint="Check the point's CRS matches the DEM's, or extend the DEM.",
        )
    r0, c0 = cell
    here = r0 * grid.cols + c0
    reach_r = max(0, math.ceil(radius_m / float(grid.dy[r0])))
    reach_c = max(0, math.ceil(radius_m / float(grid.dx[r0])))
    r1, r2 = max(0, r0 - reach_r), min(grid.rows, r0 + reach_r + 1)
    c1, c2 = max(0, c0 - reach_c), min(grid.cols, c0 + reach_c + 1)
    rr, cc = np.mgrid[r1:r2, c1:c2]
    idx = (rr * grid.cols + cc).ravel()
    idx = idx[fd.valid.ravel()[idx]]
    px, py = grid.xy(here)
    cx, cy = grid.xy(idx)
    dist = grid.distance(float(px), float(py), cx, cy)
    inside = dist <= radius_m + 1e-9
    idx, dist = idx[inside], dist[inside]
    areas = area_km2[idx]
    if mode == "max_area":
        pick = int(np.lexsort((dist, -areas))[0])
    elif mode == "nearest_stream":
        on = np.flatnonzero(areas >= stream_km2)
        if not on.size:
            raise ToolError(
                f"No stream cell (≥ {stream_km2:g} km²) within {radius_m:g} m of the outlet.",
                code="not_found",
                hint="Increase SNAP_RADIUS or lower the stream threshold.",
            )
        pick = int(on[np.lexsort((-areas[on], dist[on]))[0]])
    elif mode == "expected_area":
        if not expected_km2 or expected_km2 <= 0:
            raise ToolError(
                "expected_area mode needs a positive expected area (km²).", code="invalid_arguments"
            )
        score = np.abs(np.log(np.maximum(areas, 1e-12) / expected_km2))
        pick = int(np.lexsort((dist, score))[0])
    else:
        raise ToolError(f"Unknown snap mode '{mode}'.", code="invalid_arguments")
    chosen = int(idx[pick])
    snap = Snap(chosen, float(dist[pick]), float(areas[pick]), float(area_km2[here]))
    window = set(idx.tolist())
    downstream: list[int] = []
    cur = chosen
    while cur >= 0 and cur in window:
        downstream.append(cur)
        cur = int(fd.rcv[cur])
    # other rivers in the radius that are clearly larger and not the chosen cell's own channel
    larger = np.flatnonzero(
        (areas >= max(stream_km2, snap.area_km2 * 1.5)) & ~np.isin(idx, downstream)
    )
    for j in larger[np.argsort(-areas[larger])][:5]:
        ax, ay = grid.xy(int(idx[j]))
        snap.alternatives.append(
            {
                "x": float(ax),
                "y": float(ay),
                "area_km2": float(areas[j]),
                "distance_m": float(dist[j]),
            }
        )
    # confluences of two significant inflows (each >= 10 % of the chosen area) in the radius
    significant = max(stream_km2, 0.1 * snap.area_km2)
    rcv_w = fd.rcv[idx]
    big = (areas >= significant) & (rcv_w >= 0)
    targets, counts = np.unique(rcv_w[big], return_counts=True)
    for t in targets[counts >= 2][:5]:
        inflows = sorted((float(area_km2[d]) for d in idx[big & (rcv_w == t)]), reverse=True)
        tx, ty = grid.xy(int(t))
        snap.confluences.append({"x": float(tx), "y": float(ty), "inflow_km2": inflows[:3]})
    return snap


# ------------------------------------------------------------------------ catchments


def label_catchments(fd: FlowDirections, topo: Topology, outlets: list[int]) -> Array:
    """Exclusive catchment labels (1..n in the order of ``outlets``; 0 = none).

    A cell takes the label of the first outlet downstream of it, so nested outlets give
    incremental subbasins that tile the area.
    """
    labels = np.zeros(fd.rcv.size, dtype=np.int64)
    keep = np.zeros(fd.rcv.size, bool)
    for n, cell in enumerate(outlets, start=1):
        if labels[cell]:
            raise ToolError(
                "Two outlets fall in the same cell.",
                code="invalid_arguments",
                hint="Remove the duplicate outlet or move one of them.",
            )
        labels[cell] = n
        keep[cell] = True
    return propagate_up(topo, fd.rcv, labels, keep | (labels > 0))


def outlet_tree(fd: FlowDirections, labels: Array, outlets: list[int]) -> list[int]:
    """For each outlet (by position), the position of the next outlet downstream, or -1."""
    out: list[int] = []
    for cell in outlets:
        r = int(fd.rcv[cell])
        out.append(int(labels[r]) - 1 if r >= 0 and labels[r] > 0 else -1)
    return out


# ------------------------------------------------------------------------ flow paths


def upstream_length(fd: FlowDirections, topo: Topology, grid: Grid) -> Array:
    """Longest D8 distance (m) from the divide to each cell."""
    step = step_to_receiver(fd, grid)
    length = np.zeros(fd.rcv.size)
    for level in topo.levels:
        r = fd.rcv[level]
        m = r >= 0
        np.maximum.at(length, r[m], length[level[m]] + step[level[m]])
    return length


def downstream_length(
    fd: FlowDirections, topo: Topology, grid: Grid, stop: Array | None = None
) -> Array:
    """D8 distance (m) from each cell down to where water leaves the grid, or to ``stop``."""
    step = step_to_receiver(fd, grid)
    length = np.zeros(fd.rcv.size)
    for level in reversed(topo.levels):
        r = fd.rcv[level]
        m = r >= 0
        if stop is not None:
            m &= ~stop[level]
        length[level[m]] = length[r[m]] + step[level[m]]
    return length


def trace_up(start: int, dn: Donors, score: Array, region: Array | None = None) -> list[int]:
    """Path from ``start`` upstream, at each cell to the donor with the highest score.

    Returns cells from the upstream end down to ``start``.
    """
    path = [start]
    cur = start
    while True:
        ds = dn.of(cur)
        if region is not None and ds.size:
            ds = ds[region[ds]]
        if not ds.size:
            break
        cur = int(ds[np.argmax(score[ds])])
        path.append(cur)
    path.reverse()
    return path


@dataclass
class FlowPath:
    """A D8 path with its geometry and longitudinal profile."""

    cells: list[int]
    length_m: float
    z_start: float
    z_end: float
    straight_m: float
    profile: list[tuple[float, float]]  # (distance from the upstream end in m, elevation m)
    smoothed_m: float = 0.0  # length without D8 stair-steps (see ``smoothed_length``)

    @property
    def drop_m(self) -> float:
        """Elevation drop (m) from the upstream end to the downstream end."""
        return self.z_start - self.z_end

    @property
    def channel_m(self) -> float:
        """The length used for slope and sinuosity: without D8 stair-steps when known."""
        return self.smoothed_m or self.length_m

    @property
    def slope(self) -> float:
        """Mean slope (m/m): drop over the de-stepped length."""
        return self.drop_m / self.channel_m if self.channel_m else 0.0

    @property
    def sinuosity(self) -> float:
        """De-stepped length over the straight-line distance."""
        return self.channel_m / self.straight_m if self.straight_m else 1.0


def make_path(
    cells: list[int], fd: FlowDirections, z: Array, grid: Grid, points: int = 101
) -> FlowPath:
    """Measure a path given as cells, upstream first."""
    step = step_to_receiver(fd, grid)
    arr: Any = np.asarray(cells, dtype=np.int64)
    seg = step[arr[:-1]] if arr.size > 1 else np.zeros(0)
    dist = np.concatenate([[0.0], np.cumsum(seg)])
    x, y = grid.xy(arr)
    straight = float(
        grid.distance(float(x[0]), float(y[0]), np.array([x[-1]]), np.array([y[-1]]))[0]
    )
    zs = z.ravel()[arr]
    pick = np.unique(np.linspace(0, arr.size - 1, min(points, arr.size)).round().astype(int))
    profile = [(round(float(dist[i]), 1), round(float(zs[i]), 2)) for i in pick]
    return FlowPath(
        cells,
        float(dist[-1]),
        float(zs[0]),
        float(zs[-1]),
        straight,
        profile,
        smoothed_length(grid, arr),
    )


def smoothed_length(grid: Grid, cells: list[int] | Array) -> float:
    """Length (m) of a D8 path after removing its stair-steps.

    The cell-centre polyline is simplified with Douglas-Peucker at a tolerance of one cell,
    then measured. D8 paths turn in 45° steps and run about 5 % longer than the channel they
    follow; on the Mandakini this gives 81.0 km against 85.2 km (D8) and ≈ 81 km published.
    """
    arr: Any = np.asarray(cells, dtype=np.int64)
    if arr.size < 2:
        return 0.0
    x, y = grid.xy(arr)
    tol = min(abs(grid.transform[1]), abs(grid.transform[5]))
    keep = _douglas_peucker(np.asarray(x, float), np.asarray(y, float), tol)
    xs, ys = x[keep], y[keep]
    if not grid.geographic:
        return float(np.hypot(np.diff(xs), np.diff(ys)).sum() * grid.unit)
    return float(
        sum(
            grid.distance(float(xs[i]), float(ys[i]), np.array([xs[i + 1]]), np.array([ys[i + 1]]))[
                0
            ]
            for i in range(xs.size - 1)
        )
    )


def _douglas_peucker(x: Array, y: Array, tol: float) -> Array:
    """Indices of the vertices Douglas-Peucker keeps (iterative, endpoints always kept)."""
    keep = np.zeros(x.size, bool)
    keep[0] = keep[-1] = True
    stack = [(0, x.size - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        dx, dy = x[b] - x[a], y[b] - y[a]
        norm = math.hypot(dx, dy)
        px, py = x[a + 1 : b] - x[a], y[a + 1 : b] - y[a]
        d = np.abs(dx * py - dy * px) / norm if norm else np.hypot(px, py)
        i = int(np.argmax(d))
        if d[i] > tol:
            m = a + 1 + i
            keep[m] = True
            stack += [(a, m), (m, b)]
    return np.flatnonzero(keep)


# ------------------------------------------------------------------------ HAND


def hand(
    fd: FlowDirections, topo: Topology, z: Array, stream: Array, grid: Grid
) -> tuple[Array, Array, Array]:
    """Height above the nearest drainage (Rennó et al. 2008; Nobre et al. 2011).

    Returns:
        ``(hand_m, distance_m, reached)``: HAND and the D8 distance to the stream cell each
        cell drains to; ``reached`` is false where the path leaves the DEM first.
    """
    zf = z.ravel()
    drain_z = np.where(stream, zf, np.nan)
    drain_z = propagate_up(topo, fd.rcv, drain_z, stream)
    dist = downstream_length(fd, topo, grid, stop=stream)
    reached = np.isfinite(drain_z) & fd.valid.ravel()
    return zf - drain_z, dist, reached


# ---------------------------------------------------------------- terrain indices


def horn_slope(z: Array, valid: Array, grid: Grid) -> Array:
    """Slope as tan β from Horn's (1981) 3x3 finite differences, in metric units.

    Neighbours that are no-data or beyond the grid take the centre cell's elevation.
    """
    zc = np.where(valid, z, np.nan)

    def nb(k: int) -> Array:
        v = neighbour(zc, k, np.nan)
        return np.where(np.isfinite(v), v, zc)

    e, se, s, sw, w, nw, n, ne = (nb(k) for k in range(8))
    dx = grid.dx[:, None]
    dy = grid.dy[:, None]
    dzdx = ((ne + 2 * e + se) - (nw + 2 * w + sw)) / (8 * dx)
    dzdy = ((sw + 2 * s + se) - (nw + 2 * n + ne)) / (8 * dy)
    return np.hypot(dzdx, dzdy)


def terrain_indices(
    area_m2: Array, tan_b: Array, grid: Grid, min_tan: float = 0.001
) -> dict[str, Array]:
    """TWI, SPI and STI from contributing area (m²) and slope.

    Specific catchment area a = area / effective contour width (√cell area). tan β is floored
    at ``min_tan`` so flat cells stay finite.
    """
    width = np.sqrt(grid.cell_area()).ravel()
    a = area_m2 / width
    t = np.maximum(tan_b.ravel(), min_tan)
    sin_b = t / np.sqrt(1 + t * t)
    return {
        "twi": np.log(a / t),
        "spi": a * t,
        "sti": np.power(a / 22.13, 0.6) * np.power(sin_b / 0.0896, 1.3),
        "sca": a,
    }


# ------------------------------------------------------------------------ morphometry


def hypsometry(z: Array, area: Array) -> tuple[float, list[tuple[float, float]]]:
    """Hypsometric integral and curve (relative area above each relative height).

    The integral is the area-weighted elevation-relief ratio (Pike & Wilson 1971).
    """
    zmin, zmax = float(z.min()), float(z.max())
    total = float(area.sum())
    if zmax == zmin or total == 0:
        return 0.0, []
    mean = float((z * area).sum() / total)
    curve = []
    for i in range(11):
        h = i / 10
        level = zmin + h * (zmax - zmin)
        above = float(area[z >= level].sum()) / total if i else 1.0
        curve.append((h, round(above, 4)))
    return (mean - zmin) / (zmax - zmin), curve


def kirpich_minutes(length_m: float, slope: float) -> float | None:
    """Kirpich (1940) time of concentration in minutes (L in m, S in m/m)."""
    if length_m <= 0 or slope <= 0:
        return None
    return 0.0195 * length_m**0.77 * slope**-0.385


def weighted_mean(values: Array, weights: Array) -> float:
    """Weighted mean (NaN when the weights sum to zero)."""
    total = float(weights.sum())
    return float((values * weights).sum() / total) if total else float("nan")


def d8_area(fd: FlowDirections, topo: Topology, grid: Grid) -> Array:
    """D8 contributing area in km² (including each cell)."""
    weights = np.where(fd.valid, grid.cell_area(), 0.0).ravel() / 1e6
    return accumulate(topo, fd.rcv, weights)
