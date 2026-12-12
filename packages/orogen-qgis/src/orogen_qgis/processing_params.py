# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Processing parameters: describe them as JSON Schema and convert agent values for QGIS.

Every algorithm gets a real, per-algorithm schema generated from its parameter definitions,
so agents see enum options, units, defaults and which layer a field belongs to. The benchmark
showed agents guessing enum indexes and passing distances in degrees by accident; both are
caught here before anything runs.
"""

from __future__ import annotations

import difflib
import math
import re
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orogen_protocol import ToolError
from orogen_qgis.paths import existing_file, guard_write, is_remote, writable_target
from orogen_qgis.refs import read_box

TEMPORARY_OUTPUT = "TEMPORARY_OUTPUT"

LAYER_TYPES = {"source", "vector", "raster", "layer", "mesh", "pointcloud"}
DESTINATION_TYPES = {
    "sink",
    "vectorDestination",
    "rasterDestination",
    "fileDestination",
    "folderDestination",
    "pointCloudDestination",
    "vectorTileDestination",
}
NUMBER_TYPES = {"number", "distance", "area", "volume", "duration", "scale"}
STRING_TYPES = {
    "string",
    "expression",
    "file",
    "color",
    "datetime",
    "authcfg",
    "layout",
    "layoutitem",
    "maptheme",
    "providerconnection",
    "databaseschema",
    "databasetable",
    "coordinateoperation",
    "point",
    "geometry",
    "crs",
}
_HUGE = 1e300


@dataclass
class EnumOption:
    """One choice of an enum parameter; pass either ``value`` (label) or ``index``."""

    index: int
    value: str


@dataclass
class ParameterInfo:
    """One algorithm parameter.

    Args:
        name: Key to use in ``parameters`` (e.g. ``INPUT``).
        type: QGIS parameter type (``source``, ``raster``, ``enum``, ``distance``, ...).
        description: What it is.
        optional: May be omitted.
        default: Value used when omitted.
        advanced: An advanced setting most runs leave alone.
        options: Choices for ``enum`` parameters.
        multiple: Accepts a list.
        units: Units of a distance/area, or how they are determined.
        parent: Parameter this one depends on (the layer a field or distance belongs to).
        is_output: An output destination (file path or omitted for a temporary output).
        caution: Why the default is risky, for parameters whose default often gives a wrong
            result (see :data:`RISKY_DEFAULTS`).
    """

    name: str
    type: str
    description: str
    optional: bool
    default: Any = None
    advanced: bool = False
    options: list[EnumOption] = field(default_factory=list)
    multiple: bool = False
    units: str | None = None
    parent: str | None = None
    is_output: bool = False
    caution: str | None = None


# (algorithm id, parameter) -> (severity when left at its default, explanation).
# Defaults that silently give the wrong result for the common case (benchmark 01: a "mosaic"
# that was really a band stack).
RISKY_DEFAULTS: dict[tuple[str, str], tuple[str, str]] = {
    ("gdal:buildvirtualraster", "SEPARATE"): (
        "critical",
        "SEPARATE defaults to true: each input becomes its own band (a band stack), not a "
        "mosaic. Pass SEPARATE=false to mosaic tiles into one band.",
    ),
    ("gdal:warpreproject", "RESAMPLING"): (
        "warning",
        "RESAMPLING defaults to Nearest Neighbour. That is right for categories (land cover) but "
        "makes continuous data (DEMs, reflectance, temperature) blocky; use Bilinear or Cubic.",
    ),
    ("gdal:cliprasterbymasklayer", "KEEP_RESOLUTION"): (
        "warning",
        "KEEP_RESOLUTION defaults to false, so the output pixel size can change. Pass "
        "KEEP_RESOLUTION=true to keep the input resolution.",
    ),
}


def has_flag(param: Any, name: str) -> bool:
    """True if a parameter carries the named flag (``Optional``, ``Hidden``, ``Advanced``)."""
    from qgis.core import Qgis

    flags_enum = getattr(Qgis, "ProcessingParameterFlag", None)
    if flags_enum is not None:
        return bool(param.flags() & getattr(flags_enum, name))
    from qgis.core import QgsProcessingParameterDefinition as Def

    return bool(param.flags() & getattr(Def, f"Flag{name}"))


# QGIS 4 renamed some parameter types; map them to the names used here.
TYPE_ALIASES = {
    "attribute": "field",
    "interpolationdata": "idw_interpolation_data",
    "reliefcolors": "relief_colors",
}


def param_kind(param: Any) -> str:
    """The parameter's type, normalised across QGIS 3 and 4.

    Unknown types that are numbers underneath (QGIS 4 pixel-size parameters) count as numbers.
    """
    from qgis.core import QgsProcessingParameterNumber

    kind = str(param.type())
    alias = TYPE_ALIASES.get(kind)
    if alias == "field" and not hasattr(param, "parentLayerParameterName"):
        alias = None
    kind = alias or kind
    known = LAYER_TYPES | DESTINATION_TYPES | NUMBER_TYPES | STRING_TYPES | {
        "boolean", "enum", "field", "band", "multilayer", "extent", "range", "matrix",
    }  # fmt: skip
    if kind not in known and isinstance(param, QgsProcessingParameterNumber):
        return "number"
    return kind


def is_hidden(param: Any) -> bool:
    """Hidden parameters are internal to QGIS and never shown to agents."""
    return has_flag(param, "Hidden")


def _jsonable_default(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (list, tuple)) and all(
        isinstance(v, (bool, int, float, str)) for v in value
    ):
        return list(value)
    return None


def _units(param: Any) -> str | None:
    kind = param_kind(param)
    if kind == "distance":
        parent = param.parentParameterName()
        unit = param.defaultUnit()
        name = getattr(unit, "name", str(unit))
        if name and name.lower() not in ("unknown", "unknowndistanceunit"):
            return name.lower()
        return f"units of the CRS of {parent}" if parent else "map units"
    if kind == "area":
        parent = param.parentParameterName() if hasattr(param, "parentParameterName") else ""
        return f"square units of the CRS of {parent}" if parent else "square map units"
    if kind == "duration":
        unit = param.defaultUnit()
        return str(getattr(unit, "name", unit)).lower()
    return None


def describe_parameter(param: Any, algorithm_id: str = "") -> ParameterInfo:
    """Describe a ``QgsProcessingParameterDefinition``."""
    kind = param_kind(param)
    text = param.description() or param.name()
    help_text = param.help() if hasattr(param, "help") else ""
    if help_text:
        text = f"{text}. {help_text}"
    info = ParameterInfo(
        name=param.name(),
        type=kind,
        description=text,
        optional=has_flag(param, "Optional"),
        default=_jsonable_default(param.defaultValue()),
        advanced=has_flag(param, "Advanced"),
        units=_units(param),
        is_output=kind in DESTINATION_TYPES,
    )
    if kind == "enum":
        info.options = [EnumOption(i, str(v)) for i, v in enumerate(param.options())]
        info.multiple = bool(param.allowMultiple())
    elif kind in ("field", "band"):
        info.multiple = bool(param.allowMultiple())
        info.parent = param.parentLayerParameterName() or None
    elif kind in ("distance", "area"):
        info.parent = param.parentParameterName() or None
    elif kind == "expression":
        info.parent = param.parentLayerParameterName() or None
    elif kind == "multilayer":
        info.multiple = True
    if info.is_output:
        info.optional = True  # omitted outputs become temporary files
    info.default = _normalise_default(param, info)
    risky = RISKY_DEFAULTS.get((algorithm_id, info.name))
    if risky is not None:
        info.caution = risky[1]
    return info


def _normalise_default(param: Any, info: ParameterInfo) -> Any:
    """Make QGIS's declared default fit the parameter's own schema (GRASS mixes types)."""
    value = info.default
    if value is None:
        return None
    if info.type == "number" and _is_integer_param(param):
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str):
            try:
                return int(float(value))
            except ValueError:
                return None
    if info.type in NUMBER_TYPES and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    if info.type == "range" and isinstance(value, str):
        try:
            lo, hi = (float(v) for v in value.split(","))
        except ValueError:
            return None
        return [lo, hi]
    if info.type == "boolean" and not isinstance(value, bool):
        return None
    if info.type == "enum":
        return _enum_default(info, value)
    if info.type in STRING_TYPES and not isinstance(value, str):
        return str(value) if isinstance(value, (int, float)) else None
    return value


def _enum_default(info: ParameterInfo, value: Any) -> Any:
    labels = [o.value for o in info.options]

    def one(v: Any) -> str | None:
        if isinstance(v, str) and v.strip().isdigit():
            v = int(v)
        if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < len(labels):
            return labels[v]
        return v if isinstance(v, str) and v in labels else None

    if info.multiple:
        items = [one(v) for v in (value if isinstance(value, list) else str(value).split(","))]
        return None if any(i is None for i in items) else items
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    return one(value)


def _is_integer_param(param: Any) -> bool:
    return "Integer" in str(getattr(param.dataType(), "name", ""))


def parameter_schema(param: Any, info: ParameterInfo) -> dict[str, Any]:
    """JSON Schema for one parameter's value."""
    kind = info.type
    desc = info.description
    schema: dict[str, Any]
    if kind in LAYER_TYPES:
        schema = {"type": "string"}
        desc += ". Layer id or name in the project, or an absolute path / data source."
    elif kind == "multilayer":
        schema = {"type": "array", "items": {"type": "string"}}
        desc += ". Layer ids/names or paths."
    elif kind in NUMBER_TYPES:
        integer = kind == "number" and _is_integer_param(param)
        schema = {"type": "integer" if integer else "number"}
        lo, hi = param.minimum(), param.maximum()
        if lo is not None and abs(lo) < _HUGE:
            schema["minimum"] = lo
        if hi is not None and abs(hi) < _HUGE:
            schema["maximum"] = hi
        if info.units:
            desc += f" (in {info.units})"
    elif kind == "boolean":
        schema = {"type": "boolean"}
    elif kind == "enum":
        labels = [o.value for o in info.options]
        one: dict[str, Any] = {
            "anyOf": [
                {"type": "string", "enum": labels},
                {"type": "integer", "minimum": 0, "maximum": max(len(labels) - 1, 0)},
            ]
        }
        schema = {"type": "array", "items": one} if info.multiple else one
        desc += ". Options: " + ", ".join(labels)
    elif kind in ("field", "band"):
        item = {"type": "string"} if kind == "field" else {"type": "integer", "minimum": 1}
        schema = {"anyOf": [item, {"type": "array", "items": item}]} if info.multiple else item
        if info.parent:
            what = "Field name" if kind == "field" else "Band number"
            desc += f". {what} of {info.parent}."
    elif kind == "extent":
        schema = {
            "anyOf": [
                {"type": "string"},
                {
                    "type": "object",
                    "properties": {
                        "xmin": {"type": "number"},
                        "ymin": {"type": "number"},
                        "xmax": {"type": "number"},
                        "ymax": {"type": "number"},
                        "crs": {"type": "string"},
                    },
                    "required": ["xmin", "ymin", "xmax", "ymax"],
                    "additionalProperties": False,
                },
            ]
        }
        desc += ". 'xmin,xmax,ymin,ymax [EPSG:xxxx]', an object, or a layer id/name."
    elif kind == "range":
        schema = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
    elif kind == "matrix":
        schema = {"type": "array"}
    elif kind in DESTINATION_TYPES:
        schema = {"type": "string"}
        desc += ". Absolute output path; omit for a temporary output."
    elif kind in STRING_TYPES:
        schema = {"type": "string"}
        if kind == "crs":
            desc += ". EPSG code such as 'EPSG:32644', WKT, or a layer id/name."
    else:
        schema = {}  # unusual QGIS type: accept any JSON value
    schema["description"] = desc
    if info.default is not None and not info.is_output:
        schema["default"] = info.default
    if info.caution:
        schema["description"] = f"{desc}. CAUTION: {info.caution}"
    return schema


