# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""``processing`` toolset: find, describe and run any QGIS Processing algorithm.

Rather than one MCP tool per algorithm (700+), agents search, then ``describe`` an algorithm to
get its generated JSON Schema, then ``run`` it. ``run`` validates against that same schema,
resolves layers by name, checks output paths, warns about unit mistakes before running, and
measures every output afterwards.
"""

from __future__ import annotations

import difflib
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orogen_protocol import CallContext, Severity, ToolError, ToolResult, Toolset, tool
from orogen_protocol.validation import validate
from orogen_qgis.describe import redact
from orogen_qgis.outputs import (
    FILE_OUTPUT_TYPES,
    LAYER_OUTPUT_TYPES,
    TERRAIN_ALGORITHMS,
    OutputSummary,
    check_file_output,
    check_hydrology,
    check_value_ranges,
    summarise_layer,
)
from orogen_qgis.processing_params import (
    LAYER_TYPES,
    RISKY_DEFAULTS,
    TEMPORARY_OUTPUT,
    ParameterInfo,
    algorithm_schema,
    check_fields,
    destination_value,
    extent_value,
    has_flag,
    is_hidden,
    resolve_enum,
    resolve_layer_value,
)
from orogen_qgis.runtime import ensure_processing
from orogen_qgis.toolsets.layers import unique_layer_name

PROVIDER_PREFERENCE = ("native", "qgis", "gdal", "grass", "3d")
_TAG_RE = re.compile(r"<[^>]+>")
LOG_TAIL = 30
STOPWORDS = {
    "a", "an", "the", "to", "of", "for", "in", "on", "by", "and", "or", "with", "from", "into",
    "how", "do", "i", "my", "me", "please", "layer", "layers", "using", "tool", "algorithm",
}  # fmt: skip


@dataclass
class AlgorithmSummary:
    """One search hit."""

    id: str
    name: str
    provider: str
    group: str
    summary: str


@dataclass
class OutputInfo:
    """An output an algorithm produces."""

    name: str
    type: str
    description: str


@dataclass
class AlgorithmInfo:
    """Everything needed to call an algorithm correctly.

    Args:
        id: Algorithm id to pass to ``processing.run``.
        name: Display name.
        provider: Provider id (``native``, ``gdal``, ``grass``, ...).
        group: Toolbox group.
        description: Help text.
        parameters: Parameters with types, options, units and defaults.
        outputs: What the algorithm produces.
        input_schema: JSON Schema that ``processing.run``'s ``parameters`` must satisfy.
        help_url: Full documentation, when known.
    """

    id: str
    name: str
    provider: str
    group: str
    description: str
    parameters: list[ParameterInfo]
    outputs: list[OutputInfo]
    input_schema: dict[str, Any]
    help_url: str | None = None


@dataclass
class RunResult:
    """The outcome of a run, with every output measured.

    Args:
        algorithm: Algorithm id.
        outputs: One summary per output: layers added, statistics, counts, plain values.
        elapsed_seconds: Wall-clock run time.
        log: Last lines of the algorithm log.
    """

    algorithm: str
    outputs: list[OutputSummary]
    elapsed_seconds: float
    log: list[str] = field(default_factory=list)


def _plain(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", _TAG_RE.sub("", text or "")).strip()


def _is_deprecated(alg: Any) -> bool:
    from qgis.core import Qgis

    flags_enum = getattr(Qgis, "ProcessingAlgorithmFlag", None)
    flag = getattr(flags_enum, "Deprecated", None) if flags_enum is not None else None
    if flag is None:
        from qgis.core import QgsProcessingAlgorithm

        flag = QgsProcessingAlgorithm.FlagDeprecated
    return bool(alg.flags() & flag)


def find_algorithm(ref: str) -> Any:
    """Return a fresh algorithm instance for an id (``native:buffer``) or unique bare name.

    Raises:
        ToolError: ``not_found`` with suggestions, or ``ambiguous_algorithm``.
    """
    reg = ensure_processing()
    alg = reg.createAlgorithmById(ref)
    if alg is not None:
        return alg
    ids = [a.id() for a in reg.algorithms()]
    if ":" not in ref:
        matches = [i for i in ids if i.split(":", 1)[1] == ref]
        if len(matches) == 1:
            return reg.createAlgorithmById(matches[0])
        if matches:
            raise ToolError(
                f"'{ref}' exists in several providers: {', '.join(matches)}.",
                code="ambiguous_algorithm",
                hint="Pass the full id. native: and qgis: run in-process and are usually fastest.",
                details={"candidates": matches},
            )
    close = difflib.get_close_matches(ref, ids, n=5, cutoff=0.5)
    raise ToolError(
        f"No Processing algorithm with id '{ref}'.",
        code="not_found",
        hint=(f"Did you mean {', '.join(close)}? " if close else "")
        + "Use processing.search to find algorithms by keyword.",
        details={"close": close},
    )


class ProcessingToolset(Toolset):
    """Search, describe and run QGIS Processing algorithms."""

    name = "processing"
    description = "Search, describe and run any of QGIS's Processing algorithms (native, GDAL, \
GRASS, ...). run validates parameters against the algorithm's schema, accepts layer names and enum \
labels, refuses to overwrite files, warns about unit mistakes and measures every output."
    version = "0.1.0"

    @tool(read_only=True, idempotent=True)
    def search(
        self,
        query: str,
        provider: str | None = None,
        limit: int = 15,
        include_deprecated: bool = False,
    ) -> list[AlgorithmSummary]:
        """Find algorithms by keyword in their id, name, tags, group and description.

        Args:
            query: Words to look for, e.g. ``"fill sinks"`` or ``"zonal statistics"``.
            provider: Only this provider (``native``, ``gdal``, ``grass``, ``qgis``, ...).
            limit: Maximum number of results.
            include_deprecated: Also return deprecated algorithms.
        """
        reg = ensure_processing()
        words = [
            w for w in re.split(r"[\s_:,]+", query.lower()) if len(w) > 1 and w not in STOPWORDS
        ]
        scored: list[tuple[float, AlgorithmSummary]] = []
        for alg in reg.algorithms():
            prov = alg.provider().id() if alg.provider() else alg.id().split(":", 1)[0]
            if provider and prov != provider:
                continue
            if not include_deprecated and _is_deprecated(alg):
                continue
            score = _score(alg, words)
            if score <= 0:
                continue
            if prov in PROVIDER_PREFERENCE:
                score += (len(PROVIDER_PREFERENCE) - PROVIDER_PREFERENCE.index(prov)) * 0.01
            summary = _summary(alg)
            scored.append(
                (score, AlgorithmSummary(alg.id(), alg.displayName(), prov, alg.group(), summary))
            )
        scored.sort(key=lambda s: (-s[0], s[1].id))
        return [s for _, s in scored[: max(1, min(limit, 100))]]

    @tool(read_only=True, idempotent=True)
    def describe(self, algorithm: str) -> ToolResult[AlgorithmInfo]:
        """Describe an algorithm: parameters with types, enum options, units and defaults.

        The returned ``input_schema`` is exactly what ``processing.run`` validates against.

        Args:
            algorithm: Algorithm id such as ``native:buffer``, or a bare name if unique.
        """
        alg = find_algorithm(algorithm)
        params, schema = algorithm_schema(alg)
        info = AlgorithmInfo(
            id=alg.id(),
            name=alg.displayName(),
            provider=alg.provider().id() if alg.provider() else "",
            group=alg.group(),
            description=_algorithm_help(alg),
            help_url=_help_url(alg),
            parameters=params,
            outputs=[
                OutputInfo(o.name(), o.type(), o.description()) for o in alg.outputDefinitions()
            ],
            input_schema=schema,
        )
        result: ToolResult[AlgorithmInfo] = ToolResult(data=info)
        if _is_deprecated(alg):
            result.warn("deprecated", f"{alg.id()} is deprecated; prefer a newer algorithm.")
        return result

    @tool(destructive=False)
    def run(
        self,
        algorithm: str,
        parameters: dict[str, Any],
        ctx: CallContext,
        *,
        add_to_project: bool = True,
        output_names: dict[str, str] | None = None,
        overwrite: bool = False,
    ) -> ToolResult[RunResult]:
        """Run an algorithm and return a measured summary of every output.

        Layers can be given by id or name; enum parameters by label or index. Omitted outputs
        are written to temporary files. Existing files are never overwritten unless
        ``overwrite`` is true, and never when a project layer reads them.

        Args:
            algorithm: Algorithm id such as ``native:buffer``.
            parameters: Parameter values keyed by name (see ``processing.describe``).
            add_to_project: Add layer outputs to the project.
            output_names: Layer names for outputs, keyed by output name (e.g. ``{"OUTPUT":
                "catchment"}``).
            overwrite: Allow replacing existing output files.
            ctx: Call context (progress, cancellation), injected by the registry.
        """
        from qgis.core import QgsProcessingContext, QgsProject

        alg = find_algorithm(algorithm)
        infos, schema = algorithm_schema(alg)
        problems = validate(parameters, schema)
        if problems:
            raise ToolError(
                f"Invalid parameters for {alg.id()}: {len(problems)} problem(s).",
                code="invalid_arguments",
                hint="Fix every listed problem. processing.describe shows each parameter.",
                details={"problems": problems},
            )
        result: ToolResult[RunResult] = ToolResult()
        values, layers = _convert(alg, infos, parameters, overwrite=overwrite)
        _pre_run_warnings(alg, infos, given=parameters, values=values, layers=layers, result=result)

        context = QgsProcessingContext()
        context.setProject(QgsProject.instance())
        ok, message = alg.checkParameterValues(values, context)
        if not ok:
            raise ToolError(
                f"{alg.id()} rejected the parameters: {message}",
                code="invalid_arguments",
                hint="processing.describe lists each parameter's type and options.",
            )

        feedback = _make_feedback(ctx)
        started = time.monotonic()
        outputs, ran = alg.run(values, context, feedback)
        elapsed = round(time.monotonic() - started, 3)
        log = list(feedback.orogen_lines)[-LOG_TAIL:]
        if not ran or feedback.isCanceled():
            raise ToolError(
                f"{alg.id()} failed"
                + (" (cancelled)." if feedback.isCanceled() else ".")
                + _first_error(feedback),
                code="cancelled" if feedback.isCanceled() else "algorithm_failed",
                hint="Read the log in details. Nothing was added to the project.",
                details={"log": [redact(line) for line in log]},
            )

        summaries = _collect_outputs(
            alg,
            outputs or {},
            context,
            result,
            add_to_project=add_to_project,
            names=output_names or {},
        )
        check_value_ranges(alg.id(), parameters, summaries, result)
        check_hydrology(alg.id(), summaries, result)
        result.data = RunResult(
            alg.id(), list(summaries.values()), elapsed, [redact(line) for line in log]
        )
        return result


def _command(alg: Any) -> str | None:
    """The command-line tool a GDAL-provider algorithm wraps (``gdalbuildvrt``), if any."""
    fn = getattr(alg, "commandName", None)
    try:
        name = fn() if callable(fn) else None
    except (TypeError, RuntimeError):
        return None
    return str(name) if name else None


def _help_url(alg: Any) -> str | None:
    url = alg.helpUrl() if hasattr(alg, "helpUrl") else ""
    if url:
        return str(url)
    cmd = _command(alg)
    if cmd and alg.id().startswith("gdal:"):
        return f"https://gdal.org/en/stable/programs/{cmd}.html"
    return None


def _summary(alg: Any) -> str:
    text = _plain(alg.shortDescription() or "").split("\n", 1)[0][:200]
    if text:
        return text
    cmd = _command(alg)
    return f"Runs the GDAL command {cmd}." if cmd and alg.id().startswith("gdal:") else ""


def _algorithm_help(alg: Any) -> str:
    text = _plain(alg.shortHelpString() or alg.shortDescription() or "")[:3000]
    if text:
        return text
    cmd, url = _command(alg), _help_url(alg)
    parts = [f"{alg.displayName()} ({alg.group()})."]
    if cmd:
        parts.append(f"Wraps the command-line tool {cmd}; parameters map to its options.")
    if url:
        parts.append(f"Documentation: {url}")
    return " ".join(parts)


def _score(alg: Any, words: list[str]) -> float:
    if not words:
        return 1.0
    fields = {
        "id": (alg.id().lower(), 3.0),
        "name": (alg.displayName().lower(), 3.0),
        "tags": (" ".join(alg.tags()).lower(), 2.0),
        "group": (alg.group().lower(), 1.0),
        "desc": ((alg.shortDescription() or "").lower(), 1.0),
        "outputs": (
            " ".join(f"{o.name()} {o.description()}" for o in alg.outputDefinitions()).lower(),
            1.5,
        ),
        "params": (" ".join(p.description() for p in alg.parameterDefinitions()).lower(), 0.5),
    }
    score = 0.0
    for word in words:
        hit = max((w for text, w in fields.values() if word in text), default=0.0)
        if hit == 0.0:
            return 0.0  # every word must match somewhere
        score += hit
    # An algorithm whose whole name is the query ("slope" -> Slope) beats one that merely
    # mentions it ("DTM filter (slope-based)"); otherwise the more focused (shorter) name wins.
    # Filler words go on both sides, so "reproject a layer" matches "Reproject layer"
    # (and the provider preference then puts native ahead of pdal's "Reproject").
    name = [
        w
        for w in re.sub(r"[^a-z0-9 ]+", " ", alg.displayName().lower()).split()
        if w not in STOPWORDS
    ]
    if name == words:
        score += 3.0
    return score - 0.02 * len(name)


def _convert(
    alg: Any, infos: list[ParameterInfo], given: dict[str, Any], *, overwrite: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Turn agent values into QGIS values. Returns (values, resolved layers by parameter)."""
    by_name = {i.name: i for i in infos}
    values: dict[str, Any] = {}
    layers: dict[str, Any] = {}
    for name, value in given.items():
        info = by_name[name]
        param = alg.parameterDefinition(name)
        if info.type in LAYER_TYPES and isinstance(value, str):
            resolved = resolve_layer_value(name, value)
            if not isinstance(resolved, str):
                layers[name] = resolved
            values[name] = resolved
        elif info.type == "multilayer":
            values[name] = [resolve_layer_value(name, str(v)) for v in value]
        elif info.type == "enum":
            items = value if info.multiple else [value]
            converted = [_enum_value(param, info, v) for v in items]
            values[name] = converted if info.multiple else converted[0]
        elif info.type == "extent":
            values[name] = extent_value(value)
        elif info.is_output:
            values[name] = destination_value(param, info, value, overwrite=overwrite)
        else:
            values[name] = value
    # Required outputs that were omitted go to temporary files.
    for param in alg.parameterDefinitions():
        out_info = by_name.get(param.name())
        if out_info is None or not out_info.is_output or param.name() in values:
            continue
        if not has_flag(param, "Optional") and not is_hidden(param):
            values[param.name()] = TEMPORARY_OUTPUT
    destinations = [i.name for i in infos if i.is_output]
    direct_outputs = [o for o in alg.outputDefinitions() if o.name() not in destinations]
    if destinations and not direct_outputs and not any(n in values for n in destinations):
        raise ToolError(
            f"{alg.id()} would produce nothing: all its outputs are optional and none was given.",
            code="invalid_arguments",
            hint="Request at least one output with an absolute path, or 'TEMPORARY_OUTPUT': "
            + ", ".join(destinations),
            details={"outputs": destinations},
        )
    for info in infos:
        if info.type == "field" and info.name in values and info.parent:
            check_fields(info, values[info.name], layers.get(info.parent))
    return values, layers


