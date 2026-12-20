# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Opening CSV / delimited text files as point layers (or plain tables).

OGR opens a CSV as a table without geometry, so a file of gauges with ``lon``/``lat`` columns
could not be mapped (real-data test 08). QGIS's delimited-text provider can, given the right
columns, delimiter, decimal mark and CRS. This module works those out and says what it assumed.
"""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

DELIMITED_SUFFIXES = {".csv", ".tsv", ".txt"}
X_NAMES = ("lon", "long", "lng", "longitude", "x", "xcoord", "x_coord", "point_x", "easting",
           "east", "lon_dd", "longitude_dd")  # fmt: skip
Y_NAMES = ("lat", "latitude", "y", "ycoord", "y_coord", "point_y", "northing", "north",
           "lat_dd", "latitude_dd")  # fmt: skip
WKT_NAMES = ("wkt", "geom", "geometry", "the_geom", "wkt_geom", "shape")
_GEOGRAPHIC_HINT = re.compile(r"^(lon|lng|lat|long)", re.IGNORECASE)
_SAMPLE_ROWS = 2000


@dataclass
class DelimitedPlan:
    """How to open a delimited file."""

    uri: str
    x_field: str | None
    y_field: str | None
    wkt_field: str | None
    crs: str | None
    delimiter: str
    decimal_comma: bool


def is_delimited(path: str) -> bool:
    """True for local .csv/.tsv/.txt files."""
    return Path(path).suffix.lower() in DELIMITED_SUFFIXES and "|" not in path


def plan_delimited(
    path: str,
    *,
    x_field: str | None,
    y_field: str | None,
    wkt_field: str | None,
    crs: str | None,
    result: ToolResult[Any],
) -> DelimitedPlan:
    """Work out columns, delimiter, decimal mark and CRS for ``path``.

    Raises:
        ToolError: unknown columns, coordinates that fit no CRS guess, or a needed CRS missing.
    """
    text = _head(path)
    delimiter = _delimiter(path, text)
    rows = list(csv.reader(text.splitlines(), delimiter=delimiter))
    if not rows:
        raise ToolError(f"{path} is empty.", code="invalid_arguments")
    header = [h.strip() for h in rows[0]]
    body = rows[1:]
    lookup = {h.lower(): h for h in header}

    def pick(given: str | None, names: tuple[str, ...], role: str) -> str | None:
        if given:
            if given in header:
                return given
            if given.lower() in lookup:
                return lookup[given.lower()]
            raise ToolError(
                f"{Path(path).name} has no column '{given}' for {role}.",
                code="not_found",
                hint=f"Columns: {', '.join(header)}",
            )
        return next((lookup[n] for n in names if n in lookup), None)

    wkt = pick(wkt_field, WKT_NAMES, "WKT geometry")
    x = y = None
    if not wkt or x_field or y_field:
        x = pick(x_field, X_NAMES, "x / longitude")
        y = pick(y_field, Y_NAMES, "y / latitude")
        if (x is None) != (y is None):
            raise ToolError(
                f"Found only one coordinate column ({x or y}) in {Path(path).name}.",
                code="invalid_arguments",
                hint="Pass x_field and y_field.",
            )
        if x:
            wkt = None
    decimal_comma = False
    crs_out = crs
    if x and y:
        xs_raw = [r[header.index(x)] for r in body if len(r) > header.index(x)]
        ys_raw = [r[header.index(y)] for r in body if len(r) > header.index(y)]
        decimal_comma = delimiter != "," and any(re.fullmatch(r"-?\d+,\d+", v.strip())
                                                 for v in xs_raw[:50])  # fmt: skip
        xs = _numbers(xs_raw, decimal_comma)
        ys = _numbers(ys_raw, decimal_comma)
        bad = len(xs_raw) - len(xs)
        if bad:
            result.warn(
                "unparsed_coordinates",
                f"{bad} of the first {len(xs_raw)} rows have no numeric {x}/{y}; they will have "
                "no geometry.",
                Severity.WARNING,
                count=bad,
            )
        crs_out = _crs_for(xs, ys, x, y, crs=crs, result=result)
    elif wkt and not crs:
        raise ToolError(
            f"{Path(path).name} has WKT geometry in '{wkt}' but no CRS.",
            code="invalid_arguments",
            hint="Pass crs, e.g. EPSG:4326 for longitude/latitude.",
        )
    codes = _code_columns(header, body, skip={x, y, wkt})
    if codes:
        result.warn(
            "kept_as_text",
            f"Column(s) {', '.join(codes)} hold digits with leading zeros (codes such as "
            "'01234'), so they are kept as text: as numbers the zeros would be lost and joins "
            "on the code would fail.",
            Severity.INFO,
            columns=codes,
        )
    return DelimitedPlan(
        uri=_uri(
            path,
            delimiter=delimiter,
            x=x,
            y=y,
            wkt=wkt,
            crs=crs_out,
            decimal_comma=decimal_comma,
            text_fields=tuple(codes),
        ),
        x_field=x,
        y_field=y,
        wkt_field=wkt,
        crs=crs_out,
        delimiter=delimiter,
        decimal_comma=decimal_comma,
    )


def _head(path: str) -> str:
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        lines = []
        for _ in range(_SAMPLE_ROWS + 1):
            line = fh.readline()
            if not line:
                break
            lines.append(line)
    return "".join(lines)


def _delimiter(path: str, text: str) -> str:
    if path.lower().endswith(".tsv"):
        return "\t"
    first = text.splitlines()[0] if text else ""
    counts = {d: first.count(d) for d in (",", ";", "\t", "|")}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] else ","


def _numbers(values: list[str], decimal_comma: bool) -> list[float]:
    out = []
    for v in values:
        s = v.strip().replace(",", ".") if decimal_comma else v.strip()
        try:
            f = float(s)
        except ValueError:
            continue
        if math.isfinite(f):
            out.append(f)
    return out


def _crs_for(
    xs: list[float],
    ys: list[float],
    x: str,
    y: str,
    *,
    crs: str | None,
    result: ToolResult[Any],
) -> str:
    in_lonlat = bool(xs) and all(-180 <= v <= 180 for v in xs) and all(-90 <= v <= 90 for v in ys)
    swapped = bool(xs) and all(-90 <= v <= 90 for v in xs) and any(abs(v) > 90 for v in ys)
    if swapped and _GEOGRAPHIC_HINT.match(x):
        result.warn(
            "lat_lon_swapped",
            f"'{y}' has values beyond ±90 but '{x}' fits latitudes: the columns look swapped. "
            f"Pass x_field='{y}', y_field='{x}' if so.",
            Severity.CRITICAL,
        )
    if crs:
        return crs
    if in_lonlat and (_GEOGRAPHIC_HINT.match(x) or _GEOGRAPHIC_HINT.match(y) or x.lower() == "x"):
        result.warn(
            "crs_assumed",
            f"No CRS given; '{x}'/'{y}' look like longitude/latitude, so EPSG:4326 was assumed. "
            "Pass crs if the coordinates use another datum or projection.",
            Severity.INFO,
        )
        return "EPSG:4326"
    raise ToolError(
        f"The coordinates in '{x}'/'{y}' are not longitude/latitude"
        + (f" (x {min(xs):g} to {max(xs):g}, y {min(ys):g} to {max(ys):g})" if xs else "")
        + ", so their CRS cannot be guessed.",
        code="invalid_arguments",
        hint="Pass crs, e.g. EPSG:32644 for UTM zone 44N.",
    )


def _code_columns(header: list[str], body: list[list[str]], *, skip: set[str | None]) -> list[str]:
    """Columns of digit strings where some start with 0 ("01234"): codes, not numbers.

    QGIS's type detection reads them as integers and drops the zeros (audit 2026-12-12).
    """
    found = []
    for index, name in enumerate(header):
        if not name or name in skip:
            continue
        values = [r[index].strip() for r in body if len(r) > index and r[index].strip()]
        if (
            values
            and all(v.isdigit() for v in values)
            and any(len(v) > 1 and v.startswith("0") for v in values)
        ):
            found.append(name)
    return found


def _uri(
    path: str,
    *,
    text_fields: tuple[str, ...] = (),
    delimiter: str,
    x: str | None,
    y: str | None,
    wkt: str | None,
    crs: str | None,
    decimal_comma: bool,
) -> str:
    from qgis.PyQt.QtCore import QUrl, QUrlQuery

    url = QUrl.fromLocalFile(path)
    query = QUrlQuery()
    query.addQueryItem("type", "csv")
    query.addQueryItem("delimiter", "\\t" if delimiter == "\t" else delimiter)
    query.addQueryItem("detectTypes", "yes")
    query.addQueryItem("trimFields", "yes")
    if decimal_comma:
        query.addQueryItem("decimalPoint", ",")
    if x and y:
        query.addQueryItem("xField", x)
        query.addQueryItem("yField", y)
    elif wkt:
        query.addQueryItem("wktField", wkt)
    else:
        query.addQueryItem("geomType", "none")
    if crs and (x or wkt):
        query.addQueryItem("crs", crs)
    for name in text_fields:
        query.addQueryItem("field", f"{name}:text")
    url.setQuery(query)
    return str(url.toString())