def algorithm_schema(alg: Any) -> tuple[list[ParameterInfo], dict[str, Any]]:
    """Parameter descriptions and the input JSON Schema for an algorithm."""
    infos: list[ParameterInfo] = []
    props: dict[str, Any] = {}
    required: list[str] = []
    for param in alg.parameterDefinitions():
        if is_hidden(param):
            continue
        info = describe_parameter(param, alg.id())
        infos.append(info)
        props[info.name] = parameter_schema(param, info)
        if not info.optional and info.default is None:
            required.append(info.name)
    schema: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    return infos, schema


# --- converting agent values into QGIS parameter values ---------------------------------


def _find_layer(ref: str) -> Any:
    from qgis.core import QgsProject

    project = QgsProject.instance()
    layer = project.mapLayer(ref)
    if layer is not None:
        return layer
    matches = project.mapLayersByName(ref) or [
        lyr for lyr in project.mapLayers().values() if lyr.name().lower() == ref.lower()
    ]
    if len(matches) > 1:
        ids = [lyr.id() for lyr in matches]
        raise ToolError(
            f"{len(matches)} layers are named '{ref}'.",
            code="ambiguous_layer",
            hint=f"Use a layer id instead: {', '.join(ids)}",
            details={"ids": ids},
        )
    return matches[0] if matches else None


