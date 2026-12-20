# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Raster grids for hydrology: reading, writing and cell geometry in metres.

A ``Grid`` knows the cell size and area of every row in metres, on the CRS's ellipsoid when the
raster is geographic, so thresholds, lengths and areas mean the same at any resolution and
latitude (research note section 3.1).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from mcp_for_qgis_protocol import ToolError

#: Neighbour offsets (row, column) in the order E, SE, S, SW, W, NW, N, NE. The D8 code of
#: neighbour k is ``2**k`` (the ESRI convention), and ties go to the lowest k.
OFFSETS: tuple[tuple[int, int], ...] = (
    (0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1),
)  # fmt: skip
DIAGONAL = (False, True, False, True, False, True, False, True)
MAX_CELLS = 50_000_000

Array = Any  # numpy arrays (numpy is untyped for mypy here)


@dataclass
class Grid:
    """Shape, georeferencing and metric cell geometry of a raster.

    Attributes:
        rows: Number of rows.
        cols: Number of columns.
        transform: GDAL geotransform (north-up only).
        wkt: CRS as WKT.
        geographic: True when the CRS is geographic (degrees).
        dx: Cell width in metres, per row (shape ``(rows,)``).
        dy: Cell height in metres, per row.
        dy_down: Distance in metres from each row's centre to the next row's centre.
        area: Cell area in m², per row.
    """

    rows: int
    cols: int
    transform: tuple[float, ...]
    wkt: str
    geographic: bool
    dx: Array
    dy: Array
    dy_down: Array
    area: Array
    ellipsoid: tuple[float, float] | None = None  # semi-major axis (m), flattening
    metadata: dict[str, str] = field(default_factory=dict)
    unit: float = 1.0  # metres per CRS unit (projected CRSs)

    @property
    def size(self) -> int:
        """Number of cells."""
        return self.rows * self.cols

    @property
    def nominal_cell(self) -> float:
        """Typical cell size in metres (geometric mean of width and height at mid-raster)."""
        mid = self.rows // 2
        return float(math.sqrt(self.dx[mid] * self.dy[mid]))

    def step_lengths(self) -> Array:
        """Distance in metres from each cell to its neighbour in each direction: (8, rows)."""
        out = np.zeros((8, self.rows))
        up = np.roll(self.dy_down, 1)  # distance to the row above
        up[0] = self.dy_down[0]
        down = self.dy_down
        for k, (dr, dc) in enumerate(OFFSETS):
            if dc == 0:
                out[k] = down if dr > 0 else up
            elif dr == 0:
                out[k] = self.dx
            else:
                dy = down if dr > 0 else up
                out[k] = np.hypot(self.dx, dy)
        return out

    def cell_area(self) -> Array:
        """Area of every cell in m², shape ``(rows, cols)``."""
        return np.repeat(self.area[:, None], self.cols, axis=1)

    def xy(self, index: Array) -> tuple[Array, Array]:
        """Map coordinates of the centres of flat cell indices."""
        r, c = np.divmod(np.asarray(index), self.cols)
        t = self.transform
        return t[0] + (c + 0.5) * t[1], t[3] + (r + 0.5) * t[5]

    def cell_of(self, x: float, y: float) -> tuple[int, int] | None:
        """Row and column of the cell containing a map point, or ``None`` outside."""
        t = self.transform
        c = math.floor((x - t[0]) / t[1])
        r = math.floor((y - t[3]) / t[5])
        if 0 <= r < self.rows and 0 <= c < self.cols:
            return r, c
        return None

    def distance(self, x0: float, y0: float, x: Array, y: Array) -> Array:
        """Straight-line distance in metres from one point to many (map coordinates).

        Planar for projected CRSs. For geographic CRSs it uses the ellipsoid's radii of curvature
        at the first point's latitude. That is accurate to well under 1 % for distances up to a
        few hundred kilometres.
        """
        if not self.geographic:
            return np.hypot(np.asarray(x) - x0, np.asarray(y) - y0) * self.unit
        a, f = self.ellipsoid or (6378137.0, 1 / 298.257223563)
        m, n = _radii(math.radians(y0), a, f)
        dx = np.radians(np.asarray(x) - x0) * n * math.cos(math.radians(y0))
        dy = np.radians(np.asarray(y) - y0) * m
        return np.hypot(dx, dy)


def _radii(phi: float | Array, a: float, f: float) -> tuple[Any, Any]:
    """Meridional (M) and prime-vertical (N) radii of curvature at latitude ``phi``."""
    e2 = f * (2 - f)
    s2 = np.sin(phi) ** 2
    w = np.sqrt(1 - e2 * s2)
    return a * (1 - e2) / w**3, a / w


def _authalic_q(phi: Array, e: float) -> Array:
    """q(φ) of the authalic latitude, used for the exact ellipsoidal area of a cell."""
    s = np.sin(phi)
    if e == 0:
        return 2 * s
    es = e * s
    return (1 - e * e) * (s / (1 - es * es) + np.log((1 + es) / (1 - es)) / (2 * e))