def _enum_value(param: Any, info: ParameterInfo, value: Any) -> Any:
    """Index for ordinary enums; the label for enums that use static strings."""
    index = resolve_enum(info, value)
    if getattr(param, "usesStaticStrings", lambda: False)():
        return info.options[index].value
    return index


def _pre_run_warnings(
    alg: Any,
    infos: list[ParameterInfo],
    *,
    given: dict[str, Any],
    values: dict[str, Any],
    layers: dict[str, Any],
    result: ToolResult[Any],
) -> None:
    """Warn about unit and CRS mistakes before the run (benchmark: slope on degrees)."""
    for info in infos:
        if info.type != "distance" or info.name not in values or not info.parent:
            continue
        parent = layers.get(info.parent)
        value = values[info.name]
        if parent is None or not isinstance(value, (int, float)):
            continue
        if parent.crs().isGeographic():
            result.warn(
                "distance_in_degrees",
                f"{info.name}={value} is measured in the units of '{parent.name()}', which is in "
                f"a geographic CRS ({parent.crs().authid()}): that is {value} degrees "
                f"(about {abs(value) * 111:.0f} km at the equator), not metres. Reproject the "
                "layer to a metric CRS first.",
                Severity.CRITICAL if abs(value) >= 1 else Severity.WARNING,
                parameter=info.name,
            )

    for info in infos:
        if info.type == "expression" and isinstance(values.get(info.name), str):
            _check_expression_units(info, values[info.name], layers, result)

    for info in infos:
        if info.caution and info.name not in given:
            severity = RISKY_DEFAULTS[(alg.id(), info.name)][0]
            result.warn(
                "risky_default",
                f"{info.name} was left at its default ({info.default!r}). {info.caution}",
                Severity(severity),
                parameter=info.name,
            )

    dem = layers.get("INPUT")
    if alg.id() in TERRAIN_ALGORITHMS and dem is not None and dem.crs().isGeographic():
        scale = values.get("SCALE", values.get("Z_FACTOR", 1.0))
        compensated = isinstance(scale, (int, float)) and abs(float(scale) - 1.0) > 1e-9
        result.warn(
            "terrain_on_geographic_dem",
            f"'{dem.name()}' is in a geographic CRS ({dem.crs().authid()}): horizontal units are "
            "degrees but elevations are metres, so slope/aspect/hillshade come out wrong (slope "
            "near 90 degrees). Reproject the DEM to a metric CRS (e.g. its UTM zone) first.",
            Severity.WARNING if compensated else Severity.CRITICAL,
            layer=dem.name(),
        )

    crss = {lyr.crs().authid() for lyr in layers.values() if lyr.crs().isValid()}
    if len(crss) > 1:
        result.warn(
            "mixed_crs",
            f"Input layers use different CRSs ({', '.join(sorted(crss))}). QGIS reprojects on the "
            "fly, but results follow the first input's CRS and distances its units.",
            Severity.INFO,
            crs=sorted(crss),
        )