def _looks_like_path(value: str) -> bool:
    return value.startswith(("/", "~", "\\\\")) or (len(value) > 2 and value[1:3] in (":\\", ":/"))


def resolve_layer_value(name: str, value: str) -> Any:
    """A layer parameter value: a project layer, or a checked path, or a provider URI as-is."""
    layer = _find_layer(value)
    if layer is not None:
        return layer
    path_part = value.split("|", 1)[0]
    if is_remote(path_part):
        return value  # URLs and /vsicurl/-style paths cannot be checked on disk
    if _looks_like_path(path_part):
        existing_file(path_part, f"input for {name}")
        return value
    if "://" in value or "=" in value or value.startswith(("/vsi", "memory:")):
        return value
    from qgis.core import QgsProject

    names = sorted(lyr.name() for lyr in QgsProject.instance().mapLayers().values())
    close = difflib.get_close_matches(value, names, n=3)
    hint = (
        f"Did you mean {', '.join(repr(c) for c in close)}?"
        if close
        else (
            f"Layers in the project: {', '.join(names[:25])}"
            if names
            else "The project has no layers."
        )
    )
    raise ToolError(
        f"{name}: no layer named '{value}' in the project, and it is not a file path.",
        code="not_found",
        hint=hint + " Paths must be absolute.",
        details={"parameter": name, "layers": names[:100]},
    )