def make_grid(
    rows: int, cols: int, transform: tuple[float, ...], wkt: str, metadata: dict[str, str]
) -> Grid:
    """Build a ``Grid`` from a raster's size, geotransform and CRS."""
    from osgeo import osr

    if transform[2] != 0 or transform[4] != 0:
        raise ToolError(
            "The raster is rotated or sheared; hydrology needs a north-up grid.",
            code="invalid_arguments",
            hint="Warp it first (gdal:warpreproject) to a north-up grid.",
        )
    if rows * cols > MAX_CELLS:
        raise ToolError(
            f"The raster has {rows * cols:,} cells; the limit is {MAX_CELLS:,}.",
            code="too_large",
            hint="Clip the DEM to the area of interest (with a margin beyond the divides) or "
            "resample it to a coarser cell size.",
        )
    srs = osr.SpatialReference()
    if not wkt or srs.ImportFromWkt(wkt) != 0:
        raise ToolError(
            "The raster has no coordinate reference system, so its cells cannot be measured.",
            code="invalid_arguments",
            hint="Assign the correct CRS first (layers.set_crs), then run again.",
        )
    a = srs.GetSemiMajor()
    inv_f = srs.GetInvFlattening()
    f = 1 / inv_f if inv_f else 0.0
    geographic = bool(srs.IsGeographic())
    if geographic:
        lon_step = math.radians(abs(transform[1]))
        lat_step = math.radians(abs(transform[5]))
        top = math.radians(transform[3])
        sign = -1.0 if transform[5] < 0 else 1.0
        edges = top + sign * np.arange(rows + 1) * lat_step  # row boundary latitudes
        centres = (edges[:-1] + edges[1:]) / 2
        m, n = _radii(centres, a, f)
        dx = n * np.cos(centres) * lon_step
        dy = m * lat_step
        mb, _ = _radii(edges[1:-1], a, f)
        dy_down: Any = np.append(mb * lat_step, dy[-1])
        e = math.sqrt(f * (2 - f))
        q = _authalic_q(edges, e)  # includes the (1 - e²) factor
        area = np.abs(a * a * lon_step / 2 * (q[1:] - q[:-1]))
        grid = Grid(rows, cols, transform, wkt, True, dx, dy, dy_down, area, (a, f), metadata)
    else:
        unit = srs.GetLinearUnits() or 1.0
        dx = np.full(rows, abs(transform[1]) * unit)
        dy = np.full(rows, abs(transform[5]) * unit)
        grid = Grid(rows, cols, transform, wkt, False, dx, dy, dy.copy(), dx * dy, (a, f), metadata)
        grid.unit = unit
    return grid


def read_raster(path: str, *, band: int = 1) -> tuple[Array, Array, Grid]:
    """Read one band as float64 physical values with its validity mask and grid.

    The band's scale and offset are applied (``stored * scale + offset``), so a DEM stored as
    scaled integers reads in its real units.

    Returns:
        ``(values, valid, grid)``: no-data and non-finite cells are invalid.
    """
    from osgeo import gdal

    try:
        ds = gdal.Open(path)
    except RuntimeError as exc:
        raise ToolError(f"Cannot open raster '{path}': {exc}", code="invalid_arguments") from exc
    if ds is None:
        raise ToolError(f"Cannot open raster '{path}'.", code="invalid_arguments")
    if band > ds.RasterCount:
        raise ToolError(f"The raster has no band {band}.", code="invalid_arguments")
    grid = make_grid(
        ds.RasterYSize,
        ds.RasterXSize,
        tuple(ds.GetGeoTransform()),
        ds.GetProjection(),
        dict(ds.GetMetadata() or {}),
    )
    b = ds.GetRasterBand(band)
    values = b.ReadAsArray().astype(np.float64)
    valid = np.isfinite(values)
    nodata = b.GetNoDataValue()
    if nodata is not None:
        valid &= values != nodata  # no-data is a stored value: test it before scaling
    scale, offset = b.GetScale(), b.GetOffset()
    scale = 1.0 if scale in (None, 0) else float(scale)
    offset = 0.0 if offset is None else float(offset)
    if scale != 1.0 or offset != 0.0:
        values = values * scale + offset
    grid.metadata.update(b.GetMetadata() or {})
    return values, valid, grid


#: GDAL data type and no-data value per numpy kind written.
_TYPES = {"float64": (7, -9999.0), "float32": (6, -9999.0), "int32": (5, -1), "uint8": (1, 255)}


def write_raster(
    path: str,
    values: Array,
    valid: Array,
    grid: Grid,
    *,
    dtype: str = "float32",
    metadata: dict[str, str] | None = None,
    description: str = "",
) -> None:
    """Write one band (GeoTIFF unless the extension names another GDAL format).

    Invalid cells get the type's no-data value. Metadata items describe units and conventions.
    """
    from osgeo import gdal
    from qgis.core import QgsRasterFileWriter

    gdal_type, nodata = _TYPES[dtype]
    ext = Path(path).suffix.lstrip(".").lower()
    driver_name = QgsRasterFileWriter.driverForExtension(ext) or "GTiff"
    options = (
        ["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"] if driver_name == "GTiff" else []
    )
    if driver_name == "GTiff" and dtype.startswith("float"):
        options.append("PREDICTOR=3")
    driver = gdal.GetDriverByName(driver_name)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    ds = driver.Create(path, grid.cols, grid.rows, 1, gdal_type, options)
    if ds is None:
        raise ToolError(f"Cannot create raster '{path}'.", code="output_invalid")
    ds.SetGeoTransform(grid.transform)
    ds.SetProjection(grid.wkt)
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(nodata)
    data = np.where(valid, values, nodata).astype(dtype)
    band.WriteArray(data)
    if description:
        band.SetDescription(description)
    if metadata:
        ds.SetMetadata(metadata)
    band.FlushCache()
    ds = None
