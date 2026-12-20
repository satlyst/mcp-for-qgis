# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Mesh, point cloud and virtual layers: loading checks and descriptions.

Measured on QGIS 3.44 (docs/research/layer-kinds-research.md):

- Point clouds (PDAL provider) are indexed in the background into ``<name>.copc.laz`` next to
  the source. The layer is "valid" at once, but has no statistics and draws nothing until the
  index exists. In a read-only folder the index cannot be written: the layer stays valid and
  unusable, and the only message goes to stderr. Remote COPC statistics are computed from a
  sample (963,719 of 10.65 million points).
- Mesh result files attach through ``addDataset``, which only returns False on failure. The
  renderer defaults to the first group (usually "Bed Elevation") at the first time step, and
  ``datasetValue`` returns NaN for every point until the triangular mesh is built (normally on
  the first draw). 2DM meshes carry no CRS; DAT times are hours with no reference time.
- Virtual layers do no reprojection: a spatial join across CRSs returns 0 rows without an
  error. ``ST_Area`` on EPSG:4326 returns square degrees, ``ST_Area(geom, 1)`` returns NULL
  (no ellipsoid support), and errors are only in the provider's HTML message.
"""

from __future__ import annotations

import html
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_for_qgis_host.compat import enum_int
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

#: ASPRS LAS 1.4 standard point classes (64-255 are user definable).
ASPRS_CLASSES = {
    0: "never classified", 1: "unclassified", 2: "ground", 3: "low vegetation",
    4: "medium vegetation", 5: "high vegetation", 6: "building", 7: "low point (noise)",
    8: "reserved (model key-point in LAS 1.0-1.3)", 9: "water", 10: "rail", 11: "road surface",
    12: "reserved (overlap in LAS 1.0-1.3)", 13: "wire guard (shield)",
    14: "wire conductor (phase)", 15: "transmission tower", 16: "wire-structure connector",
    17: "bridge deck", 18: "high noise", 19: "overhead structure", 20: "ignored ground",
    21: "snow", 22: "temporal exclusion",
}  # fmt: skip
#: Mesh dataset locations (QgsMeshDatasetGroupMetadata.DataType order).
MESH_LOCATIONS = {0: "faces", 1: "vertices", 2: "volumes", 3: "edges"}
#: Rows scanned for all-NULL columns in a virtual layer.
NULL_SCAN_ROWS = 5000


# ----------------------------------------------------------------------------------------
# Descriptions
# ----------------------------------------------------------------------------------------


@dataclass
class MeshDatasetGroup:
    """One dataset group (a quantity such as depth or velocity) of a mesh."""

    index: int
    name: str
    type: str
    location: str
    steps: int
    first_time_h: float | None
    last_time_h: float | None
    minimum: float | None
    maximum: float | None


@dataclass
class MeshInfo:
    """Topology, datasets and times of a mesh layer."""

    vertex_count: int
    face_count: int
    edge_count: int
    reference_time: str | None
    datasets: list[MeshDatasetGroup] = field(default_factory=list)
    shown_scalar: str | None = None
    shown_vector: str | None = None


@dataclass
class PointClass:
    """A point classification code present in the cloud."""

    code: int
    name: str
    count: int | None


@dataclass
class PointCloudInfo:
    """Size, attributes, index and statistics of a point cloud layer."""

    point_count: int
    attributes: list[str]
    index: str
    index_file: str | None = None
    statistics: str = "not computed"
    statistics_points: int | None = None
    z_min: float | None = None
    z_max: float | None = None
    z_units: str | None = None
    classes: list[PointClass] = field(default_factory=list)


@dataclass
class VirtualInfo:
    """The query and source layers of a virtual layer."""

    query: str
    sources: dict[str, str]
    uid: str | None
    geometry: str | None


def _num(v: float) -> float | None:
    import math

    return None if v is None or math.isnan(v) else round(float(v), 6)


def describe_mesh(layer: Any, result: ToolResult[Any]) -> MeshInfo:
    """Mesh facts; warns about what renders by default and relative times."""
    from qgis.core import QgsMeshDatasetIndex

    dp = layer.dataProvider()
    groups = []
    relative = False
    for g in range(dp.datasetGroupCount()):
        md = dp.datasetGroupMetadata(g)
        n = dp.datasetCount(g)
        times = [dp.datasetMetadata(QgsMeshDatasetIndex(g, d)).time() for d in range(n)]
        if n > 1 and not md.referenceTime().isValid():
            relative = True
        groups.append(MeshDatasetGroup(
            index=g, name=md.name(), type="scalar" if md.isScalar() else "vector",
            location=MESH_LOCATIONS.get(enum_int(md.dataType()), str(md.dataType())), steps=n,
            first_time_h=_num(min(times)) if times else None,
            last_time_h=_num(max(times)) if times else None,
            minimum=_num(md.minimum()), maximum=_num(md.maximum()),
        ))  # fmt: skip
    ref = None
    for g in range(dp.datasetGroupCount()):
        rt = dp.datasetGroupMetadata(g).referenceTime()
        if rt.isValid():
            ref = rt.toString("yyyy-MM-ddTHH:mm:ss")
            break
    settings = layer.rendererSettings()
    names = {g.index: g.name for g in groups}
    info = MeshInfo(
        vertex_count=int(dp.vertexCount()), face_count=int(dp.faceCount()),
        edge_count=int(dp.edgeCount()), reference_time=ref, datasets=groups,
        shown_scalar=names.get(settings.activeScalarDatasetGroup()),
        shown_vector=names.get(settings.activeVectorDatasetGroup()),
    )  # fmt: skip
    timed = [g for g in groups if g.steps > 1]
    if len(groups) > 1 and info.shown_scalar == groups[0].name:
        result.warn(
            "mesh_shows_first_group",
            f"Maps of this mesh show '{groups[0].name}'"
            + (f" (other groups: {', '.join(g.name for g in groups[1:6])})" if groups[1:] else "")
            + "; use mesh.show to pick the quantity and time step to draw.",
            Severity.INFO,
        )
    if relative and timed:
        result.warn(
            "relative_times",
            "Dataset times are hours from an unspecified start (no reference time in the file); "
            "give times in hours.",
            Severity.INFO,
        )
    return info


def describe_point_cloud(layer: Any, result: ToolResult[Any]) -> PointCloudInfo:
    """Point cloud facts: index and statistics state, Z range and units, classes."""
    dp = layer.dataProvider()
    state = {0: "not indexed", 1: "indexing", 2: "indexed"}.get(enum_int(dp.indexingState()), "?")
    info = PointCloudInfo(
        point_count=int(dp.pointCount()),
        attributes=[a.name() for a in layer.attributes().attributes()],
        index=state,
    )
    stats_state = layer.statisticsCalculationState().name.lower()
    info.statistics = {"notstarted": "not computed"}.get(stats_state, stats_state)
    if stats_state == "calculated":
        st = layer.statistics()
        info.statistics_points = int(st.sampledPointsCount())
        z = st.statisticsOf("Z")
        info.z_min, info.z_max = _num(z.minimum), _num(z.maximum)
        if "Classification" in info.attributes:
            c = st.statisticsOf("Classification")
            info.classes = [
                PointClass(int(k), ASPRS_CLASSES.get(int(k), "user defined" if k >= 64 else
                                                     "reserved"), int(c.singleClassCount(k)))
                for k in st.classesOf("Classification")
            ]  # fmt: skip
        if info.point_count and info.statistics_points < info.point_count:
            share = 100 * info.statistics_points / info.point_count
            result.warn(
                "statistics_sampled",
                f"Statistics come from {info.statistics_points:,} of {info.point_count:,} points "
                f"({share:.0f} %): rare classes and Z extremes may be missing, and class counts "
                "are of the sample.",
                Severity.WARNING,
            )
    crs = layer.crs()
    if crs.isValid():
        from mcp_for_qgis_host.describe import crs_info

        units = crs_info(crs).units
        info.z_units = units
        result.warn(
            "z_units_assumed",
            f"LAS files do not state Z units; Z is usually in the horizontal CRS's units "
            f"({units}). Check the data's metadata before using heights in metres.",
            Severity.INFO,
        )
    if state == "not indexed":
        result.warn(
            "not_indexed",
            "The point cloud has no index, so it draws nothing and has no statistics.",
            Severity.CRITICAL,
        )
        result.complete = False
    elif state == "indexing":
        result.warn("indexing", "The point cloud is still being indexed; statistics and "
                    "drawing will be incomplete until it finishes.", Severity.WARNING)  # fmt: skip
    return info


def describe_virtual(layer: Any) -> VirtualInfo:
    """Query, source layers and uid of a virtual layer."""
    from qgis.core import QgsProject, QgsVirtualLayerDefinition
    from qgis.PyQt.QtCore import QUrl

    d = QgsVirtualLayerDefinition.fromUrl(QUrl(layer.source()))
    project = QgsProject.instance()
    sources = {}
    for s in d.sourceLayers():
        ref = project.mapLayer(s.reference()) if s.isReferenced() else None
        sources[s.name()] = ref.name() if ref else (s.reference() or s.source())
    return VirtualInfo(query=d.query(), sources=sources, uid=d.uid() or None,
                       geometry=d.geometryField() or None)  # fmt: skip


# ----------------------------------------------------------------------------------------
# Point cloud loading
# ----------------------------------------------------------------------------------------


def point_cloud_source(path: str, provider: str, index_dir: str | None) -> tuple[str, str | None]:
    """The path to open and where the index will be written (``None`` if no index is made).

    PDAL sources are indexed next to themselves. When that folder is not writable, the source
    is linked into ``index_dir`` (default: a per-profile cache) so the index can be written.
    """
    if provider != "pdal" or "://" in path or path.startswith("/vsi"):
        return path, None
    src = Path(path)
    sibling = src.with_name(src.name.split(".")[0] + ".copc.laz")
    if sibling.exists():
        return path, str(sibling)
    if index_dir is None and os.access(src.parent, os.W_OK):
        return path, str(sibling)
    base = Path(index_dir) if index_dir else _cache_dir()
    import hashlib

    folder = base / hashlib.sha256(str(src.resolve()).encode()).hexdigest()[:12]
    try:
        folder.mkdir(parents=True, exist_ok=True)
        link = folder / src.name
        if not link.exists():
            link.symlink_to(src.resolve())
    except OSError as e:
        raise ToolError(f"Cannot prepare an index folder in {base}: {e}", code="index_failed",
                        hint="Pass index_dir with a writable folder.") from e  # fmt: skip
    return str(link), str(folder / sibling.name)


def _cache_dir() -> Path:
    from qgis.core import QgsApplication

    return Path(QgsApplication.qgisSettingsDirPath()) / "mcp-for-qgis" / "point-cloud-index"


def wait_point_cloud(layer: Any, budget_s: float) -> None:
    """Process events until indexing and statistics finish, or the budget runs out."""
    from qgis.core import QgsApplication

    app = QgsApplication.instance()
    end = time.monotonic() + max(0.0, budget_s)
    dp = layer.dataProvider()
    idle_since: float | None = None
    while time.monotonic() < end:
        app.processEvents()
        state = enum_int(dp.indexingState())
        stats = layer.statisticsCalculationState().name.lower()
        if state == 0 or (state == 2 and stats == "calculated"):
            return
        if state == 2 and stats == "notstarted":  # statistics may never be requested
            idle_since = idle_since or time.monotonic()
            if time.monotonic() - idle_since > 3:
                return
        time.sleep(0.1)


# ----------------------------------------------------------------------------------------
# Mesh helpers
# ----------------------------------------------------------------------------------------


def find_group(layer: Any, dataset: str | int) -> int:
    """A dataset group index by name (case ignored) or index."""
    dp = layer.dataProvider()
    names = [dp.datasetGroupMetadata(g).name() for g in range(dp.datasetGroupCount())]
    if isinstance(dataset, int) or (isinstance(dataset, str) and dataset.isdigit()):
        g = int(dataset)
        if 0 <= g < len(names):
            return g
    else:
        for g, n in enumerate(names):
            if n.lower() == str(dataset).lower():
                return g
    raise ToolError(f"The mesh has no dataset '{dataset}'.", code="not_found",
                    hint=f"Datasets: {', '.join(names)}.")  # fmt: skip


def parse_time(text: str) -> Any:
    """An ISO 8601 date-time as a ``QDateTime``; without a zone it is UTC, not local time.

    Mesh reference times are UTC. Audit 2026-12-12: the "Z" was stripped, so the time was read
    in the machine's zone and "…T12:00:00Z" picked the 06:00 step in India.
    """
    from qgis.PyQt.QtCore import QDateTime, Qt

    text = text.strip()
    if "T" not in text.upper() and " " not in text:
        text += "T00:00:00"
    if not re.search(r"(Z|[+-]\d{2}:?\d{2})$", text, re.IGNORECASE):
        text += "Z"
    return QDateTime.fromString(text, Qt.DateFormat.ISODate)


def step_at(layer: Any, group: int, when: float | str | None) -> tuple[int, float, str | None]:
    """The time step shown at ``when`` (hours, or an ISO date-time): the last step at or before.

    Returns (dataset index, its time in hours, a note when ``when`` falls between steps).
    """
    from qgis.core import QgsMeshDatasetIndex

    dp = layer.dataProvider()
    n = dp.datasetCount(group)
    times = [float(dp.datasetMetadata(QgsMeshDatasetIndex(group, d)).time()) for d in range(n)]
    if when is None:
        return 0, times[0] if times else 0.0, None
    if isinstance(when, str):
        ref = dp.datasetGroupMetadata(group).referenceTime()
        if not ref.isValid():
            raise ToolError("This dataset has no reference time; give time in hours.",
                            code="invalid_arguments")  # fmt: skip
        t = parse_time(when)
        if not t.isValid():
            raise ToolError(f"Cannot read time '{when}' (ISO 8601).", code="invalid_arguments")
        hours = ref.msecsTo(t) / 3_600_000.0
    else:
        hours = float(when)
    before = [d for d, t in enumerate(times) if t <= hours + 1e-9]
    if not before:
        raise ToolError(f"Time {hours:g} h is before the first step ({times[0]:g} h).",
                        code="invalid_arguments")  # fmt: skip
    d = before[-1]
    note = None
    if abs(times[d] - hours) > 1e-6:
        note = f"{hours:g} h falls between steps; values are of the step at {times[d]:g} h (not interpolated)"  # noqa: E501
    if d == n - 1 and hours > times[d] + 1e-6:
        note = f"{hours:g} h is after the last step; values are of the last step ({times[d]:g} h)"
    return d, times[d], note


def ensure_triangular_mesh(layer: Any) -> None:
    """Build the triangular mesh: until it exists, datasetValue returns NaN everywhere."""
    from qgis.core import QgsCoordinateTransform

    layer.updateTriangularMesh(QgsCoordinateTransform())


def inside_mesh(layer: Any, point: Any) -> bool:
    """Whether a point (layer CRS) lies on a face of the mesh."""
    from qgis.core import QgsMesh

    return not layer.snapOnElement(QgsMesh.ElementType.Face, point, 0).isEmpty()


def set_static_datasets(layer: Any, scalar: int | None, vector: int | None) -> None:
    """Fix the time steps a map draws (the Python API has no setter, the layer XML does).

    Renderer settings must be set before: readLayerXml re-reads them from the XML. The
    result files are left out of the XML: the layer keeps their list, and QGIS 3.40 would
    attach each one a second time (3.44 skips duplicates).
    """
    from qgis.core import QgsReadWriteContext
    from qgis.PyQt.QtXml import QDomDocument

    doc = QDomDocument()
    elem = doc.createElement("maplayer")
    doc.appendChild(elem)
    layer.writeLayerXml(elem, doc, QgsReadWriteContext())
    extra = elem.firstChildElement("extra-datasets")
    if not extra.isNull():
        elem.removeChild(extra)
    backup = elem.cloneNode(True).toElement()
    static = elem.firstChildElement("static-active-dataset")
    if static.isNull():
        static = doc.createElement("static-active-dataset")
        elem.appendChild(static)
    if scalar is not None:
        static.setAttribute("scalar", str(scalar))
    if vector is not None:
        static.setAttribute("vector", str(vector))
    groups = layer.datasetGroupCount()
    read = layer.readLayerXml(elem, QgsReadWriteContext())
    after = layer.datasetGroupCount()
    if not read or after != groups:
        layer.readLayerXml(backup, QgsReadWriteContext())
        raise ToolError(
            "QGIS could not apply the time step to the mesh.",
            code="apply_failed",
            details={"read": bool(read), "groups_before": groups, "groups_after": after,
                     "valid": layer.isValid(), "error": layer.error().summary()},
        )  # fmt: skip


# ----------------------------------------------------------------------------------------
# Virtual layers
# ----------------------------------------------------------------------------------------


def strip_html(text: str) -> str:
    """The provider's HTML error as plain text."""
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).replace("virtual:", "").strip()


