# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Processing models (``.model3``): find them, load them and read them back as a spec.

A model is a saved chain of Processing algorithms that the QGIS Model Designer opens. QGIS
keeps models in three places: files in the profile's ``processing/models`` folder (provider
``model``, shown in the Processing toolbox), definitions stored inside the project (provider
``project``) and loose ``.model3`` files anywhere.

One rule keeps runs honest: a model that has a file is **read from that file at call time**.
The registry's copy can be stale (the file was changed in QGIS Desktop, or by an agent while
a background worker was already running), and a stale model computes something else than the
one the caller just described.
"""

from __future__ import annotations

import difflib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from mcp_for_qgis_host.paths import existing_file
from mcp_for_qgis_host.processing_params import (
    DESTINATION_TYPES,
    _is_integer_param,
    describe_parameter,
    is_hidden,
    param_kind,
)
from mcp_for_qgis_host.runtime import ensure_processing
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult

MODEL_SUFFIX = ".model3"


def source_file(model: Any) -> str:
    r"""The model's ``.model3`` file as the platform writes paths ("" if it has none).

    QGIS 4 answers ``C:/dir/m.model3`` on Windows, QGIS 3 ``C:\dir\m.model3``.
    """
    path = model.sourceFilePath()
    return os.path.normpath(path) if path else ""


#: Providers that hold models: the profile's models folder and the project.
MODEL_PROVIDERS = {"model": "profile", "project": "project"}
_TAG_RE = re.compile(r"<[^>]+>")
_HUGE = 1e300
#: Geometry restriction of a vector input, as written in a spec.
GEOMETRIES = {"point": "VectorPoint", "line": "VectorLine", "polygon": "VectorPolygon"}


class _InputRequired(TypedDict):
    name: str
    type: str


class ModelInput(_InputRequired, total=False):
    """One input of a model (a parameter the person running the model fills in).

    Args:
        name: Identifier (letters, digits, underscore). Steps refer to it as
            ``{"input": name}``; expressions as ``@name``.
        type: source (vector features), vector, raster, layer (any map layer), multilayer,
            number, distance, string, boolean, enum, field, band, crs, extent, expression,
            file or point.
        description: Label shown in the model's dialog (default: the name).
        optional: The input may be left empty.
        default: Value used when the input is not given (an enum default by label).
        parent: For distance, field, band and expression: the name of the layer input it
            belongs to. A distance with a parent is checked against that layer's CRS units
            when the model runs (degrees are not metres).
        options: Labels of an enum input.
        multiple: An enum, field or band input takes a list.
        geometry: point, line or polygon: restrict a source/vector input to that geometry.
        integer: A number input holds whole numbers only.
        minimum: Smallest number or distance accepted.
        maximum: Largest number or distance accepted.
    """

    description: str
    optional: bool
    default: Any
    parent: str
    options: list[str]
    multiple: bool
    geometry: str
    integer: bool
    minimum: float
    maximum: float


class _StepRequired(TypedDict):
    id: str
    algorithm: str


class ModelStep(_StepRequired, total=False):
    """One step of a model: a Processing algorithm and where each parameter comes from.

    Args:
        id: Identifier of the step (letters, digits, underscore), unique in the model.
        algorithm: Algorithm id, e.g. ``native:buffer`` (see processing.describe).
        parameters: Where each algorithm parameter gets its value, keyed by parameter name:
            ``{"input": "<model input>"}``, ``{"step": "<earlier step id>", "output":
            "<its output name, e.g. OUTPUT>"}``, ``{"value": <fixed value>}`` (as
            processing.run takes it: enum by label, numbers as numbers) or ``{"expression":
            "<QGIS expression>"}`` (evaluated when the step starts; model inputs are
            ``@name``). A multilayer parameter also takes a list of these. Parameters left
            out keep the algorithm's default. Output destinations are not set here.
        outputs: Outputs of this step that are results of the model:
            ``{"<output parameter, e.g. OUTPUT>": "<name of the result>"}``. Other outputs
            are temporary and dropped when the model finishes.
        description: Label of the step's box in the Model Designer (default: the
            algorithm's name).
        depends_on: Ids of earlier steps that must finish first although none of their
            outputs is used here.
    """

    parameters: dict[str, Any]
    outputs: dict[str, str]
    description: str
    depends_on: list[str]


@dataclass
class ModelOutputInfo:
    """One result of a model.

    Args:
        name: Parameter name to pass to ``processing.run`` to choose where the result is
            written (omit it for a temporary output).
        type: QGIS output type (``outputVector``, ``outputRaster``, ...).
        description: Name of the result as the model shows it.
        step: Step that produces it.
        output: That step's output parameter.
        optional: True if the result is only produced when a destination is given.
    """

    name: str
    type: str
    description: str
    step: str | None = None
    output: str | None = None
    optional: bool = False


@dataclass
class ModelInfo:
    """A model read back as the spec ``models.create`` takes.

    Args:
        id: Algorithm id (``model:<name>`` or ``project:<name>``), or ``None`` for a model
            file that is not in the Processing toolbox.
        name: Model name.
        group: Toolbox group.
        description: What the model does.
        source: ``profile`` (toolbox models folder), ``project`` or ``file``.
        path: The ``.model3`` file, if the model has one.
        run_with: Pass this as ``algorithm`` to ``processing.run`` / ``processing.describe``.
        inputs: Model inputs, in the shape ``models.create`` takes.
        steps: Steps in running order, in the shape ``models.create`` takes.
        outputs: Results of the model and the ``processing.run`` parameter of each.
        valid: False if QGIS cannot run the model as it is.
        problems: Why not (missing algorithm, a required parameter with no value, ...).
    """

    id: str | None
    name: str
    group: str
    description: str
    source: str
    path: str | None
    run_with: str
    inputs: list[dict[str, Any]] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    outputs: list[ModelOutputInfo] = field(default_factory=list)
    valid: bool = True
    problems: list[str] = field(default_factory=list)


@dataclass
class ModelSummary:
    """One model QGIS knows.

    Args:
        id: Algorithm id; pass it to ``processing.run`` or ``models.describe``.
        name: Model name.
        group: Toolbox group.
        source: ``profile`` (toolbox models folder) or ``project`` (stored in the project).
        path: The ``.model3`` file, for profile models.
        inputs: ``[{"name", "type", "optional"}]``.
        outputs: ``[{"name", "type"}]``: results and their ``processing.run`` parameter.
        valid: False if QGIS cannot run it (``models.describe`` says why).
    """

    id: str
    name: str
    group: str
    source: str
    path: str | None
    inputs: list[dict[str, Any]]
    outputs: list[dict[str, Any]]
    valid: bool


def plain(text: str) -> str:
    """QGIS validation messages without their HTML tags."""
    return re.sub(r"\s+", " ", _TAG_RE.sub("", text or "")).strip(" :")


def is_model(alg: Any) -> bool:
    """True for a Processing model (of any provider, or loaded from a file)."""
    from qgis.core import QgsProcessingModelAlgorithm

    return isinstance(alg, QgsProcessingModelAlgorithm)


def is_model_reference(ref: str) -> bool:
    """True if ``ref`` names a model by file or by its toolbox id."""
    return ref.lower().endswith(MODEL_SUFFIX) or ref.startswith("model:")


def model_provider() -> Any:
    """The provider behind the Processing toolbox's Models group."""
    return ensure_processing().providerById("model")