def resolve_enum(info: ParameterInfo, value: Any) -> int:
    """Turn an enum label or index into the index QGIS expects."""
    labels = [o.value for o in info.options]
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int):
        if 0 <= value < len(labels):
            return value
    elif isinstance(value, str):
        if value in labels:
            return labels.index(value)
        lowered = [lbl.lower() for lbl in labels]
        if value.lower() in lowered:
            return lowered.index(value.lower())
    raise ToolError(
        f"{info.name}: {value!r} is not one of the options.",
        code="invalid_arguments",
        hint="Options (label or index): "
        + ", ".join(f"{i}={lbl!r}" for i, lbl in enumerate(labels)),
        details={"parameter": info.name, "options": labels},
    )


def check_fields(info: ParameterInfo, value: Any, parent_layer: Any) -> None:
    """Fail early when a field does not exist in the parent layer."""
    if parent_layer is None or not hasattr(parent_layer, "fields"):
        return
    available = [f.name() for f in parent_layer.fields()]
    wanted = value if isinstance(value, list) else [value]
    for fld in wanted:
        if fld and fld not in available:
            close = difflib.get_close_matches(str(fld), available, n=3)
            raise ToolError(
                f"{info.name}: layer '{parent_layer.name()}' has no field '{fld}'.",
                code="invalid_arguments",
                hint=(f"Did you mean {', '.join(repr(c) for c in close)}? " if close else "")
                + f"Fields: {', '.join(available[:40])}",
                details={"parameter": info.name, "fields": available},
            )