PLANAR_MEASURE = re.compile(r"\b(area|length|perimeter)\s*\(\s*\$geometry", re.IGNORECASE)
ELLIPSOID_MEASURE = re.compile(r"\$(area|length|perimeter)\b", re.IGNORECASE)


def _check_expression_units(
    info: ParameterInfo, expression: str, layers: dict[str, Any], result: ToolResult[Any]
) -> None:
    """Area/length in an expression over a geographic layer: degrees, unless ellipsoidal.

    Real-data test: ``area($geometry)`` on India gave 277.9 (square degrees) while ``$area``
    gave 3.44 million km2; nothing said so.
    """
    layer = layers.get(info.parent or "INPUT")
    if layer is None or not layer.crs().isGeographic():
        return
    crs = layer.crs().authid()
    planar = PLANAR_MEASURE.search(expression)
    if planar:
        fn = planar.group(1).lower()
        result.warn(
            "planar_measure_in_degrees",
            f"{info.name} uses {fn}($geometry) on '{layer.name()}', which is in a geographic CRS "
            f"({crs}): that {fn} is in degrees, not metres. Use ${fn} (ellipsoidal, in metres) "
            "or reproject the layer to a metric CRS first.",
            Severity.CRITICAL,
            parameter=info.name,
        )
    from qgis.core import QgsProject

    ellipsoid = QgsProject.instance().ellipsoid()
    if ELLIPSOID_MEASURE.search(expression) and (not ellipsoid or ellipsoid.upper() == "NONE"):
        result.warn(
            "no_ellipsoid",
            f"{info.name} uses $area/$length on '{layer.name()}' ({crs}), but the project has no "
            "ellipsoid, so they are computed in degrees. Set the project CRS (project.set_crs) "
            "or reproject the layer to a metric CRS first.",
            Severity.CRITICAL,
            parameter=info.name,
        )