def models_folder() -> Path:
    """The folder QGIS loads toolbox models from (the first one, if several are set)."""
    from qgis.core import QgsProcessingUtils

    if hasattr(QgsProcessingUtils, "modelFolders"):
        # QGIS 4.4 moved the model provider to C++; the Python ModelerUtils is gone
        return Path(QgsProcessingUtils.modelFolders()[0])
    from processing.modeler.ModelerUtils import ModelerUtils

    return Path(ModelerUtils.modelsFolders()[0])


def refresh_models() -> None:
    """Make the registry re-read the models folders (files may have been added outside)."""
    provider = model_provider()
    if provider is not None:
        provider.refreshAlgorithms()


def provider_id(alg: Any) -> str:
    """Id of the provider an algorithm belongs to, or ``""``."""
    provider = alg.provider()
    return str(provider.id()) if provider is not None else ""


def load_model_file(path: str) -> Any:
    """Read a ``.model3`` file into a new model.

    Raises:
        ToolError: ``not_found`` / ``invalid_arguments`` for the path, ``invalid_model`` if
            QGIS cannot read the file as a model.
    """
    from qgis.core import QgsProcessingModelAlgorithm

    ensure_processing()
    file = existing_file(path, "model file")
    if file.suffix.lower() != MODEL_SUFFIX:
        raise ToolError(
            f"'{file.name}' is not a {MODEL_SUFFIX} file.",
            code="invalid_arguments",
            hint="Models made in the QGIS Model Designer are saved as .model3 files.",
        )
    model = QgsProcessingModelAlgorithm()
    if not model.fromFile(str(file)) or not model.name():
        raise ToolError(
            f"'{file}' could not be read as a Processing model.",
            code="invalid_model",
            hint="The file is damaged or is not a QGIS 3 model. models.list shows the models "
            "QGIS knows.",
        )
    model.setSourceFilePath(str(file))
    _attach_provider(model, file)
    return model


