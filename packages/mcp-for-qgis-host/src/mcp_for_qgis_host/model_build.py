# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Build a Processing model from a declarative spec, checking everything first.

The spec names inputs and steps; each step parameter says where its value comes from (a
model input, an earlier step's output, a fixed value or an expression). Fixed values go
through the same reading as ``processing.run`` (enum labels, layer names, extents), so a model
computes exactly what the same steps computed one by one. Every problem in the spec is
collected and reported in one error; nothing is built from a spec that has any.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any

from mcp_for_qgis_host.models import GEOMETRIES, ModelInput, ModelStep, plain, source_type
from mcp_for_qgis_host.processing_params import (
    LAYER_TYPES,
    NUMBER_TYPES,
    EnumOption,
    ParameterInfo,
    algorithm_schema,
    extent_value,
    parameter_schema,
    resolve_enum,
    resolve_layer_value,
)
from mcp_for_qgis_host.runtime import ensure_processing
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult
from mcp_for_qgis_protocol.validation import validate

IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
INPUT_TYPES = (
    "source", "vector", "raster", "layer", "multilayer", "number", "distance", "string",
    "boolean", "enum", "field", "band", "crs", "extent", "expression", "file", "point",
)  # fmt: skip
#: Input types that need ``parent`` to name a layer input.
PARENT_TYPES = {"distance": False, "field": True, "band": True, "expression": False}
SOURCE_KEYS = ("input", "step", "value", "expression", "expression_text")
#: Keys of an input spec that only some input types take.
INPUT_KEYS: dict[str, tuple[str, ...]] = {
    "options": ("enum",),
    "geometry": ("source", "vector"),
    "integer": ("number",),
    "minimum": ("number", "distance"),
    "maximum": ("number", "distance"),
    "multiple": ("enum", "field", "band"),
}

_NUMBERS = NUMBER_TYPES | {"band"}
_LAYERS = LAYER_TYPES | {"multilayer"}
#: Which model input types may feed a step parameter of each type. Types not listed take
#: anything: the table only refuses what is certainly wrong (a raster into a number).
INPUT_FITS: dict[str, set[str]] = {
    "source": {"source", "vector", "layer"},
    "vector": {"source", "vector", "layer"},
    "raster": {"raster", "layer"},
    "mesh": {"mesh", "layer"},
    "pointcloud": {"pointcloud", "layer"},
    "layer": set(LAYER_TYPES),
    "multilayer": set(_LAYERS),
    **{kind: set(_NUMBERS) for kind in NUMBER_TYPES},
    "band": {"band", "number"},
    "boolean": {"boolean"},
    "enum": {"enum", "number", "string"},
    "field": {"field", "string"},
    "expression": {"expression", "string"},
    "crs": {"crs", "string"} | LAYER_TYPES,
    "extent": {"extent", "string"} | LAYER_TYPES,
    "file": {"file", "string"},
    "point": {"point", "string"},
}
_TEXT_TARGETS = {"string", "expression", "field", "crs", "file", "enum", "extent", "point"}
#: Which step parameter types an output of each type may feed (unlisted outputs: anything).
OUTPUT_FITS: dict[str, set[str]] = {
    "outputVector": {"source", "vector", "layer", "multilayer", "crs", "extent"},
    "outputRaster": {"raster", "layer", "multilayer", "crs", "extent"},
    "outputLayer": _LAYERS | {"crs", "extent"},
    "outputMultilayer": {"multilayer"},
    "outputPointCloud": {"pointcloud", "layer", "multilayer", "crs", "extent"},
    "outputVectorTile": {"layer", "multilayer"},
    "outputNumber": _NUMBERS | {"string", "enum"},
    "outputString": set(_TEXT_TARGETS),
    "outputBoolean": {"boolean", "string"},
    "outputFile": {"file", "string"} | _LAYERS,
    "outputHtml": {"file", "string"},
    "outputFolder": {"file", "string"},
}
_KNOWN_TARGETS = set(INPUT_FITS) | {"string"}

# Canvas layout (positions are box centres; a box is 200 x 30 in the Model Designer).
BOX_WIDTH = 200.0
COLUMN = 260.0
ROW = 160.0
ORIGIN_X, ORIGIN_Y = 140.0, 60.0


def _close(word: str, choices: list[str]) -> str:
    close = difflib.get_close_matches(word, choices, n=3, cutoff=0.5)
    return f" Did you mean {', '.join(close)}?" if close else ""


def _input_problems(spec: ModelInput, layer_inputs: set[str]) -> list[str]:
    """What is wrong with one input of a spec (its type, parent and type-specific keys)."""
    name, kind = spec["name"], spec["type"]
    label = f"input {name}"
    if kind not in INPUT_TYPES:
        return [f"{label}: type '{kind}' is not supported; use one of {', '.join(INPUT_TYPES)}."]
    found: list[str] = []
    parent = spec.get("parent") or ""
    if parent and kind not in PARENT_TYPES:
        found.append(f"{label}: parent applies to distance, field, band and expression inputs.")
    elif parent and parent not in layer_inputs:
        found.append(
            f"{label}: parent '{parent}' is not a layer input of the model."
            + _close(parent, sorted(layer_inputs))
        )
    elif not parent and PARENT_TYPES.get(kind):
        found.append(f"{label}: a {kind} input needs parent, the layer input it belongs to.")
    for key, kinds in INPUT_KEYS.items():
        if key in spec and kind not in kinds:
            found.append(f"{label}: {key} applies to {' and '.join(kinds)} inputs only.")
    if "geometry" in spec and spec["geometry"] not in GEOMETRIES:
        found.append(f"{label}: geometry must be one of {', '.join(GEOMETRIES)}.")
    default = spec.get("default")
    lo, hi = spec.get("minimum"), spec.get("maximum")
    if kind in ("number", "distance") and default is not None:
        if isinstance(default, bool) or not isinstance(default, (int, float)):
            found.append(f"{label}: default must be a number.")
        elif (lo is not None and default < lo) or (hi is not None and default > hi):
            found.append(f"{label}: default {default} is outside minimum/maximum.")
    if kind == "boolean" and default is not None and not isinstance(default, bool):
        found.append(f"{label}: default must be true or false.")
    if kind == "enum" and not spec.get("options"):
        found.append(f"{label}: an enum input needs options (its labels).")
    elif kind == "enum" and default is not None and _enum_default(spec) is None:
        found.append(f"{label}: default {default!r} is not one of its options.")
    return found


def _enum_default(spec: ModelInput) -> Any:
    """The default of an enum input as option index(es); ``None`` if it is not an option."""
    default = spec.get("default")
    if default is None:
        return None
    info = ParameterInfo(spec["name"], "enum", "", False)
    info.options = [EnumOption(i, str(o)) for i, o in enumerate(spec.get("options") or [])]
    multiple = bool(spec.get("multiple", False))
    try:
        picked = [resolve_enum(info, v) for v in (default if multiple else [default])]
    except (ToolError, TypeError):
        return None
    return picked if multiple else picked[0]


def input_definition(spec: ModelInput, layer_inputs: set[str], problems: list[str]) -> Any:
    """The QGIS parameter definition of one model input, or ``None`` after noting problems."""
    from qgis import core

    found = _input_problems(spec, layer_inputs)
    if found:
        problems += found
        return None
    name, kind = spec["name"], spec["type"]
    desc = spec.get("description") or name
    common: dict[str, Any] = {
        "defaultValue": spec.get("default"),
        "optional": bool(spec.get("optional", False)),
    }
    parent = spec.get("parent") or ""
    multiple = bool(spec.get("multiple", False))
    geometry = spec.get("geometry")
    types = [source_type(GEOMETRIES[geometry])] if geometry else []
    limits: dict[str, Any] = {}
    if spec.get("minimum") is not None:
        limits["minValue"] = float(spec["minimum"])
    if spec.get("maximum") is not None:
        limits["maxValue"] = float(spec["maximum"])
    number_types = getattr(core.Qgis, "ProcessingNumberParameterType", None)
    if number_types is None:  # before QGIS 3.36 the enum lived in the parameter class
        number_types = core.QgsProcessingParameterNumber
    number_type = number_types.Integer if spec.get("integer") else number_types.Double
    # (class, extra keyword arguments) per input type.
    makers: dict[str, tuple[Any, dict[str, Any]]] = {
        "source": (core.QgsProcessingParameterFeatureSource, {"types": types}),
        "vector": (core.QgsProcessingParameterVectorLayer, {"types": types}),
        "raster": (core.QgsProcessingParameterRasterLayer, {}),
        "layer": (core.QgsProcessingParameterMapLayer, {}),
        "multilayer": (
            core.QgsProcessingParameterMultipleLayers,
            {"layerType": source_type("MapLayer")},
        ),
        "number": (core.QgsProcessingParameterNumber, {"type": number_type, **limits}),
        "distance": (
            core.QgsProcessingParameterDistance,
            {"parentParameterName": parent, **limits},
        ),
        "string": (core.QgsProcessingParameterString, {}),
        "boolean": (core.QgsProcessingParameterBoolean, {}),
        "enum": (
            core.QgsProcessingParameterEnum,
            {
                "options": [str(o) for o in spec.get("options") or []],
                "allowMultiple": multiple,
                "defaultValue": _enum_default(spec),
            },
        ),
        "field": (
            core.QgsProcessingParameterField,
            {"parentLayerParameterName": parent, "allowMultiple": multiple},
        ),
        "band": (
            core.QgsProcessingParameterBand,
            {"parentLayerParameterName": parent, "allowMultiple": multiple},
        ),
        "crs": (core.QgsProcessingParameterCrs, {}),
        "extent": (core.QgsProcessingParameterExtent, {}),
        "expression": (
            core.QgsProcessingParameterExpression,
            {"parentLayerParameterName": parent},
        ),
        "file": (core.QgsProcessingParameterFile, {}),
        "point": (core.QgsProcessingParameterPoint, {}),
    }
    maker, extra = makers[kind]
    return maker(name, desc, **{**common, **extra})


def _fits(table: dict[str, set[str]], given: str, target: str) -> bool:
    """False only when ``given`` certainly cannot feed a parameter of type ``target``."""
    if table is OUTPUT_FITS:
        accepted = table.get(given)
        return accepted is None or target not in _KNOWN_TARGETS or target in accepted
    if target == "string":
        return given not in _LAYERS
    accepted = table.get(target)
    return accepted is None or given in accepted


def _portable_layer(label: str, value: Any, problems: list[str], result: ToolResult[Any]) -> Any:
    """A fixed layer value as a data source: a model must work outside this project."""
    from qgis.core import QgsMapLayer, QgsProcessingUtils

    from mcp_for_qgis_host.toolsets.processing import _has_password

    if not isinstance(value, QgsMapLayer):
        return value
    if value.providerType() == "memory":
        problems.append(
            f"{label}: '{value.name()}' is a memory layer, which exists only in this QGIS "
            "session; a model cannot refer to it. Make it a model input instead."
        )
        return None
    if _has_password(value.source()):
        problems.append(
            f"{label}: the data source of '{value.name()}' holds a password, which must not be "
            "written into a model file. Make it a model input instead."
        )
        return None
    result.warn(
        "fixed_layer_source",
        f"{label}: the layer '{value.name()}' is stored in the model as its data source, so "
        "the model always reads that file. Make it a model input to choose the layer at "
        "run time.",
        Severity.INFO,
    )
    return QgsProcessingUtils.layerToStringIdentifier(value)


def _fixed_value(alg: Any, info: ParameterInfo, value: Any, label: str, spec: _Spec) -> Any:
    """A fixed value read the way ``processing.run`` reads it; ``None`` after a problem."""
    from mcp_for_qgis_host.toolsets.processing import _enum_value, _match_enum_labels

    problems, result = spec.problems, spec.result
    param = alg.parameterDefinition(info.name)
    given = {info.name: value}
    _match_enum_labels([info], given, result)
    schema = {"type": "object", "properties": {info.name: parameter_schema(param, info)}}
    issues = validate(given, schema)
    if issues:
        prefix = f"arguments.{info.name}: "
        problems += [f"{label}: {issue.removeprefix(prefix)}" for issue in issues]
        return None
    value = given[info.name]
    try:
        if info.type in LAYER_TYPES and isinstance(value, str):
            return _portable_layer(label, resolve_layer_value(info.name, value), problems, result)
        if info.type == "multilayer":
            items = [
                _portable_layer(label, resolve_layer_value(info.name, str(v)), problems, result)
                for v in value
            ]
            return None if any(i is None for i in items) else items
        if info.type == "enum":
            picked = [_enum_value(param, info, v) for v in (value if info.multiple else [value])]
            return picked if info.multiple else picked[0]
        if info.type == "extent":
            return _portable_layer(label, extent_value(value), problems, result)
    except ToolError as exc:
        problems.append(f"{label}: {exc.message}" + (f" {exc.hint}" if exc.hint else ""))
        return None
    return value


class _Step:
    """A step being checked: its algorithm and the QGIS sources of each parameter."""

    def __init__(self, spec: ModelStep, index: int) -> None:
        self.spec = spec
        self.id = spec["id"]
        self.index = index
        self.alg: Any = None
        self.infos: dict[str, ParameterInfo] = {}
        self.sources: dict[str, list[Any]] = {}
        self.uses: set[str] = set()


@dataclass
class _Spec:
    """The spec being checked: what steps may refer to, and what was found wrong so far."""

    result: ToolResult[Any]
    problems: list[str] = field(default_factory=list)
    inputs: dict[str, str] = field(default_factory=dict)  # name -> type
    steps: dict[str, _Step] = field(default_factory=dict)
    finals: dict[str, str] = field(default_factory=dict)  # result name -> step id


def _input_source(name: Any, info: ParameterInfo, label: str, spec: _Spec) -> Any:
    from qgis.core import QgsProcessingModelChildParameterSource as Source

    if name not in spec.inputs:
        spec.problems.append(
            f"{label}: the model has no input '{name}'." + _close(str(name), sorted(spec.inputs))
        )
        return None
    kind = spec.inputs[name]
    if not _fits(INPUT_FITS, kind, info.type):
        spec.problems.append(
            f"{label}: input '{name}' is a {kind}, but this parameter takes a {info.type}."
        )
        return None
    if info.type == "distance" and kind != "distance":
        spec.result.warn(
            "distance_units_unchecked",
            f"{label} is a distance in the units of its layer's CRS, fed by the {kind} input "
            f"'{name}'. On a layer in degrees the model would use degrees: declare the input "
            "as type distance with parent = the layer input, and every run checks the units.",
            Severity.WARNING,
            parameter=info.name,
        )
    return Source.fromModelParameter(name)


def _step_source(source: dict[str, Any], step: _Step, info: ParameterInfo, spec: _Spec) -> Any:
    from qgis.core import QgsProcessingModelChildParameterSource as Source

    label = f"step {step.id}: {info.name}"
    ref, output = source["step"], source.get("output")
    problem = None
    if ref == step.id:
        problem = "the step uses its own output."
    elif ref not in spec.steps:
        problem = f"no step '{ref}'." + _close(str(ref), sorted(spec.steps))
    elif spec.steps[ref].index > step.index:
        problem = (
            f"uses step '{ref}', which comes later. List the steps so that each uses only "
            "earlier ones (a cycle cannot run)."
        )
    elif not isinstance(output, str) or not output:
        problem = "a step source needs output, the name of that step's output."
    if problem:
        spec.problems.append(f"{label}: {problem}")
        return None
    producer = spec.steps[ref].alg
    if producer is None:
        return None  # that step's algorithm is already reported as unknown
    outputs = {o.name(): o.type() for o in producer.outputDefinitions()}
    if output not in outputs:
        spec.problems.append(
            f"{label}: step '{ref}' ({producer.id()}) has no output '{output}'; it has "
            f"{', '.join(sorted(outputs)) or 'none'}."
        )
        return None
    if not _fits(OUTPUT_FITS, outputs[output], info.type):
        spec.problems.append(
            f"{label}: output '{output}' of step '{ref}' is a {outputs[output]}, but this "
            f"parameter takes a {info.type}."
        )
        return None
    step.uses.add(ref)
    return Source.fromChildOutput(ref, output)


def _value_source(given: Any, step: _Step, info: ParameterInfo, spec: _Spec) -> Any:
    from qgis.core import QgsProcessingModelChildParameterSource as Source

    label = f"step {step.id}: {info.name}"
    if given is None:
        spec.problems.append(f"{label}: a fixed value cannot be null; leave the parameter out.")
        return None
    value = _fixed_value(step.alg, info, given, label, spec)
    if value is None:
        return None
    if info.type == "distance":
        spec.result.warn(
            "distance_units_unchecked",
            f"{label} is fixed at {value} in the units of its layer's CRS. On a layer in "
            "degrees that is degrees, not metres: use a distance input with parent = the "
            "layer input, and every run checks the units.",
            Severity.WARNING,
            parameter=info.name,
        )
    return Source.fromStaticValue(value)


def _expression_source(text: Any, kind: str, label: str, spec: _Spec) -> Any:
    from qgis.core import QgsExpression
    from qgis.core import QgsProcessingModelChildParameterSource as Source

    if not isinstance(text, str) or not text.strip():
        spec.problems.append(f"{label}: {kind} must be a non-empty string.")
        return None
    if kind == "expression_text":
        return Source.fromExpressionText(text)
    parsed = QgsExpression(text)
    if parsed.hasParserError():
        spec.problems.append(
            f"{label}: the expression does not parse: {parsed.parserErrorString()}"
        )
        return None
    return Source.fromExpression(text)


def _check_source(step: _Step, info: ParameterInfo, source: Any, spec: _Spec) -> Any:
    """Turn one source of a spec into a QGIS parameter source; ``None`` after a problem."""
    label = f"step {step.id}: {info.name}"
    keys = [k for k in SOURCE_KEYS if isinstance(source, dict) and k in source]
    if len(keys) != 1:
        spec.problems.append(
            f"{label}: a source is an object with exactly one of {', '.join(SOURCE_KEYS[:4])}; "
            f"got {source!r}."
        )
        return None
    kind = keys[0]
    extra = sorted(set(source) - {kind} - ({"output"} if kind == "step" else set()))
    if extra:
        spec.problems.append(f"{label}: unexpected key(s) {', '.join(extra)} in the source.")
        return None
    if kind == "input":
        return _input_source(source["input"], info, label, spec)
    if kind == "step":
        return _step_source(source, step, info, spec)
    if kind == "value":
        return _value_source(source["value"], step, info, spec)
    return _expression_source(source[kind], kind, label, spec)


def _check_parameters(step: _Step, spec: _Spec) -> None:
    """Check the sources of every parameter a step gives, and that none required is missing."""
    alg, label = step.alg, f"step {step.id}"
    given_all = step.spec.get("parameters") or {}
    names = sorted(i.name for i in step.infos.values() if not i.is_output)
    for name, given in given_all.items():
        info = step.infos.get(name)
        problem = None
        if info is None:
            problem = (
                f"{alg.id()} has no parameter '{name}'."
                + _close(name, names)
                + f" Parameters: {', '.join(names)}."
            )
        elif info.is_output:
            problem = (
                f"{name} is an output destination. Name it under outputs to make it a result "
                "of the model, or leave it out (it is then temporary)."
            )
        elif isinstance(given, list) and info.type != "multilayer":
            problem = f"{name} takes one source, not a list."
        elif given == []:
            problem = f"{name} has an empty list of sources."
        if problem or info is None:
            spec.problems.append(f"{label}: {problem}")
            continue
        items = given if isinstance(given, list) else [given]
        made = [_check_source(step, info, item, spec) for item in items]
        if all(m is not None for m in made):
            step.sources[name] = made
    for info in step.infos.values():
        required = not info.optional and info.default is None and not info.is_output
        if required and info.name not in given_all:
            spec.problems.append(
                f"{label}: required parameter {info.name} ({info.type}) of {alg.id()} has no "
                "source."
            )


def _check_step(step: _Step, spec: _Spec) -> None:
    from mcp_for_qgis_host.toolsets.processing import find_algorithm

    label = f"step {step.id}"
    try:
        alg = find_algorithm(step.spec["algorithm"])
    except ToolError as exc:
        spec.problems.append(f"{label}: {exc.message}" + (f" {exc.hint}" if exc.hint else ""))
        return
    if ensure_processing().algorithmById(alg.id()) is None:
        spec.problems.append(
            f"{label}: '{step.spec['algorithm']}' is not in the Processing toolbox, so a model "
            "cannot call it. Register that model first (models.create with register=true) and "
            "use its model: id."
        )
        return
    step.alg = alg
    infos, _schema = algorithm_schema(alg)
    step.infos = {i.name: i for i in infos}
    _check_parameters(step, spec)
    destinations = sorted(i.name for i in infos if i.is_output)
    for dest, final in (step.spec.get("outputs") or {}).items():
        if dest not in destinations:
            spec.problems.append(
                f"{label}: outputs names '{dest}', which is not an output destination of "
                f"{alg.id()}; it has {', '.join(destinations) or 'none'}."
            )
        elif not isinstance(final, str) or not final.strip():
            spec.problems.append(
                f"{label}: the result name of output {dest} must be a non-empty text."
            )
        elif final in spec.finals:
            spec.problems.append(
                f"{label}: the result name '{final}' is already used by step {spec.finals[final]}."
            )
        else:
            spec.finals[final] = step.id
    for ref in step.spec.get("depends_on") or []:
        if ref == step.id or ref not in spec.steps:
            spec.problems.append(f"{label}: depends_on names '{ref}', which is not another step.")
        elif spec.steps[ref].index > step.index:
            spec.problems.append(f"{label}: depends_on names step '{ref}', which comes later.")
        else:
            step.uses.add(ref)


def _layout(
    inputs: list[str], steps: list[_Step]
) -> tuple[dict[str, tuple[float, float]], dict[str, tuple[float, float]]]:
    """Box centres: inputs in a row on top, steps in rows by how deep they are in the chain.

    Each step gets a column wide enough for its results, which sit half a row below it, so
    no two boxes overlap and the arrows run downwards.
    """
    places = {name: (ORIGIN_X + i * COLUMN, ORIGIN_Y) for i, name in enumerate(inputs)}
    depth: dict[str, int] = {}
    for step in steps:  # steps only use earlier ones, so one pass is enough
        depth[step.id] = 1 + max((depth[u] for u in step.uses), default=0)
    used: dict[int, float] = {}
    step_places: dict[str, tuple[float, float]] = {}
    for step in steps:
        row = depth[step.id]
        x = used.get(row, ORIGIN_X)
        step_places[step.id] = (x, ORIGIN_Y + row * ROW)
        used[row] = x + COLUMN * max(1, len(step.spec.get("outputs") or {}))
    return places, step_places


def _check_spec(
    name: str, inputs: list[ModelInput], steps: list[ModelStep], result: ToolResult[Any]
) -> tuple[list[tuple[str, Any]], _Spec]:
    """Check a whole spec. Returns the input definitions and the checked steps.

    Raises:
        ToolError: ``invalid_arguments`` listing every problem.
    """
    spec = _Spec(result)
    problems = spec.problems
    if not name.strip():
        problems.append("name is empty.")
    if not steps:
        problems.append("steps is empty: a model needs at least one step.")
    for given in inputs:
        iname = given["name"]
        if not IDENTIFIER.match(iname):
            problems.append(
                f"input {iname!r}: names use letters, digits and underscore, starting with a "
                "letter (they become @variables in expressions)."
            )
        elif iname in spec.inputs:
            problems.append(f"input {iname}: the name is used twice.")
        else:
            spec.inputs[iname] = given["type"]
    layer_inputs = {n for n, kind in spec.inputs.items() if kind in LAYER_TYPES}
    definitions = []
    seen: set[str] = set()
    for given in inputs:
        if given["name"] in spec.inputs and given["name"] not in seen:
            seen.add(given["name"])
            definitions.append((given["name"], input_definition(given, layer_inputs, problems)))
    for index, step_spec in enumerate(steps):
        sid = step_spec["id"]
        if not IDENTIFIER.match(sid):
            problems.append(
                f"step {sid!r}: ids use letters, digits and underscore, starting with a letter."
            )
        elif sid in spec.steps:
            problems.append(f"step {sid}: the id is used twice.")
        else:
            spec.steps[sid] = _Step(step_spec, index)
    for step in spec.steps.values():
        _check_step(step, spec)
    if problems:
        raise ToolError(
            f"The model spec has {len(problems)} problem(s); nothing was saved.",
            code="invalid_arguments",
            hint="Fix every listed problem. processing.describe shows an algorithm's "
            "parameters and outputs.",
            details={"problems": problems},
        )
    return definitions, spec


def _add_step(model: Any, step: _Step, place: tuple[float, float]) -> None:
    from qgis.core import (
        QgsProcessingModelChildAlgorithm,
        QgsProcessingModelChildDependency,
        QgsProcessingModelOutput,
    )
    from qgis.PyQt.QtCore import QPointF

    x, y = place
    child = QgsProcessingModelChildAlgorithm(step.alg.id())
    child.setChildId(step.id)
    child.setDescription(step.spec.get("description") or step.alg.displayName())
    child.setPosition(QPointF(x, y))
    for pname, sources in step.sources.items():
        child.addParameterSources(pname, sources)
    outputs = {}
    for slot, (dest, final) in enumerate((step.spec.get("outputs") or {}).items()):
        out = QgsProcessingModelOutput(final, final)
        out.setChildId(step.id)
        out.setChildOutputName(dest)
        out.setMandatory(True)  # always produced: a temporary output when no path is given
        out.setPosition(QPointF(x + BOX_WIDTH / 2 + slot * COLUMN, y + ROW / 2))
        outputs[final] = out
    child.setModelOutputs(outputs)
    depends = step.spec.get("depends_on") or []
    if depends:
        child.setDependencies([QgsProcessingModelChildDependency(d) for d in depends])
    model.addChildAlgorithm(child)


def build_model(
    name: str,
    *,
    group: str,
    description: str,
    inputs: list[ModelInput],
    steps: list[ModelStep],
    result: ToolResult[Any],
) -> Any:
    """Check a spec completely, then build the model (in memory; nothing is written).

    Raises:
        ToolError: ``invalid_arguments`` listing every problem of the spec, or
            ``invalid_model`` if QGIS itself rejects the finished model.
    """
    from qgis.core import QgsProcessingModelAlgorithm, QgsProcessingModelParameter
    from qgis.PyQt.QtCore import QPointF

    ensure_processing()
    definitions, spec = _check_spec(name, inputs, steps, result)
    model = QgsProcessingModelAlgorithm(name.strip(), group.strip())
    if description.strip():
        text = description.strip()
        model.setHelpContent({"ALG_DESC": text, "SHORT_DESCRIPTION": text.split("\n", 1)[0]})
    ordered = list(spec.steps.values())
    input_places, step_places = _layout([n for n, _ in definitions], ordered)
    for iname, definition in definitions:
        component = QgsProcessingModelParameter(iname)
        component.setPosition(QPointF(*input_places[iname]))
        model.addModelParameter(definition, component)
    for step in ordered:
        _add_step(model, step, step_places[step.id])
    if hasattr(model, "setParameterOrder"):
        model.setParameterOrder([n for n, _ in definitions])

    issues: list[str] = []
    for step in ordered:
        ok, found = model.validateChildAlgorithm(step.id)
        if not ok:
            issues += [f"step {step.id}: {plain(i)}" for i in found]
    can, message = model.canExecute()
    if not can:
        issues.append(plain(message))
    if issues:
        raise ToolError(
            f"QGIS rejects the model: {len(issues)} problem(s); nothing was saved.",
            code="invalid_model",
            hint="Fix the listed problems in the spec.",
            details={"problems": issues},
        )
    if not spec.finals:
        result.warn(
            "no_model_outputs",
            "No step names a result under outputs, so the model keeps nothing: every output is "
            "temporary and dropped when it finishes (step values such as statistics are still "
            "returned by processing.run).",
            Severity.WARNING,
        )
    return model