def match_sources(tables: list[tuple[str | None, str]]) -> dict[str, Any]:
    """Map the table names a query uses to project layers (name, then id, then case-blind)."""
    from qgis.core import QgsProject

    project = QgsProject.instance()
    layers = list(project.mapLayers().values())
    out: dict[str, Any] = {}
    missing = []
    for schema, table in tables:
        name = f"{schema}.{table}" if schema else table
        exact = [lyr for lyr in layers if lyr.name() == name]
        if len(exact) > 1:
            raise ToolError(f"Several layers are called '{name}'.", code="invalid_arguments",
                            hint="Rename one (layers.rename) or use its layer id.")  # fmt: skip
        hit = exact[0] if exact else project.mapLayer(name)
        if hit is None:
            blind = [lyr for lyr in layers if lyr.name().lower() == name.lower()]
            hit = blind[0] if len(blind) == 1 else None
        if hit is None:
            missing.append(name)
        else:
            out[name] = hit
    if missing:
        names = ", ".join(f"'{lyr.name()}'" for lyr in layers[:30])
        raise ToolError(
            f"The query uses {', '.join(missing)}, which is not a layer in the project.",
            code="not_found",
            hint=f"Layers: {names}. Quote names with spaces in double quotes.",
        )
    return out


def virtual_checks(stmt: Any, sources: dict[str, Any], result: ToolResult[Any]) -> bool:
    """Warn about mixed CRSs and degree units; returns True when CRSs are mixed."""
    from mcp_for_qgis_host.db import AREA_LENGTH
    from mcp_for_qgis_host.describe import layer_kind

    spatial = {n: lyr for n, lyr in sources.items()
               if layer_kind(lyr) == "vector" and lyr.isSpatial()}  # fmt: skip
    crss = {n: lyr.crs().authid() or lyr.crs().description() for n, lyr in spatial.items()}
    mixed = len(set(crss.values())) > 1
    if mixed:
        listed = ", ".join(f"{n}: {c}" for n, c in crss.items())
        if stmt.transform_targets:
            result.warn(
                "mixed_crs",
                f"The query combines layers in different CRSs ({listed}). Virtual layers do not "
                "reproject: check that every geometry compared is ST_Transform-ed to one CRS.",
                Severity.WARNING,
                crs=crss,
            )
        else:
            result.warn(
                "mixed_crs",
                f"The query combines layers in different CRSs ({listed}) without ST_Transform. "
                "Virtual layers do not reproject, so spatial comparisons between them are wrong "
                "(a join can return no rows). Use ST_Transform(geometry, <srid>) on one side.",
                Severity.CRITICAL,
                crs=crss,
            )
            result.complete = False
    if stmt.metric_functions and not stmt.geodetic:
        geographic: list[str] = []
        if stmt.transform_targets:
            from qgis.core import QgsCoordinateReferenceSystem

            for s in stmt.transform_targets:
                c = QgsCoordinateReferenceSystem(f"EPSG:{s}")
                if c.isValid() and c.isGeographic():
                    geographic.append(f"ST_Transform to EPSG:{s}")
        else:
            geographic = [f"{n} ({lyr.crs().authid()})" for n, lyr in spatial.items()
                          if lyr.crs().isGeographic()]  # fmt: skip
        if geographic:
            funcs = stmt.metric_functions
            result.warn(
                "degrees_in_sql",
                f"{', '.join(f.upper() for f in funcs)} on {', '.join(geographic)}: the geometry "
                "is in a geographic CRS, so these results are in DEGREES (square degrees for "
                "areas). ST_Transform to a projected CRS first (ST_Area(geom, 1) returns NULL "
                "in QGIS virtual layers).",
                Severity.CRITICAL if set(funcs) & AREA_LENGTH else Severity.WARNING,
                functions=funcs,
            )
            result.complete = False
    return mixed


def null_columns(layer: Any) -> list[str]:
    """Columns that are NULL in every one of the first rows (unsupported functions do this)."""
    from qgis.core import QgsFeatureRequest

    fields = [f.name() for f in layer.fields()]
    if not fields:
        return []
    seen = set()
    n = 0
    for feat in layer.getFeatures(QgsFeatureRequest().setLimit(NULL_SCAN_ROWS)):
        n += 1
        for i, name in enumerate(fields):
            if name not in seen:
                v = feat.attribute(i)
                if v is not None and not (hasattr(v, "isNull") and v.isNull()):
                    seen.add(name)
        if len(seen) == len(fields):
            return []
    return [f for f in fields if f not in seen] if n else []