def _attach_provider(model: Any, file: Path) -> None:
    """Give a model read from a toolbox file its toolbox identity (``model:<name>``).

    A background worker is handed the file of a toolbox model; its results should still
    name the model as the caller did.
    """
    provider = model_provider()
    if provider is None:
        return

    def known() -> bool:
        return any(
            a.name() == model.name()
            and source_file(a)
            and Path(source_file(a)).resolve() == file.resolve()
            for a in provider.algorithms()
        )

    try:
        in_toolbox = models_folder().resolve() in file.resolve().parents
    except OSError:
        in_toolbox = False
    if not known() and in_toolbox:
        provider.refreshAlgorithms()
    if known():
        model.setProvider(provider)


def load_model(ref: str) -> Any:
    """A model by toolbox id (``model:name``, ``project:name``), bare name or file path.

    A model that has a file is read from the file, so it is never a stale copy.

    Raises:
        ToolError: ``not_found`` with the known models, or the errors of
            :func:`load_model_file`.
    """
    reg = ensure_processing()
    if ref.lower().endswith(MODEL_SUFFIX):
        return load_model_file(ref)
    found = _registered(reg, ref)
    if found is None:
        refresh_models()
        found = _registered(reg, ref)
    if found is None:
        known = [a.id() for a in registered_models()]
        close = difflib.get_close_matches(ref, known, n=5, cutoff=0.4)
        raise ToolError(
            f"No Processing model '{ref}'.",
            code="not_found",
            hint=(f"Did you mean {', '.join(close)}? " if close else "")
            + "models.list shows the models QGIS knows; a model file is given by its absolute "
            f"{MODEL_SUFFIX} path.",
            details={"models": known[:100]},
        )
    return fresh(found)


def fresh(model: Any) -> Any:
    """The model as its file defines it now (the registry's copy if it has no file)."""
    from qgis.core import QgsProcessingModelAlgorithm

    path = source_file(model)
    if not path or not Path(path).is_file():
        return model
    current = QgsProcessingModelAlgorithm()
    if not current.fromFile(path) or not current.name():
        raise ToolError(
            f"The file of model '{model.name()}' ('{path}') can no longer be read as a model.",
            code="invalid_model",
            hint="It was changed outside QGIS. Restore it or create the model again.",
        )
    current.setSourceFilePath(path)
    if model.provider() is not None and current.name() == model.name():
        current.setProvider(model.provider())
    return current


def registered_models() -> list[Any]:
    """Every model in the registry: toolbox models first, then project models."""
    reg = ensure_processing()
    out: list[Any] = []
    for prov in MODEL_PROVIDERS:
        provider = reg.providerById(prov)
        if provider is not None:
            out += sorted((a for a in provider.algorithms() if is_model(a)), key=lambda a: a.id())
    return out


def _registered(reg: Any, ref: str) -> Any:
    if ":" in ref:
        alg = reg.algorithmById(ref)
        return alg if alg is not None and is_model(alg) else None
    matches = [a for a in registered_models() if a.name() == ref]
    if len(matches) > 1:
        ids = [a.id() for a in matches]
        raise ToolError(
            f"Several models are named '{ref}': {', '.join(ids)}.",
            code="ambiguous_algorithm",
            hint="Pass the full id.",
            details={"candidates": ids},
        )
    return matches[0] if matches else None


def run_reference(model: Any) -> str:
    """What to pass to ``processing.run`` to run exactly this model.

    The file path when there is one (any QGIS process can load it, and it is never stale),
    else the registry id.
    """
    path = source_file(model)
    if path and Path(path).is_file():
        return str(path)
    return str(model.id())


def public_id(model: Any) -> str | None:
    """The model's registry id, or ``None`` for a file that is not registered."""
    return str(model.id()) if provider_id(model) in MODEL_PROVIDERS else None


