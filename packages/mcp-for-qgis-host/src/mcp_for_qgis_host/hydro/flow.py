# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Flow routing: DEM conditioning, D8 directions, topological order and flow accumulation.

Methods and conventions follow the research note (docs/research/hydrology-toolset-research.md):

- **Fill:** priority-flood with a plain queue for cells at or below the current level
  (Barnes, Lehman & Mulla 2014). Depressions become exact flats, which D8 resolves.
- **Breach:** hybrid breaching after Lindsay (2016). Each pit is drained by lowering the
  priority-flood path to the outlet to a strictly decreasing profile. Breaches over the depth or
  length limit are abandoned, and those depressions are filled.
- **D8:** steepest descent (O'Callaghan & Mark 1984), ties to the first of E, SE, S, SW, W, NW,
  N, NE. Flats get convergent directions towards lower and away from higher terrain (Barnes,
  Lehman & Mulla 2014).
- **Accumulation:** D8, D∞ (Tarboton 1997) or MFD (Quinn et al. 1991, Freeman 1991 exponent).
  Contributing area includes the cell itself.

All per-cell arrays are flattened row-major (index = row * cols + col).
"""

from __future__ import annotations

import heapq
import math
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from mcp_for_qgis_host.hydro.grid import DIAGONAL, OFFSETS, Array, Grid
from mcp_for_qgis_protocol import ToolError

#: D8 codes: the ESRI convention (powers of two from east, clockwise); 0 = no downslope cell.
ESRI_CODES = tuple(2**k for k in range(8))
#: Other encodings, as value -> direction index k (E, SE, S, SW, W, NW, N, NE).
ENCODINGS: dict[str, dict[int, int]] = {
    "esri": {2**k: k for k in range(8)},
    "grass": {g: (8 - g) % 8 for g in range(1, 9)},  # 1 NE ... counter-clockwise ... 8 E
    "taudem": {t: (9 - t) % 8 for t in range(1, 9)},  # 1 E, 2 NE, ... counter-clockwise
}
BREACH_STEP = 1e-6  # metres; the drop per cell along a breach channel (float64 output)


class Cancelled(Exception):  # noqa: N818 - a signal, not an error
    """The user cancelled the run."""


class Monitor:
    """Progress reporting and cancellation for long loops.

    Args:
        progress: Called with a percentage (0-100); may be ``None``.
        cancelled: Returns true when the user cancelled; may be ``None``.
        start: Percentage at the start of this monitor's range.
        end: Percentage at the end of this monitor's range.
    """

    def __init__(
        self,
        progress: Callable[[float], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        start: float = 0.0,
        end: float = 100.0,
    ) -> None:
        self.progress, self.cancelled, self.start, self.end = progress, cancelled, start, end

    def __call__(self, fraction: float) -> None:
        """Report ``fraction`` (0-1) of this range done; raise ``Cancelled`` if cancelled."""
        if self.cancelled is not None and self.cancelled():
            raise Cancelled
        if self.progress is not None:
            self.progress(self.start + (self.end - self.start) * min(max(fraction, 0.0), 1.0))

    def part(self, a: float, b: float) -> Monitor:
        """A monitor for the fraction ``a``..``b`` of this one's range."""
        span = self.end - self.start
        return Monitor(self.progress, self.cancelled, self.start + span * a, self.start + span * b)


# ------------------------------------------------------------------------------ neighbours


def neighbour(values: Array, k: int, fill: Any) -> Array:
    """The value of each cell's neighbour in direction ``k`` (``fill`` beyond the grid)."""
    dr, dc = OFFSETS[k]
    rows, cols = values.shape
    padded = np.pad(values, 1, constant_values=fill)
    return padded[1 + dr : 1 + dr + rows, 1 + dc : 1 + dc + cols]


def boundary_cells(valid: Array) -> Array:
    """Valid cells on the grid edge or next to no-data: water can leave the DEM there."""
    out = np.zeros(valid.shape, bool)
    for k in range(8):
        out |= ~neighbour(valid, k, False)
    return out & valid


def _padded_offsets(cols: int) -> list[int]:
    width = cols + 2
    return [dr * width + dc for dr, dc in OFFSETS]


def _pad_index(valid: Array) -> tuple[Array, Array]:
    """Flat indices of valid cells in a one-cell padded grid, and the padded validity."""
    pv = np.pad(valid, 1, constant_values=False)
    return pv.ravel(), pv


# ---------------------------------------------------------------------------- conditioning


@dataclass
class ConditionReport:
    """What conditioning changed (all depths in metres)."""

    method: str
    pits_breached: int = 0
    breaches_abandoned: int = 0
    cells_lowered: int = 0
    max_breach_depth: float = 0.0
    longest_breach_cells: int = 0
    cells_raised: int = 0
    max_fill_depth: float = 0.0
    fill_volume_m3: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def condition(
    z: Array,
    valid: Array,
    grid: Grid,
    *,
    method: str = "breach",
    max_breach_depth: float = 0.0,
    max_breach_length: float = 0.0,
    monitor: Monitor | None = None,
) -> tuple[Array, ConditionReport]:
    """Remove depressions so that every cell drains to the DEM's boundary.

    Args:
        z: Elevations (metres), shape ``(rows, cols)``.
        valid: Validity mask.
        grid: Grid geometry.
        method: ``breach`` (Lindsay 2016 hybrid: breach, then fill what could not be
            breached) or ``fill``.
        max_breach_depth: Metres; deeper breaches are abandoned and filled (0 = no limit).
        max_breach_length: Metres; longer breaches are abandoned and filled (0 = no limit).
        monitor: Progress and cancellation.

    Returns:
        The conditioned elevations (float64) and a report.
    """
    mon = monitor or Monitor()
    report = ConditionReport(method)
    out = np.where(valid, z, np.nan).astype(np.float64)
    if method == "breach":
        # 0 cells means "no limit" to _breach, so a positive limit shorter than a cell is 1 cell
        max_cells = (
            max(1, int(max_breach_length / grid.nominal_cell)) if max_breach_length > 0 else 0
        )
        _breach(
            out,
            valid,
            report,
            max_depth=max_breach_depth,
            max_cells=max_cells,
            mon=mon.part(0, 0.6),
        )
        lowered = valid & (out < z)
        report.cells_lowered = int(lowered.sum())
        if report.breaches_abandoned:
            _fill(out, valid, mon.part(0.6, 1.0))
    elif method == "fill":
        _fill(out, valid, mon)
    else:
        raise ToolError(f"Unknown conditioning method '{method}'.", code="invalid_arguments")
    raised = valid & (out > z)
    depth = np.where(raised, out - z, 0.0)
    report.cells_raised = int(raised.sum())
    report.max_fill_depth = float(depth.max()) if depth.size else 0.0
    report.fill_volume_m3 = float((depth * grid.cell_area()).sum())
    return out, report


def _seeds(pv: Array) -> list[int]:
    """Padded indices of valid cells with an invalid neighbour (the grid edge is padding)."""
    rows, cols = pv.shape
    inner = pv[1:-1, 1:-1]
    edge = np.zeros(inner.shape, bool)
    for dr, dc in OFFSETS:
        edge |= ~pv[1 + dr : 1 + dr + rows - 2, 1 + dc : 1 + dc + cols - 2]
    r, c = np.nonzero(edge & inner)
    return list(((r + 1) * cols + (c + 1)).tolist())


def _fill(z: Array, valid: Array, mon: Monitor) -> None:
    """Priority-flood fill in place (Barnes et al. 2014, Algorithm 2 with a plain queue)."""
    rows, cols = z.shape
    pz = np.pad(z, 1, constant_values=np.nan).ravel()
    flat_valid, pv = _pad_index(valid)
    zl: list[float] = pz.tolist()
    closed: list[bool] = (~flat_valid).tolist()
    offsets = _padded_offsets(cols)
    heap: list[tuple[float, int]] = []
    for i in _seeds(pv):
        closed[i] = True
        heap.append((zl[i], i))
    heapq.heapify(heap)
    pit: deque[int] = deque()
    pop, push = heapq.heappop, heapq.heappush
    total = max(int(valid.sum()), 1)
    done = 0
    while heap or pit:
        if pit:
            i = pit.popleft()
            level = zl[i]
        else:
            level, i = pop(heap)
        done += 1
        if done % 250_000 == 0:
            mon(done / total)
        for o in offsets:
            j = i + o
            if closed[j]:
                continue
            closed[j] = True
            if zl[j] <= level:
                zl[j] = level
                pit.append(j)
            else:
                push(heap, (zl[j], j))
    z[:] = np.asarray(zl).reshape(rows + 2, cols + 2)[1:-1, 1:-1]
    z[~valid] = np.nan


def _breach(
    z: Array,
    valid: Array,
    report: ConditionReport,
    *,
    max_depth: float,
    max_cells: int,
    mon: Monitor,
) -> None:
    """Breach every pit along its priority-flood path to the outlet (Lindsay 2016), in place.

    A pit is a cell with no lower neighbour and no equal, already-drained neighbour. Its path
    (the chain of cells through which the flood reached it) is lowered to a profile that
    falls by ``BREACH_STEP`` per cell until it meets lower ground.
    """
    rows, cols = z.shape
    pz = np.pad(z, 1, constant_values=np.nan).ravel()
    flat_valid, pv = _pad_index(valid)
    zl: list[float] = pz.tolist()
    ok: list[bool] = flat_valid.tolist()
    closed = [not v for v in ok]
    resolved = [False] * len(zl)
    back = [-1] * len(zl)
    offsets = _padded_offsets(cols)
    heap: list[tuple[float, int]] = []
    for i in _seeds(pv):
        closed[i] = True
        resolved[i] = True
        heap.append((zl[i], i))
    heapq.heapify(heap)
    pop, push = heapq.heappop, heapq.heappush
    total = max(int(valid.sum()), 1)
    done = 0
    while heap:
        _, i = pop(heap)
        done += 1
        if done % 250_000 == 0:
            mon(done / total)
        if not resolved[i]:
            zi = zl[i]
            drains = False
            for o in offsets:
                j = i + o
                if ok[j] and (zl[j] < zi or (zl[j] == zi and resolved[j])):
                    drains = True
                    break
            if not drains:
                drains = _breach_path(
                    zl, back, i, max_depth=max_depth, max_cells=max_cells, report=report
                )
            resolved[i] = drains
        for o in offsets:
            j = i + o
            if closed[j]:
                continue
            closed[j] = True
            back[j] = i
            push(heap, (zl[j], j))
    z[:] = np.asarray(zl).reshape(rows + 2, cols + 2)[1:-1, 1:-1]
    z[~valid] = np.nan


def _breach_path(
    zl: list[float],
    back: list[int],
    pit: int,
    *,
    max_depth: float,
    max_cells: int,
    report: ConditionReport,
) -> bool:
    """Lower the flood path from ``pit``; False (and nothing changed) if over a limit."""
    target = zl[pit]
    cur = back[pit]
    path: list[tuple[int, float]] = []
    deepest = 0.0
    while cur >= 0:
        target -= BREACH_STEP
        if zl[cur] <= target:
            break
        deepest = max(deepest, zl[cur] - target)
        path.append((cur, target))
        if (max_depth and deepest > max_depth) or (max_cells and len(path) > max_cells):
            report.breaches_abandoned += 1
            return False
        cur = back[cur]
    for cell, level in path:
        zl[cell] = level
    report.pits_breached += 1
    report.max_breach_depth = max(report.max_breach_depth, deepest)
    report.longest_breach_cells = max(report.longest_breach_cells, len(path))
    return True


# ------------------------------------------------------------------------------------ D8


@dataclass
class FlowDirections:
    """D8 flow directions.

    Attributes:
        k: Direction index per cell (0..7 = E, SE, S, SW, W, NW, N, NE; -1 = none).
        rcv: Flat index of each cell's receiver; -1 where water leaves the grid or stops.
        valid: Validity mask (rows, cols).
        sinks: Flat indices of interior cells with no outflow (undrained pits and flats).
        flats_resolved: Cells on flats that got a direction from the flat algorithm.
    """

    k: Array
    rcv: Array
    valid: Array
    sinks: Array
    flats_resolved: int = 0

    def codes(self, encoding: str = "esri") -> Array:
        """Direction codes in an encoding (0 = no downslope cell)."""
        table = {k: v for v, k in ENCODINGS[encoding].items()}
        lut = np.array([table[k] for k in range(8)] + [0], dtype=np.int32)
        return lut[np.where(self.k >= 0, self.k, 8)]


def d8_directions(z: Array, valid: Array, grid: Grid, mon: Monitor | None = None) -> FlowDirections:
    """Steepest-descent D8 directions, with flats resolved (Barnes, Lehman & Mulla 2014)."""
    mon = mon or Monitor()
    steps = grid.step_lengths()
    zn = np.where(valid, z, np.nan)
    best = np.zeros(z.shape)
    best_k = np.full(z.shape, -1, dtype=np.int8)
    with np.errstate(invalid="ignore"):
        for k in range(8):
            slope = (zn - neighbour(zn, k, np.nan)) / steps[k][:, None]
            better = slope > best  # NaN compares false: invalid neighbours never win
            best = np.where(better, slope, best)
            best_k = np.where(better, k, best_k)
    best_k[~valid] = -1
    mon(0.3)
    boundary = boundary_cells(valid)
    flats = valid & (best_k < 0) & ~boundary
    resolved = 0
    sinks: list[int] = []
    if flats.any():
        resolved, sinks = _resolve_flats(
            zn, valid, best_k, flats, steps=steps, mon=mon.part(0.3, 0.9)
        )
    return FlowDirections(
        best_k, receivers(best_k, valid), valid, np.asarray(sinks, dtype=np.int64), resolved
    )


def receivers(k: Array, valid: Array) -> Array:
    """Flat receiver index per cell from direction indices; -1 off the grid or into no-data."""
    rows, cols = k.shape
    r, c = np.indices(k.shape)
    dr = np.array([o[0] for o in OFFSETS] + [0])[np.where(k >= 0, k, 8)]
    dc = np.array([o[1] for o in OFFSETS] + [0])[np.where(k >= 0, k, 8)]
    rr, cc = r + dr, c + dc
    inside = (k >= 0) & valid & (rr >= 0) & (rr < rows) & (cc >= 0) & (cc < cols)
    idx = np.where(inside, rr * cols + cc, -1).ravel()
    target_ok = np.zeros(idx.shape, bool)
    target_ok[idx >= 0] = valid.ravel()[idx[idx >= 0]]
    return np.where(target_ok, idx, -1).astype(np.int64)


def _resolve_flats(
    z: Array, valid: Array, best_k: Array, flats: Array, *, steps: Array, mon: Monitor
) -> tuple[int, list[int]]:
    """Give every drainable flat cell a direction in place; return (resolved, sinks)."""
    cols = z.shape[1]
    width = cols + 2
    pz: list[float] = np.pad(z, 1, constant_values=np.nan).ravel().tolist()
    pflat: list[bool] = np.pad(flats, 1, constant_values=False).ravel().tolist()
    drains = valid & ~flats  # cells with a direction, or on the boundary (water leaves)
    pdrain: list[bool] = np.pad(drains, 1, constant_values=False).ravel().tolist()
    offsets = _padded_offsets(cols)
    step_rows: list[list[float]] = steps.T.tolist()  # per row, per direction
    seen: set[int] = set()
    resolved = 0
    sinks: list[int] = []
    starts = (
        (np.nonzero(flats.ravel())[0] // cols + 1) * width + np.nonzero(flats.ravel())[0] % cols + 1
    ).tolist()
    total = max(len(starts), 1)
    for n, start in enumerate(starts):
        if start in seen:
            continue
        if n % 5000 == 0:
            mon(n / total)
        level = pz[start]
        comp = [start]
        seen.add(start)
        lows: set[int] = set()
        highs: list[int] = []
        q = 0
        while q < len(comp):
            i = comp[q]
            q += 1
            higher = False
            for o in offsets:
                j = i + o
                zj = pz[j]
                if zj == level:
                    if pflat[j] and j not in seen:
                        seen.add(j)
                        comp.append(j)
                    elif pdrain[j]:
                        lows.add(j)
                elif zj > level:
                    higher = True
            if higher:
                highs.append(i)
        if not lows:
            sinks.extend(_unpad(i, width, cols) for i in comp)
            continue
        d_low = _bfs(list(lows), set(comp), offsets)
        d_high = _bfs(highs, set(comp), offsets) if highs else {}
        top = max(d_high.values()) if d_high else 0
        mask = {i: 2 * d_low[i] + (top - d_high[i] if d_high else 0) for i in comp}
        for i in lows:
            mask[i] = -1
        for i in comp:
            flat_i = _unpad(i, width, cols)
            row = flat_i // cols
            best, best_dir = 0.0, -1
            for k, o in enumerate(offsets):
                m = mask.get(i + o)
                if m is not None and m < mask[i]:
                    g = (mask[i] - m) / step_rows[row][k]
                    if g > best:
                        best, best_dir = g, k
            best_k.flat[flat_i] = best_dir
            resolved += 1
    return resolved, sinks


def _unpad(i: int, width: int, cols: int) -> int:
    r, c = divmod(i, width)
    return (r - 1) * cols + (c - 1)


def _bfs(sources: list[int], region: set[int], offsets: list[int]) -> dict[int, int]:
    """Breadth-first step counts from ``sources`` (distance 0) over ``region`` cells."""
    dist = dict.fromkeys(sources, 0)
    q = deque(sources)
    while q:
        i = q.popleft()
        d = dist[i] + 1
        for o in offsets:
            j = i + o
            if j in region and j not in dist:
                dist[j] = d
                q.append(j)
    return {i: dist[i] for i in region if i in dist}


def directions_from_codes(codes: Array, valid: Array, encoding: str = "esri") -> FlowDirections:
    """Read a D8 raster in a known encoding.

    Raises:
        ToolError: values that are not codes of the encoding.
    """
    table = ENCODINGS.get(encoding)
    if table is None:
        raise ToolError(f"Unknown D8 encoding '{encoding}'.", code="invalid_arguments")
    vals = np.abs(codes.astype(np.int64)) if encoding == "grass" else codes.astype(np.int64)
    k = np.full(codes.shape, -1, dtype=np.int8)
    for value, idx in table.items():
        k[valid & (vals == value)] = idx
    bad = valid & (k < 0) & (vals != 0)
    if bad.any():
        sample = sorted({int(v) for v in np.unique(codes[bad])[:6]})
        hint = {
            "esri": "ESRI codes are 1, 2, 4, ..., 128 (MCP for QGIS's hydro_flow writes them).",
            "grass": "GRASS r.watershed drainage codes are 1..8 (negative = flows out).",
            "taudem": "TauDEM D8 codes are 1..8 counter-clockwise from east.",
        }[encoding]
        raise ToolError(
            f"The direction raster has values that are not {encoding} D8 codes: {sample}.",
            code="invalid_arguments",
            hint=hint + " Set D8_ENCODING to match the raster, or pass a D8 raster.",
        )
    rcv = receivers(k, valid)
    interior = valid & ~boundary_cells(valid) & (k < 0)
    return FlowDirections(k, rcv, valid, np.flatnonzero(interior))


# ------------------------------------------------------------------------- topology


@dataclass
class Topology:
    """Cells in upstream-to-downstream order, in levels that can be processed vectorised.

    Every cell in a level drains only to cells in later levels.
    """

    levels: list[Array]
    rank: Array  # position of each cell in the order (-1 for invalid)

    @property
    def order(self) -> Array:
        """All cells, upstream first."""
        return np.concatenate(self.levels) if self.levels else np.zeros(0, np.int64)


def topology(rcv: Array, valid: Array, extra: Array | None = None) -> Topology:
    """Kahn's algorithm on the flow graph.

    Args:
        rcv: Receiver per cell (-1 none), or a 2-D array (cells x receivers) for D∞ / MFD.
        valid: Flat validity mask.
        extra: Unused (reserved).

    Raises:
        ToolError: the graph has a cycle (a corrupt direction raster).
    """
    n = valid.size
    flat_valid = valid.ravel()
    targets = rcv[rcv >= 0]
    indeg = np.bincount(targets, minlength=n)
    frontier = np.flatnonzero(flat_valid & (indeg == 0))
    levels: list[Array] = []
    count = 0
    multi = rcv.ndim == 2
    while frontier.size:
        levels.append(frontier)
        count += frontier.size
        nxt = rcv[frontier].ravel() if multi else rcv[frontier]
        nxt = nxt[nxt >= 0]
        if not nxt.size:
            break
        cells, hits = np.unique(nxt, return_counts=True)
        indeg[cells] -= hits
        frontier = cells[indeg[cells] == 0]
    if count != int(flat_valid.sum()):
        raise ToolError(
            "The flow directions contain a loop, so water never reaches an outlet.",
            code="invalid_arguments",
            hint="The direction raster is corrupt or in a different encoding (D8_ENCODING).",
        )
    rank = np.full(n, -1, dtype=np.int64)
    order = np.concatenate(levels) if levels else np.zeros(0, np.int64)
    rank[order] = np.arange(order.size)
    return Topology(levels, rank)


def accumulate(topo: Topology, rcv: Array, weights: Array, fractions: Array | None = None) -> Array:
    """Sum ``weights`` downstream (each cell includes itself).

    Args:
        topo: Topological levels of the same graph.
        rcv: Receivers (1-D for D8, or cells x receivers).
        weights: Per-cell contribution (flat).
        fractions: Share of the flow to each receiver (same shape as a 2-D ``rcv``).
    """
    acc = weights.astype(np.float64).copy()
    for level in topo.levels:
        if rcv.ndim == 1:
            r = rcv[level]
            m = r >= 0
            np.add.at(acc, r[m], acc[level[m]])
        else:
            share = acc[level]
            for j in range(rcv.shape[1]):
                r = rcv[level, j]
                m = r >= 0
                np.add.at(acc, r[m], share[m] * fractions[level[m], j])  # type: ignore[index]
    return acc


def propagate_down(topo: Topology, rcv: Array, flags: Array) -> Array:
    """OR a boolean flag downstream along single receivers (D8)."""
    out = flags.copy()
    for level in topo.levels:
        r = rcv[level]
        m = (r >= 0) & out[level]
        out[r[m]] = True
    return out


def propagate_up(topo: Topology, rcv: Array, values: Array, keep: Array) -> Array:
    """Copy values upstream: each cell without ``keep`` takes its receiver's value."""
    out = values.copy()
    for level in reversed(topo.levels):
        r = rcv[level]
        m = (r >= 0) & ~keep[level]
        out[level[m]] = out[r[m]]
    return out


def step_to_receiver(fd: FlowDirections, grid: Grid) -> Array:
    """Length in metres of each cell's D8 step to its receiver (0 where there is none)."""
    steps = grid.step_lengths()  # (8, rows)
    rows: Any = np.repeat(np.arange(grid.rows), grid.cols)
    k = fd.k.ravel().astype(np.int64)
    out = np.zeros(k.size)
    has = fd.rcv >= 0
    out[has] = steps[k[has], rows[has]]
    return out


def contamination(fd: FlowDirections, topo: Topology) -> Array:
    """Cells that may receive water from beyond the DEM edge or a no-data hole.

    Boundary cells that drain into the grid could be fed from outside it; everything
    downstream of them is marked.
    """
    seeds = (boundary_cells(fd.valid).ravel()) & (fd.rcv >= 0)
    return propagate_down(topo, fd.rcv, seeds)


# ------------------------------------------------------------------- D∞ and MFD routing


def dinf_receivers(z: Array, valid: Array, grid: Grid, fd: FlowDirections) -> tuple[Array, Array]:
    """D∞ (Tarboton 1997): two receivers per cell and the share of flow to each.

    Cells with no downslope facet (flats, boundary outlets) fall back to their D8 receiver.
    """
    cols = z.shape[1]
    zn = np.where(valid, z, np.nan)
    dx = grid.dx[:, None] * np.ones((1, cols))
    dy = grid.dy[:, None] * np.ones((1, cols))
    # facets: (cardinal k, diagonal k); cardinal spacing along the facet, then across it
    facets = ((0, 7), (6, 7), (6, 5), (4, 5), (4, 3), (2, 3), (2, 1), (0, 1))
    best_s = np.zeros(z.shape)
    best_f = np.full(z.shape, -1, dtype=np.int8)
    best_r = np.zeros(z.shape)
    with np.errstate(invalid="ignore", divide="ignore"):
        for f, (kc, kd) in enumerate(facets):
            d1, d2 = (dx, dy) if OFFSETS[kc][0] == 0 else (dy, dx)
            e1 = neighbour(zn, kc, np.nan)
            e2 = neighbour(zn, kd, np.nan)
            s1 = (zn - e1) / d1
            s2 = (e1 - e2) / d2
            r = np.arctan2(s2, s1)
            s = np.hypot(s1, s2)
            amax = np.arctan2(d2, d1)
            low = r < 0
            r = np.where(low, 0.0, r)
            s = np.where(low, s1, s)
            high = r > amax
            r = np.where(high, amax, r)
            s = np.where(high, (zn - e2) / np.hypot(d1, d2), s)
            better = (s > best_s) & np.isfinite(e1) & np.isfinite(e2)
            best_s = np.where(better, s, best_s)
            best_f = np.where(better, f, best_f)
            best_r = np.where(better, r / amax, best_r)
    rcv = np.full((z.size, 2), -1, dtype=np.int64)
    frac = np.zeros((z.size, 2), dtype=np.float32)
    flat_f = best_f.ravel()
    idx = np.arange(z.size)
    r_, c_ = np.divmod(idx, cols)
    for f, (kc, kd) in enumerate(facets):
        sel = flat_f == f
        if not sel.any():
            continue
        for j, k in enumerate((kc, kd)):
            dr, dc = OFFSETS[k]
            rcv[sel, j] = (r_[sel] + dr) * cols + (c_[sel] + dc)
        p = best_r.ravel()[sel]
        frac[sel, 0] = 1 - p
        frac[sel, 1] = p
    none = valid.ravel() & (flat_f < 0)
    rcv[none, 0] = fd.rcv[none]
    frac[none, 0] = 1.0
    frac[rcv < 0] = 0.0
    rcv[frac <= 0] = -1
    return rcv, frac


def mfd_receivers(
    z: Array, valid: Array, grid: Grid, fd: FlowDirections, exponent: float = 1.0
) -> tuple[Array, Array]:
    """MFD (Quinn et al. 1991): flow to every lower neighbour in proportion to L·tanβ^p.

    Contour lengths L are 0.5 (cardinal) and 0.354 (diagonal) cell widths. Cells with no lower
    neighbour fall back to their D8 receiver.
    """
    rows, cols = z.shape
    zn = np.where(valid, z, np.nan)
    steps = grid.step_lengths()
    weight = np.zeros((8, rows, cols))
    with np.errstate(invalid="ignore"):
        for k in range(8):
            tan = (zn - neighbour(zn, k, np.nan)) / steps[k][:, None]
            lc = 0.354 if DIAGONAL[k] else 0.5
            weight[k] = np.where(tan > 0, lc * np.power(np.where(tan > 0, tan, 0.0), exponent), 0.0)
    total = weight.sum(axis=0)
    idx = np.arange(z.size)
    r_, c_ = np.divmod(idx, cols)
    rcv = np.full((z.size, 8), -1, dtype=np.int64)
    frac = np.zeros((z.size, 8), dtype=np.float32)
    has = (total > 0).ravel()
    for k, (dr, dc) in enumerate(OFFSETS):
        w = weight[k].ravel()
        sel = has & (w > 0)
        rcv[sel, k] = (r_[sel] + dr) * cols + (c_[sel] + dc)
        frac[sel, k] = w[sel] / total.ravel()[sel]
    none = valid.ravel() & ~has
    rcv[none, 0] = fd.rcv[none]
    frac[none, 0] = np.where(fd.rcv[none] >= 0, 1.0, 0.0)
    rcv[frac <= 0] = -1
    return rcv, frac


def mean_cell_size(grid: Grid) -> float:
    """Mean of the row cell sizes (metres)."""
    return float(math.sqrt(float(np.mean(grid.area))))