def _make_feedback(ctx: CallContext) -> Any:
    from qgis.core import QgsProcessingFeedback

    class Feedback(QgsProcessingFeedback):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__()
            self.orogen_lines: deque[str] = deque(maxlen=500)
            self.orogen_errors: list[str] = []
            self._last = -1
            self._text: str | None = None
            self.progressChanged.connect(self._on_progress)

        def _on_progress(self, progress: float) -> None:
            if ctx.cancelled:
                self.cancel()
            pct = int(progress)
            if pct != self._last:
                self._last = pct
                ctx.report_progress(float(progress), 100.0, self._text)

        def setProgressText(self, text: str) -> None:  # noqa: N802 - Qt override
            self._text = text
            super().setProgressText(text)

        def pushInfo(self, info: str) -> None:  # noqa: N802
            self.orogen_lines.append(info)
            super().pushInfo(info)

        def pushWarning(self, warning: str) -> None:  # noqa: N802
            self.orogen_lines.append(f"WARNING: {warning}")
            super().pushWarning(warning)

        def pushConsoleInfo(self, info: str) -> None:  # noqa: N802
            self.orogen_lines.append(info)
            super().pushConsoleInfo(info)

        def reportError(self, error: str, fatalError: bool = False) -> None:  # noqa: N802, N803
            self.orogen_errors.append(error)
            self.orogen_lines.append(f"ERROR: {error}")
            super().reportError(error, fatalError)

    return Feedback()