def extent_value(value: Any) -> Any:
    """Accept an extent object and turn it into the string form QGIS parses."""
    if isinstance(value, dict):
        xmin, ymin, xmax, ymax, crs = read_box(value)
        return f"{xmin!r},{xmax!r},{ymin!r},{ymax!r}" + (f" [{crs}]" if crs else "")
    if isinstance(value, str):
        layer = _find_layer(value)
        if layer is not None:
            return layer
        _check_extent_text(value)
    return value


_EXTENT_TEXT = re.compile(r"^\s*([^,\[]+),([^,\[]+),([^,\[]+),([^,\[]+?)\s*(\[.*\])?\s*$")


def _check_extent_text(text: str) -> None:
    """Refuse four numbers that are not in QGIS's order (xmin, xmax, ymin, ymax).

    Audit 2026-12-12: "78,30,79,31" (xmin, ymin, xmax, ymax, the order most tools print) was
    read as x 30..78, y 31..79 and the run went ahead on the wrong area.
    """
    match = _EXTENT_TEXT.match(text)
    if match is None:
        return
    try:
        xmin, xmax, ymin, ymax = (float(match.group(i)) for i in range(1, 5))
    except ValueError:
        return
    if xmin > xmax or ymin > ymax:
        raise ToolError(
            f"Extent '{text}' is not in the order xmin,xmax,ymin,ymax.",
            code="invalid_arguments",
            hint='Pass an object instead: {"xmin":..,"ymin":..,"xmax":..,"ymax":..,'
            '"crs":"EPSG:.."}, or a layer name to use its extent.',
        )


def output_suffixes(param: Any) -> tuple[str, ...] | None:
    """File suffixes an output destination accepts, or ``None`` if any suffix works."""
    newer = getattr(param, "supportedOutputRasterLayerFormatAndExtensions", None)
    if newer is not None:  # QGIS 4 deprecates the extension-only call
        exts = tuple(f".{_extension_of(item).lower()}" for item in newer())
        return tuple(e for e in exts if e != ".") or None
    for method in ("supportedOutputRasterLayerExtensions", "supportedOutputVectorLayerExtensions"):
        fn = getattr(param, method, None)
        if fn is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                exts = tuple(f".{e.lower()}" for e in fn())
            return exts or None
    return None


def _extension_of(item: Any) -> str:
    """The extension in a (format, extension) pair, whichever shape QGIS returns it in."""
    for attr in ("extension", "suffix"):
        value = getattr(item, attr, None)
        if value is not None:
            return str(value() if callable(value) else value)
    if isinstance(item, (tuple, list)) and len(item) >= 2:
        return str(item[1])
    return str(item)


def destination_value(param: Any, info: ParameterInfo, value: Any, *, overwrite: bool) -> str:
    """Check an output path before running; omitted outputs become temporary files."""
    if value in (None, "", TEMPORARY_OUTPUT):
        return TEMPORARY_OUTPUT
    text = str(value)
    if text.startswith("ogr:"):
        _check_ogr_destination(text, info.name, overwrite=overwrite)
        return text
    if text.startswith(("postgres:", "postgis:")):
        # These would replace a database table with none of the checks db.import_layer makes
        # (existing table, overwrite, the layer still reading it): audit 2026-12-12.
        raise ToolError(
            f"{info.name}: Processing outputs cannot be written straight into a database.",
            code="not_supported",
            hint="Write the output to a file (or leave it temporary), then load it into the "
            "database with db.import_layer, which checks for an existing table.",
        )
    if text.startswith("memory:"):
        return text
    if info.type == "folderDestination":
        p = Path(text).expanduser()
        if not p.is_absolute():
            raise ToolError(
                f"{info.name}: the folder path must be absolute.", code="invalid_arguments"
            )
        guard_write(p)
        return str(p)
    suffixes = output_suffixes(param)
    if suffixes is None:
        suffix = Path(text).suffix.lower()
        suffixes = (suffix,) if suffix else ("",)
    target = writable_target(
        text, suffixes=suffixes, overwrite=overwrite, what=f"output {info.name}"
    )
    refuse_if_open(target, info.name)
    return str(target)