def source_kinds() -> dict[str, Any]:
    """The parameter-source kinds of a model step, by name (the enum moved in QGIS 3.34)."""
    from qgis.core import Qgis, QgsProcessingModelChildParameterSource

    enum = getattr(Qgis, "ProcessingModelChildParameterSource", None)
    holder = enum if enum is not None else QgsProcessingModelChildParameterSource
    names = ("ModelParameter", "ChildOutput", "StaticValue", "Expression", "ExpressionText")
    return {name: getattr(holder, name) for name in names}


def source_type(name: str) -> Any:
    """A Processing source type (``VectorPoint``, ``MapLayer``) across QGIS versions."""
    from qgis.core import Qgis, QgsProcessing

    enum = getattr(Qgis, "ProcessingSourceType", None)
    if enum is not None:
        return getattr(enum, name)
    return getattr(QgsProcessing, f"Type{name}")


def model_problems(model: Any) -> list[str]:
    """Why QGIS cannot run the model; empty if it can."""
    problems: list[str] = []
    ok, issues = model.validate()
    if not ok:
        problems += [plain(i) for i in issues]
    can, message = model.canExecute()
    if not can and plain(message) and plain(message) not in problems:
        problems.append(plain(message))
    return problems


def ordered_steps(model: Any) -> list[Any]:
    """The model's steps so that each comes after the steps it uses."""
    children = dict(model.childAlgorithms())
    waiting = {
        cid: {d for d in model.dependsOnChildAlgorithms(cid) if d in children and d != cid}
        for cid in children
    }

    def place(cid: str) -> tuple[float, float, str]:
        pos = children[cid].position()
        return (pos.y(), pos.x(), cid)

    done: list[str] = []
    while waiting:
        ready = sorted((c for c, deps in waiting.items() if deps <= set(done)), key=place)
        if not ready:  # a cycle in a damaged file: keep the rest in a stable order
            ready = sorted(waiting, key=place)
        done.append(ready[0])
        del waiting[ready[0]]
    return [children[cid] for cid in done]


def input_spec(param: Any) -> dict[str, Any]:
    """A model input as :class:`ModelInput` (only the keys that carry something)."""
    info = describe_parameter(param)
    spec: dict[str, Any] = {"name": info.name, "type": info.type}
    if param.description() and param.description() != info.name:
        spec["description"] = param.description()
    if info.optional:
        spec["optional"] = True
    if info.default is not None:
        spec["default"] = info.default
    if info.parent:
        spec["parent"] = info.parent
    if info.options:
        spec["options"] = [o.value for o in info.options]
    if info.multiple and info.type != "multilayer":
        spec["multiple"] = True
    if info.type in ("source", "vector"):
        kinds = {int(t) for t in param.dataTypes()}
        for label, name in GEOMETRIES.items():
            if kinds == {int(source_type(name))}:
                spec["geometry"] = label
    if info.type in ("number", "distance"):
        if info.type == "number" and _is_integer_param(param):
            spec["integer"] = True
        lo, hi = param.minimum(), param.maximum()
        if lo is not None and abs(lo) < _HUGE:
            spec["minimum"] = lo
        if hi is not None and abs(hi) < _HUGE:
            spec["maximum"] = hi
    return spec


def _jsonable(value: Any) -> Any:
    from qgis.core import QgsCoordinateReferenceSystem

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, QgsCoordinateReferenceSystem):
        return value.authid() or value.toWkt()
    return str(value)


def _static_value(value: Any, param: Any) -> Any:
    """A stored fixed value as an agent would write it (enum indexes become labels)."""
    value = _jsonable(value)
    if param is None or param_kind(param) != "enum":
        return value
    if getattr(param, "usesStaticStrings", lambda: False)():
        return value
    labels = [str(o) for o in param.options()]

    def label(item: Any) -> Any:
        if isinstance(item, str) and item.strip().isdigit():
            item = int(item)
        if isinstance(item, int) and not isinstance(item, bool) and 0 <= item < len(labels):
            return labels[item]
        return item

    return [label(v) for v in value] if isinstance(value, list) else label(value)