def _first_error(feedback: Any) -> str:
    errors = getattr(feedback, "orogen_errors", [])
    return f" {redact(errors[0])}" if errors else ""


def _collect_outputs(
    alg: Any,
    outputs: dict[str, Any],
    context: Any,
    result: ToolResult[Any],
    *,
    add_to_project: bool,
    names: dict[str, str],
) -> dict[str, OutputSummary]:
    """Measure every output, check it exists, and optionally add layers to the project."""
    from qgis.core import QgsProcessingUtils, QgsProject

    project = QgsProject.instance()
    layer_outputs = [o for o in alg.outputDefinitions() if o.type() in LAYER_OUTPUT_TYPES]
    summaries: dict[str, OutputSummary] = {}
    to_add: list[Any] = []
    for out in alg.outputDefinitions():
        name, kind = out.name(), out.type()
        if name not in outputs:
            continue
        value = outputs[name]
        summary = OutputSummary(name=name, type=kind, value=_jsonable(value))
        if kind in LAYER_OUTPUT_TYPES and value:
            check_file_output(name, value)
            layer = QgsProcessingUtils.mapLayerFromString(str(value), context, True)
            if layer is None or not layer.isValid():
                raise ToolError(
                    f"Output {name} could not be opened ('{redact(str(value))}').",
                    code="output_invalid",
                    hint="The algorithm wrote something QGIS cannot read; see the log.",
                    details={"output": name},
                )
            summarise_layer(summary, layer, result)
            if add_to_project:
                store = context.temporaryLayerStore()
                if store.mapLayer(layer.id()) is not None:
                    layer = store.takeMapLayer(layer)
                layer.setName(
                    names.get(name) or _default_layer_name(alg, out, value, layer_outputs)
                )
                to_add.append((summary, layer))
            elif str(value).startswith("memory:") or not Path(str(value)).exists():
                result.warn(
                    "output_not_kept",
                    f"Output {name} is an in-memory layer and add_to_project is false, so it "
                    "is discarded. Pass a file path to keep it.",
                    Severity.INFO,
                )
        elif kind in FILE_OUTPUT_TYPES:
            check_file_output(name, value)
        summaries[name] = summary
    for summary, layer in to_add:  # only after every output passed its checks
        layer.setName(unique_layer_name(project, layer.name()))
        project.addMapLayer(layer)
        summary.layer_id, summary.layer_name = layer.id(), layer.name()
    if to_add:
        project.setDirty(True)
    return summaries


def _default_layer_name(alg: Any, out: Any, value: Any, layer_outputs: list[Any]) -> str:
    text = str(value)
    if text and Path(text.split("|", 1)[0]).is_absolute() and TEMPORARY_OUTPUT not in text:
        stem = Path(text.split("|", 1)[0]).stem
        if stem and stem.upper() != name_upper(out):
            return stem
    if len(layer_outputs) > 1:
        return f"{alg.displayName()}: {out.description()}"
    return str(alg.displayName())


def name_upper(out: Any) -> str:
    """Output name in upper case (QGIS names temporary files after the output)."""
    return str(out.name()).upper()


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return redact(value) if isinstance(value, str) else value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return redact(str(value))