_OGR_DBNAME = re.compile(r"""dbname=(?:'([^']*)'|"([^"]*)"|(\S+))""")
_OGR_TABLE = re.compile(r"""table=(?:"([^"]*)"|'([^']*)'|(\S+))""")


def _check_ogr_destination(text: str, name: str, *, overwrite: bool) -> None:
    """Apply the file rules to an ``ogr:dbname='file.gpkg' table="t"`` destination.

    Audit 2026-12-12: these strings skipped every check, so a run replaced an existing table
    with overwrite=false and could write outside the allowed folders.
    """
    from qgis.core import QgsProject, QgsProviderRegistry, QgsVectorLayer

    found = _OGR_DBNAME.search(text)
    if found is None:
        raise ToolError(
            f"{name}: cannot read the database file in '{text}'.",
            code="invalid_arguments",
            hint="Use ogr:dbname='/absolute/file.gpkg' table=\"name\" (geom), or a file path.",
        )
    target = Path(next(g for g in found.groups() if g is not None)).expanduser()
    if not target.is_absolute():
        raise ToolError(f"{name}: the database path must be absolute.", code="invalid_arguments")
    guard_write(target)
    table_match = _OGR_TABLE.search(text)
    table = next((g for g in table_match.groups() if g is not None), "") if table_match else ""
    if not target.exists() or not table:
        return
    resolved = str(target.resolve())
    registry = QgsProviderRegistry.instance()
    for layer in QgsProject.instance().mapLayers().values():
        src = layer_file(layer)
        if not src or not Path(src).exists() or str(Path(src).resolve()) != resolved:
            continue
        parts = registry.decodeUri(layer.providerType(), layer.source())
        if str(parts.get("layerName") or "").lower() in ("", table.lower()):
            raise ToolError(
                f"{name}: table '{table}' in '{target}' is the data source of layer "
                f"'{layer.name()}'. Overwriting it would leave that layer showing stale data.",
                code="output_in_use",
                hint="Write to a new table name, or remove the layer first (layers.remove).",
                details={"layer_id": layer.id()},
            )
    if not overwrite and QgsVectorLayer(f"{target}|layername={table}", "probe", "ogr").isValid():
        raise ToolError(
            f"Table '{table}' already exists in '{target}'.",
            code="already_exists",
            hint="Choose a new table name, or pass overwrite=true if replacing it is intended.",
        )


def layer_file(layer: Any) -> str:
    """The local file a layer reads, for any provider (paths, ``file://`` URIs, ``|layername``).

    Real-data test 08: a CSV layer's source is a ``file://`` URI, so a plain path comparison
    missed it and an export overwrote the CSV the layer was reading.
    """
    from qgis.core import QgsProviderRegistry

    try:
        parts = QgsProviderRegistry.instance().decodeUri(layer.providerType(), layer.source())
    except Exception:
        parts = {}
    path = str(parts.get("path") or "")
    if not path:
        path = layer.source().split("|", 1)[0]
    if path.startswith("file://"):
        from qgis.PyQt.QtCore import QUrl

        path = QUrl(path).toLocalFile()
    return path


def refuse_if_open(target: Path, name: str) -> None:
    """Never overwrite a file a project layer is reading (benchmark: stale layer after reuse)."""
    from qgis.core import QgsProject

    resolved = str(target.resolve())
    for layer in QgsProject.instance().mapLayers().values():
        src = layer_file(layer)
        try:
            same = bool(src) and Path(src).exists() and str(Path(src).resolve()) == resolved
        except OSError:
            same = False
        if same:
            raise ToolError(
                f"{name}: '{target}' is the data source of layer '{layer.name()}'. Overwriting it "
                "would leave that layer showing stale or broken data.",
                code="output_in_use",
                hint="Write to a new file name, or remove the layer first (layers.remove).",
                details={"layer_id": layer.id()},
            )