def source_spec(source: Any, param: Any) -> dict[str, Any] | None:
    """One parameter source of a step as the spec writes it; ``None`` for unknown kinds."""
    kinds = source_kinds()
    kind = source.source()
    if kind == kinds["ModelParameter"]:
        return {"input": source.parameterName()}
    if kind == kinds["ChildOutput"]:
        return {"step": source.outputChildId(), "output": source.outputName()}
    if kind == kinds["StaticValue"]:
        return {"value": _static_value(source.staticValue(), param)}
    if kind == kinds["Expression"]:
        return {"expression": source.expression()}
    if kind == kinds["ExpressionText"]:
        return {"expression_text": source.expressionText()}
    return None


def step_spec(child: Any) -> dict[str, Any]:
    """A model step as :class:`ModelStep`."""
    alg = child.algorithm()
    spec: dict[str, Any] = {"id": child.childId(), "algorithm": child.algorithmId()}
    if child.description() and (alg is None or child.description() != alg.displayName()):
        spec["description"] = child.description()
    parameters: dict[str, Any] = {}
    for name, sources in sorted(child.parameterSources().items()):
        param = alg.parameterDefinition(name) if alg is not None else None
        if param is not None and param_kind(param) in DESTINATION_TYPES:
            continue  # destinations are model results (``outputs``) or temporary
        found = [s for s in (source_spec(src, param) for src in sources) if s is not None]
        if found:
            parameters[name] = found[0] if len(found) == 1 else found
    spec["parameters"] = parameters
    outputs = {out.childOutputName(): name for name, out in child.modelOutputs().items()}
    if outputs:
        spec["outputs"] = dict(sorted(outputs.items()))
    depends = sorted(d.childId for d in child.dependencies())
    if depends:
        spec["depends_on"] = depends
    return spec


def output_infos(model: Any) -> list[ModelOutputInfo]:
    """The model's results with the ``processing.run`` parameter that places each."""
    from mcp_for_qgis_host.processing_params import has_flag

    out_types = {o.name(): o.type() for o in model.outputDefinitions()}
    origin: dict[str, tuple[str, str]] = {}
    for child in model.childAlgorithms().values():
        for final, component in child.modelOutputs().items():
            param = model.modelParameterFromChildIdAndOutputName(child.childId(), final)
            if param is not None:
                origin[param.name()] = (child.childId(), component.childOutputName())
    infos = []
    for param in model.destinationParameterDefinitions():
        if is_hidden(param):
            continue
        step, output = origin.get(param.name(), (None, None))
        infos.append(
            ModelOutputInfo(
                name=param.name(),
                type=out_types.get(param.name(), param.type()),
                description=param.description() or param.name(),
                step=step,
                output=output,
                optional=has_flag(param, "Optional"),
            )
        )
    return infos


def model_inputs(model: Any) -> list[Any]:
    """Parameter definitions of the model's inputs (not its output destinations)."""
    components = model.parameterComponents()
    ordered = getattr(model, "orderedParameters", None)
    names = [c.parameterName() for c in ordered()] if ordered is not None else sorted(components)
    names += [n for n in sorted(components) if n not in names]
    params = [model.parameterDefinition(n) for n in names]
    return [p for p in params if p is not None]


def describe_model(model: Any) -> ModelInfo:
    """Everything about a model, in the shape ``models.create`` takes."""
    help_content = model.helpContent() or {}
    problems = model_problems(model)
    source = MODEL_PROVIDERS.get(provider_id(model), "file")
    path = source_file(model) or None
    return ModelInfo(
        id=public_id(model),
        name=model.name(),
        group=model.group(),
        description=str(help_content.get("ALG_DESC") or model.shortDescription() or ""),
        source=source,
        path=path,
        run_with=run_reference(model),
        inputs=[input_spec(p) for p in model_inputs(model)],
        steps=[step_spec(c) for c in ordered_steps(model)],
        outputs=output_infos(model),
        valid=not problems,
        problems=problems,
    )


def summarise_model(model: Any) -> ModelSummary:
    """The short form used by ``models.list``."""
    inputs = []
    for param in model_inputs(model):
        info = describe_parameter(param)
        inputs.append({"name": info.name, "type": info.type, "optional": info.optional})
    return ModelSummary(
        id=str(model.id()),
        name=model.name(),
        group=model.group(),
        source=MODEL_PROVIDERS.get(provider_id(model), "file"),
        path=source_file(model) or None,
        inputs=inputs,
        outputs=[{"name": o.name, "type": o.type} for o in output_infos(model)],
        valid=not model_problems(model),
    )


def step_values(model: Any, results: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The plain values (numbers, text, booleans) each step of a finished model returned.

    A model's own outputs are layers and files only; a step such as *Basic statistics for
    fields* returns numbers that would otherwise be lost.
    """
    plain_types = {"outputNumber", "outputString", "outputBoolean"}
    out: dict[str, dict[str, Any]] = {}
    children = model.childAlgorithms()
    for step, values in (results.get("CHILD_RESULTS") or {}).items():
        child = children.get(step)
        alg = child.algorithm() if child is not None else None
        if alg is None or not isinstance(values, dict):
            continue
        kept = {}
        for definition in alg.outputDefinitions():
            value = values.get(definition.name())
            if definition.type() in plain_types and isinstance(value, (bool, int, float, str)):
                kept[definition.name()] = value
        if kept:
            out[str(step)] = kept
    return out


def model_unit_warnings(
    model: Any, values: dict[str, Any], layers: dict[str, Any], result: ToolResult[Any]
) -> None:
    """Warn about unit traps inside a model, as ``processing.run`` does for a single step.

    Looks at steps whose layer comes straight from a model input: a distance that is fixed
    in the model (or fed by a plain number input) on a layer in degrees, and terrain
    algorithms on a geographic DEM. Layers made by earlier steps are not known before the
    run, so they are not checked.
    """
    from mcp_for_qgis_host.outputs import TERRAIN_ALGORITHMS

    kinds = source_kinds()

    def number(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    for child in ordered_steps(model):
        alg = child.algorithm()
        if alg is None or not child.isActive():
            continue
        sources = child.parameterSources()

        def input_layer(name: str, sources: dict[str, Any] = sources) -> Any:
            found = sources.get(name) or []
            if len(found) == 1 and found[0].source() == kinds["ModelParameter"]:
                return layers.get(found[0].parameterName())
            return None

        def fixed(name: str, sources: dict[str, Any] = sources, alg: Any = alg) -> tuple[bool, Any]:
            """(known, value) of a parameter that does not depend on an earlier step."""
            found = sources.get(name) or []
            if not found:
                definition = alg.parameterDefinition(name)
                return True, definition.defaultValue() if definition is not None else None
            if len(found) != 1:
                return False, None
            if found[0].source() == kinds["StaticValue"]:
                return True, found[0].staticValue()
            if found[0].source() == kinds["ModelParameter"]:
                definition = model.parameterDefinition(found[0].parameterName())
                if definition is None:
                    return False, None
                if param_kind(definition) == "distance" and definition.parentParameterName():
                    return False, None  # processing.run checks a distance input itself
                return True, values.get(definition.name(), definition.defaultValue())
            return False, None

        for param in alg.parameterDefinitions():
            if param_kind(param) != "distance" or not param.parentParameterName():
                continue
            layer = input_layer(param.parentParameterName())
            known, value = fixed(param.name())
            amount = number(value) if known else None
            if layer is None or amount is None or not layer.crs().isGeographic():
                continue
            result.warn(
                "distance_in_degrees",
                f"Step '{child.childId()}' ({alg.id()}): {param.name()}={amount:g} is measured "
                f"in the units of '{layer.name()}', which is in a geographic CRS "
                f"({layer.crs().authid()}): that is {amount:g} degrees (about "
                f"{abs(amount) * 111:.0f} km at the equator), not metres. Reproject the layer "
                "to a metric CRS first.",
                Severity.CRITICAL if abs(amount) >= 1 else Severity.WARNING,
                parameter=param.name(),
                step=child.childId(),
            )
        dem = input_layer("INPUT")
        if alg.id() in TERRAIN_ALGORITHMS and dem is not None and dem.crs().isGeographic():
            scale = None
            for name in ("SCALE", "Z_FACTOR"):
                known, value = fixed(name) if alg.parameterDefinition(name) else (False, None)
                scale = number(value) if known and scale is None else scale
            compensated = scale is not None and abs(scale - 1.0) > 1e-9
            result.warn(
                "terrain_on_geographic_dem",
                f"Step '{child.childId()}' ({alg.id()}): '{dem.name()}' is in a geographic CRS "
                f"({dem.crs().authid()}): horizontal units are degrees but elevations are "
                "metres, so slope/aspect/hillshade come out wrong (slope near 90 degrees). "
                "Reproject the DEM to a metric CRS (e.g. its UTM zone) first.",
                Severity.WARNING if compensated else Severity.CRITICAL,
                layer=dem.name(),
                step=child.childId(),
            )
