# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""``processing`` toolset: find, describe and run any QGIS Processing algorithm.

Rather than one MCP tool per algorithm (700+), agents search, then ``describe`` an algorithm to
get its generated JSON Schema, then ``run`` it. ``run`` validates against that same schema,
resolves layers by name, checks output paths, warns about unit mistakes before running, and
measures every output afterwards.
"""

from __future__ import annotations

import dataclasses
import difflib
import os
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_for_qgis_host.describe import redact
from mcp_for_qgis_host.models import (
    MODEL_PROVIDERS,
    is_model,
    is_model_reference,
    load_model,
    model_unit_warnings,
    provider_id,
    run_reference,
    step_values,
)
from mcp_for_qgis_host.outputs import (
    FILE_OUTPUT_TYPES,
    LAYER_OUTPUT_TYPES,
    TERRAIN_ALGORITHMS,
    OutputSummary,
    apply_mcp_for_qgis_report,
    check_file_output,
    check_hydrology,
    check_output_extent,
    check_value_ranges,
    summarise_layer,
)
from mcp_for_qgis_host.paths import is_remote, real_key
from mcp_for_qgis_host.processing_params import (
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
    layer_file,
    resolve_enum,
    resolve_layer_value,
)
from mcp_for_qgis_host.runtime import ensure_processing
from mcp_for_qgis_host.toolsets.layers import unique_layer_name
from mcp_for_qgis_protocol import CallContext, Severity, ToolError, ToolResult, Toolset, tool
from mcp_for_qgis_protocol.validation import validate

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
        parameters: Parameters with types, options, units and defaults (fields that are empty,
            false or null are left out).
        outputs: What the algorithm produces.
        input_schema: JSON Schema that ``processing.run``'s ``parameters`` must satisfy (only
            with ``schema=true``).
        help_url: Full documentation, when known.
    """

    id: str
    name: str
    provider: str
    group: str
    description: str
    parameters: list[dict[str, Any]]
    outputs: list[OutputInfo]
    input_schema: dict[str, Any] | None = None
    help_url: str | None = None


@dataclass
class RunResult:
    """The outcome of a run, with every output measured.

    Args:
        algorithm: Algorithm id.
        outputs: One summary per output: layers added, statistics, counts, plain values.
        elapsed_seconds: Wall-clock run time.
        log: Last lines of the algorithm log.
        steps: For a model: the plain values (numbers, text) its steps returned, keyed by
            step id then output name, e.g. the statistics of a step whose result is not a
            layer.
    """

    algorithm: str
    outputs: list[OutputSummary]
    elapsed_seconds: float
    log: list[str] = field(default_factory=list)
    steps: dict[str, dict[str, Any]] | None = None


@dataclass
class PlannedOutput:
    """Where one output goes.

    Args:
        name: Output parameter name.
        final: Where the output ends up, or ``None`` if it is not a file (memory, database).
        staged: What the run writes to. A hidden folder next to ``final`` for file outputs,
            so a failed or cancelled run never leaves a half-written file at ``final``.
        layer_name: Layer name to use if the output is added to the project.
        temporary: True if no path was given and the output goes to the run's output folder.
    """

    name: str
    final: str | None
    staged: str
    layer_name: str | None = None
    temporary: bool = False


@dataclass
class RunPlan:
    """A checked, self-contained recipe for a run, portable to another QGIS process.

    Args:
        algorithm: Algorithm id.
        parameters: Parameter values with layers replaced by their data sources.
        outputs: Planned destination of every output.
        staging_dirs: Hidden folders the run writes into; they must exist before it starts.
        project_crs: Project CRS (authority id or WKT), which sets distance/area context.
        ellipsoid: Project ellipsoid used for ellipsoidal measures, or ``None``.
        portable: False if an input exists only in this process (a memory layer).
        reason: Why the plan is not portable.
        token: Names this plan to ``processing.finish`` once a background run has written
            its outputs.
    """

    algorithm: str
    parameters: dict[str, Any]
    outputs: list[PlannedOutput]
    staging_dirs: list[str]
    project_crs: str | None
    ellipsoid: str | None
    portable: bool = True
    reason: str | None = None
    token: str | None = None


@dataclass
class FinishedPlan:
    """The files of a finished background run that were logged.

    Args:
        files: Output files now in the changes log.
        job_id: The job that wrote them.
    """

    files: list[str]
    job_id: str | None = None


def _remember_plan(planned: list[PlannedOutput]) -> str | None:
    from mcp_for_qgis_host import journal

    # temporary outputs are in the job's folder, which the changes log knows by its name
    files = [(o.final, os.path.exists(o.final)) for o in planned if o.final and not o.temporary]
    return journal.remember_plan(files) if files else None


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

    A Processing model is given by its id (``model:<name>``) or by the absolute path of its
    ``.model3`` file; it is read from the file, never from a stale copy in the registry.

    Raises:
        ToolError: ``not_found`` with suggestions, or ``ambiguous_algorithm``.
    """
    reg = ensure_processing()
    if is_model_reference(ref):
        return load_model(ref)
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
    def describe(self, algorithm: str, *, schema: bool = False) -> ToolResult[AlgorithmInfo]:
        """Describe an algorithm: parameters with types, enum options, units and defaults.

        Args:
            algorithm: Algorithm id such as ``native:buffer``, or a bare name if unique.
            schema: Also return ``input_schema``, the exact JSON Schema ``processing.run``
                validates against (it repeats the parameter list, so it is off by default).
        """
        alg = find_algorithm(algorithm)
        params, json_schema = algorithm_schema(alg)
        info = AlgorithmInfo(
            id=_public_id(alg),
            name=alg.displayName(),
            provider=alg.provider().id() if alg.provider() else "",
            group=alg.group(),
            description=_algorithm_help(alg),
            help_url=_help_url(alg),
            parameters=[_compact(p) for p in params],
            outputs=[
                OutputInfo(o.name(), o.type(), o.description()) for o in alg.outputDefinitions()
            ],
            input_schema=json_schema if schema else None,
        )
        result: ToolResult[AlgorithmInfo] = ToolResult(data=info)
        if _is_deprecated(alg):
            result.warn("deprecated", f"{alg.id()} is deprecated; prefer a newer algorithm.")
        return result

    @tool(read_only=True)
    def plan(
        self,
        algorithm: str,
        parameters: dict[str, Any],
        *,
        output_dir: str | None = None,
        output_names: dict[str, str] | None = None,
        overwrite: bool = False,
    ) -> ToolResult[RunPlan]:
        """Check parameters and preview warnings without running anything (a dry run).

        Does every check ``processing.run`` does, reports the same pre-run warnings, and
        returns a self-contained plan: layers replaced by their data sources and each output's
        destination. MCP for QGIS uses it to run algorithms in background worker processes.

        Args:
            algorithm: Algorithm id such as ``native:buffer``.
            parameters: Parameter values keyed by name (see ``processing.describe``).
            output_dir: Existing or new absolute folder for outputs given no path (default:
                QGIS temporary files).
            output_names: Layer names for outputs, keyed by output name.
            overwrite: Allow replacing existing output files.
        """
        from qgis.core import QgsProject

        alg = find_algorithm(algorithm)
        result: ToolResult[RunPlan] = ToolResult()
        values, _context, infos = _prepare(alg, parameters, result, overwrite=overwrite)
        if output_dir is not None and not Path(output_dir).is_absolute():
            raise ToolError("output_dir must be an absolute path.", code="invalid_arguments")
        portable: dict[str, Any] = {}
        reasons: list[str] = []
        if provider_id(alg) == "project":
            reasons.append(
                f"{alg.id()} is stored in the project, which exists only in this QGIS process"
            )
        outputs = {i.name for i in infos if i.is_output}
        for name, value in values.items():
            if name not in outputs:
                portable[name] = _portable_value(name, value, reasons)
        planned, staging = _plan_outputs(
            alg, infos, values, output_dir=output_dir, names=output_names or {}
        )
        for out in planned:
            portable[out.name] = out.staged
            given = str(values.get(out.name, ""))
            if given.startswith("memory:") and output_dir:
                result.warn(
                    "memory_output_as_file",
                    f"Output {out.name} ('{given}') runs in a background worker, so it is "
                    f"written to a temporary GeoPackage and added as layer '{out.layer_name}'.",
                    Severity.INFO,
                )
        project = QgsProject.instance()
        crs = project.crs()
        ellipsoid = project.ellipsoid()
        result.data = RunPlan(
            algorithm=_reference(alg),
            parameters=portable,
            outputs=planned,
            staging_dirs=staging,
            project_crs=(crs.authid() or crs.toWkt()) if crs.isValid() else None,
            ellipsoid=None if ellipsoid in ("", "NONE") else ellipsoid,
            portable=not reasons,
            reason="; ".join(reasons) or None,
            token=_remember_plan(planned),
        )
        return result

    @tool(destructive=False)
    def finish(self, token: str, *, job_id: str | None = None) -> ToolResult[FinishedPlan]:
        """Log the files a background run wrote (called by MCP for QGIS itself after a job).

        A job runs in a worker QGIS, so this QGIS's changes log does not see its files. MCP for QGIS
        calls this once the outputs are in place; the files then appear in ``changes.list``
        like those of any other tool (an output added to the project as a layer is logged
        with that layer instead). Only the files of a plan made by ``processing.plan`` in
        this session can be logged, and each plan once.

        Args:
            token: The plan's ``token``.
            job_id: The job that ran the plan (kept in the log).
        """
        from mcp_for_qgis_host import journal

        files = journal.take_plan(token)
        if files is None:
            raise ToolError(
                "No plan with this token is waiting to be logged.",
                code="not_found",
                hint="Nothing to do: MCP for QGIS calls this itself after a job.",
            )
        written = [(path, existed) for path, existed in files if os.path.exists(path)]
        for path, existed in written:
            journal.note_file(path, existed=existed)
        return ToolResult(data=FinishedPlan([path for path, _ in written], job_id))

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
        alg = find_algorithm(algorithm)
        result: ToolResult[RunResult] = ToolResult()
        values, context, infos = _prepare(alg, parameters, result, overwrite=overwrite)

        feedback = _make_feedback(ctx)
        started = time.monotonic()
        outputs, ran = run_algorithm(alg, values, context, feedback)
        elapsed = round(time.monotonic() - started, 3)
        log = clean_log(feedback.mcp_for_qgis_lines)[-LOG_TAIL:]
        cancelled = feedback.isCanceled() and not getattr(
            feedback, "mcp_for_qgis_not_prepared", False
        )
        if not ran or cancelled:
            raise ToolError(
                f"{alg.id()} failed"
                + (" (cancelled)." if cancelled else ".")
                + _first_error(feedback),
                code="cancelled" if cancelled else "algorithm_failed",
                hint="Read the log in details. Nothing was added to the project.",
                details={"log": [redact(line) for line in log]},
            )

        try:
            summaries = _collect_outputs(
                alg,
                outputs or {},
                context,
                result,
                add_to_project=add_to_project,
                names=output_names or {},
            )
        except ToolError as exc:
            if exc.code == "output_missing":  # the log usually says why
                exc.details = {**(exc.details or {}), "log": [redact(line) for line in log]}
            raise
        check_value_ranges(alg.id(), parameters, summaries, result)
        check_output_extent(_input_layers(infos, values, context), summaries, result)
        check_hydrology(alg.id(), summaries, result)
        apply_mcp_for_qgis_report(alg.id(), summaries, result)
        result.data = RunResult(
            _public_id(alg), list(summaries.values()), elapsed, [redact(line) for line in log]
        )
        if is_model(alg):
            result.data.steps = _jsonable(step_values(alg, outputs or {})) or None
        return result


def _reference(alg: Any) -> str:
    """What another QGIS process must be given to run this algorithm: a model by its file."""
    return run_reference(alg) if is_model(alg) else str(alg.id())


def _public_id(alg: Any) -> str:
    """The id to report: a model file that is not in the toolbox is known by its path."""
    if is_model(alg) and provider_id(alg) not in MODEL_PROVIDERS:
        return run_reference(alg)
    return str(alg.id())


def run_algorithm(
    alg: Any, values: dict[str, Any], context: Any, feedback: Any
) -> tuple[Any, bool]:
    """``alg.run``; in QGIS Desktop on a background task, with the window kept responsive.

    As the Processing toolbox does: the algorithm is prepared on the GUI thread, runs in a
    ``QgsProcessingAlgRunnerTask`` (shown in QGIS's task manager, where the user can cancel
    it) and is post-processed on the GUI thread. The call waits in an event loop
    (:mod:`mcp_for_qgis_host.waiting`). Algorithms flagged as not thread-safe, and hosts without an
    event loop, run the blocking way.

    Returns:
        ``(outputs, ran)`` as ``QgsProcessingAlgorithm.run`` does.

    Raises:
        ToolError: ``layer_removed``, ``project_closed`` or ``cancelled`` if that happened
            while it waited.
    """
    from mcp_for_qgis_host import waiting

    if not waiting.responsive() or _no_threading(alg):
        outputs, ran = alg.run(values, context, feedback)
        return outputs, bool(ran)
    from qgis.core import QgsApplication, QgsProcessingAlgRunnerTask

    task = QgsProcessingAlgRunnerTask(alg, values, context, feedback)
    if feedback.isCanceled():
        # prepare() refused the run (it reported why): the task cancelled itself unstarted.
        feedback.mcp_for_qgis_not_prepared = True
        return {}, False
    outcome: dict[str, Any] = {}
    with waiting.Wait(
        alg.id(),
        layers=project_layers(values),
        cancel=feedback.cancel,
        block=lambda: task.waitForFinished(0),
    ) as wait:

        def executed(ok: bool, results: Any) -> None:
            outcome.update(ok=ok, results=results)
            wait.done()

        task.executed.connect(executed)
        QgsApplication.taskManager().addTask(task)
        wait.run()
    return dict(outcome.get("results") or {}), bool(outcome.get("ok"))


def _no_threading(alg: Any) -> bool:
    """True if QGIS says the algorithm must run on the GUI thread."""
    from qgis.core import Qgis, QgsProcessingAlgorithm

    scoped = getattr(Qgis, "ProcessingAlgorithmFlag", None)
    flag = (
        scoped.NoThreading
        if scoped is not None and hasattr(scoped, "NoThreading")
        else QgsProcessingAlgorithm.FlagNoThreading
    )
    return bool(alg.flags() & flag)


def project_layers(values: Any) -> list[Any]:
    """The project layers among parameter values, given as layers, ids, names or sources."""
    from qgis.core import QgsMapLayer, QgsProcessingFeatureSourceDefinition, QgsProject

    project = QgsProject.instance()
    found: dict[str, Any] = {}

    def visit(value: Any) -> None:
        if isinstance(value, QgsMapLayer):
            if project.mapLayer(value.id()) is not None:
                found[value.id()] = value
        elif isinstance(value, QgsProcessingFeatureSourceDefinition):
            visit(value.source.staticValue())
        elif isinstance(value, str) and value:
            layer = project.mapLayer(value) or next(iter(project.mapLayersByName(value)), None)
            if layer is not None:
                found[layer.id()] = layer
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)

    visit(values)
    return list(found.values())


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
    misses = 0
    for word in words:
        hit = max((w for text, w in fields.values() if word in text), default=0.0)
        misses += hit == 0.0
        score += hit
    # Every word must match, except one in a query of three or more ("merge raster virtual"
    # finds Build virtual raster); a miss halves the score so full matches rank first.
    if misses > (1 if len(words) >= 3 else 0):
        return 0.0
    score *= 0.5**misses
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


def _prepare(
    alg: Any, parameters: dict[str, Any], result: ToolResult[Any], *, overwrite: bool
) -> tuple[dict[str, Any], Any, list[ParameterInfo]]:
    """Validate and convert parameters, add pre-run warnings. Raises before anything runs."""
    from qgis.core import QgsProcessingContext, QgsProject

    infos, schema = algorithm_schema(alg)
    _match_enum_labels(infos, parameters, result)
    problems = validate(parameters, schema)
    if problems:
        raise ToolError(
            f"Invalid parameters for {alg.id()}: {len(problems)} problem(s).",
            code="invalid_arguments",
            hint="Fix every listed problem. processing.describe shows each parameter.",
            details={"problems": problems},
        )
    values, layers = _convert(alg, infos, parameters, overwrite=overwrite)
    if is_model(alg):
        _fill_model_defaults(alg, infos, values)
    context = QgsProcessingContext()
    context.setProject(QgsProject.instance())
    inputs = {**_file_inputs(infos, values, context), **layers}
    _refuse_in_place_on_protected(alg, infos, values, inputs)
    _pre_run_warnings(alg, infos, given=parameters, values=values, layers=inputs, result=result)
    ok, message = alg.checkParameterValues(values, context)
    if not ok:
        raise ToolError(
            f"{alg.id()} rejected the parameters: {message}",
            code="invalid_arguments",
            hint="processing.describe lists each parameter's type and options.",
        )
    return values, context, infos


def _fill_model_defaults(alg: Any, infos: list[ParameterInfo], values: dict[str, Any]) -> None:
    """Give a model the declared default of every input that was left out.

    QGIS hands a model only the values it is given: a step fed by an omitted model input
    falls back to the *step algorithm's* default (a buffer of 10 instead of the model's 100),
    silently. The QGIS dialog avoids this by always sending every value; so does this.
    """
    for info in infos:
        if info.is_output or info.name in values:
            continue
        default = alg.parameterDefinition(info.name).defaultValue()
        if default is None or (hasattr(default, "isNull") and default.isNull()):
            continue
        values[info.name] = default


def _file_inputs(
    infos: list[ParameterInfo], values: dict[str, Any], context: Any
) -> dict[str, Any]:
    """Inputs given as data sources, opened so the unit and CRS checks see them too.

    Audit 2026-12-12: a buffer of 500 "metres" on a geographic file given by path got no
    warning, while the same data as a project layer got a critical one.
    """
    from qgis.core import QgsProcessingUtils

    found: dict[str, Any] = {}
    for info in infos:
        value = values.get(info.name)
        if info.is_output or info.type not in LAYER_TYPES or not isinstance(value, str):
            continue
        if not value or is_remote(value):
            continue
        layer = QgsProcessingUtils.mapLayerFromString(value, context)
        if layer is not None and layer.isValid():
            found[info.name] = layer
    return found


def _refuse_in_place_on_protected(
    alg: Any, infos: list[ParameterInfo], values: dict[str, Any], inputs: dict[str, Any]
) -> None:
    """An algorithm with no destination changes its input: never on a protected layer.

    Audit 2026-12-12: ``native:truncatetable`` emptied a protected layer.
    """
    from qgis.core import QgsMapLayer, QgsProject

    from mcp_for_qgis_host import policy

    rules = policy.current()
    if not rules.protected_layers or any(i.is_output for i in infos):
        return
    sources = rules.protected_sources(QgsProject.instance())
    candidates = list(inputs.values())
    for info in infos:
        if info.type == "multilayer":
            candidates += [v for v in values.get(info.name) or [] if isinstance(v, QgsMapLayer)]
    for layer in candidates:
        file = layer_file(layer)
        if rules.is_protected(layer) or (file and real_key(file) in sources):
            raise ToolError(
                f"{alg.id()} changes its input in place, and '{layer.name()}' is a protected "
                "layer.",
                code="protected_layer",
                hint="Protected layers are set in the user's MCP for QGIS policy; work on a copy "
                "(layers.export) instead.",
            )


def _input_layers(infos: list[ParameterInfo], values: dict[str, Any], context: Any) -> list[Any]:
    """Input layers of a run, whether given as project layers or as data sources."""
    from qgis.core import QgsMapLayer, QgsProcessingUtils

    layers = []
    for info in infos:
        if info.is_output or info.type not in ("raster", "layer", "multilayer"):
            continue
        value = values.get(info.name)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, QgsMapLayer):
                layers.append(item)
            elif isinstance(item, str) and item:
                layer = QgsProcessingUtils.mapLayerFromString(item, context)
                if layer is not None:
                    layers.append(layer)
    return layers


def _match_enum_labels(
    infos: list[ParameterInfo], parameters: dict[str, Any], result: ToolResult[Any]
) -> None:
    """Accept an unambiguous start of an enum label ("Bilinear" -> "Bilinear (2x2 Kernel)").

    Edits ``parameters`` in place and says which option was used.
    """
    for info in infos:
        if info.type != "enum" or info.name not in parameters:
            continue
        value = parameters[info.name]
        items = value if isinstance(value, list) else [value]
        labels = [o.value for o in info.options]
        fixed = []
        for item in items:
            if not isinstance(item, str) or item in labels:
                fixed.append(item)
                continue
            text = item.strip().lower()
            hits = [lbl for lbl in labels if lbl.lower() == text] or [
                lbl for lbl in labels if lbl.lower().startswith(text)
            ]
            if len(hits) == 1 and text:
                result.warn(
                    "enum_matched",
                    f"{info.name}: '{item}' taken as the option '{hits[0]}'.",
                    Severity.INFO,
                    parameter=info.name,
                )
                fixed.append(hits[0])
            else:
                fixed.append(item)
        parameters[info.name] = fixed if isinstance(value, list) else fixed[0]


def _portable_value(name: str, value: Any, reasons: list[str]) -> Any:
    """A parameter value another QGIS process can use: layers become their data source."""
    from qgis.core import QgsMapLayer, QgsProcessingUtils

    if isinstance(value, (list, tuple)):
        return [_portable_value(name, v, reasons) for v in value]
    if isinstance(value, QgsMapLayer):
        if value.providerType() == "memory":
            reasons.append(
                f"{name} is the in-memory layer '{value.name()}', which exists only in this "
                "QGIS process"
            )
            return value.id()
        if _has_password(value.source()):
            reasons.append(
                f"{name} is the layer '{value.name()}', opened with a password held only in this "
                "session (save the connection to use an encrypted auth config)"
            )
            return value.id()
        state = _unsaved_state(value)
        if state:
            reasons.append(f"{name} is the layer '{value.name()}', which {state}")
            return value.id()
        return QgsProcessingUtils.layerToStringIdentifier(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _portable_value(name, v, reasons) for k, v in value.items()}
    return str(value)


def _unsaved_state(layer: Any) -> str | None:
    """What a project layer holds that its data source does not, if anything.

    Another QGIS process opens the data source, so it would compute on different data than
    the project shows: features edited but not saved, joined or virtual fields, or a CRS set
    on the layer. Such a run must stay in this process.
    """
    from qgis.core import QgsVectorLayer

    found = []
    if isinstance(layer, QgsVectorLayer):
        if layer.isModified():
            found.append("has unsaved edits")
        if layer.vectorJoins():
            found.append("has joined fields")
        fields = layer.fields()
        if any(fields.fieldOrigin(i) == _EXPRESSION_ORIGIN() for i in range(fields.count())):
            found.append("has virtual fields")
    provider = layer.dataProvider()
    if provider is not None and layer.crs().isValid() and layer.crs() != provider.crs():
        found.append(f"has its CRS set in the project ({layer.crs().authid() or 'custom'})")
    return " and ".join(found) or None


def _EXPRESSION_ORIGIN() -> Any:  # noqa: N802 - reads as the enum value it returns
    from qgis.core import QgsFields

    origin = getattr(QgsFields, "FieldOrigin", QgsFields)  # scoped on Qt 6
    return origin.OriginExpression


def _has_password(source: str) -> bool:
    """A data source carrying a password: never put into a plan the agent can read."""
    from qgis.core import QgsDataSourceUri

    return "password=" in source and bool(QgsDataSourceUri(source).password())


def _plan_outputs(
    alg: Any,
    infos: list[ParameterInfo],
    values: dict[str, Any],
    *,
    output_dir: str | None,
    names: dict[str, str],
) -> tuple[list[PlannedOutput], list[str]]:
    """Destination and staging path of every requested output."""
    token = uuid.uuid4().hex[:12]
    layer_outputs = [o for o in alg.outputDefinitions() if o.type() in LAYER_OUTPUT_TYPES]
    out_defs = {o.name(): o for o in alg.outputDefinitions()}
    planned: list[PlannedOutput] = []
    staging: set[str] = set()
    for info in infos:
        if not info.is_output or info.name not in values:
            continue
        value = str(values[info.name])
        param = alg.parameterDefinition(info.name)
        temporary = value == TEMPORARY_OUTPUT
        if value.startswith("memory:") and output_dir:
            # A memory layer cannot leave the worker process: write a file in the job folder
            # and keep the name the caller chose for the layer.
            wanted = value[len("memory:") :].strip() or info.name
            names = {**names, info.name: names.get(info.name) or wanted}
            ext = param.defaultFileExtension() if hasattr(param, "defaultFileExtension") else ""
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", wanted).strip("_") or info.name
            value = str(Path(output_dir) / (safe + (f".{ext or 'gpkg'}")))
            temporary = True
        elif temporary and output_dir:
            ext = param.defaultFileExtension() if hasattr(param, "defaultFileExtension") else ""
            value = str(Path(output_dir) / (info.name + (f".{ext}" if ext else "")))
        final: str | None = value
        staged = value
        if temporary and not output_dir:
            final = None
        elif info.type != "folderDestination" and Path(value).is_absolute():
            # Write next to the destination, then move into place only after success.
            folder = Path(value).parent / f".mcp-for-qgis-{token}"
            staged = str(folder / Path(value).name)
            staging.add(str(folder))
        else:
            final = None if value.startswith("memory:") else value
        out = out_defs.get(info.name)
        layer_name = None
        if out is not None and out.type() in LAYER_OUTPUT_TYPES:
            layer_name = names.get(info.name) or _default_layer_name(
                alg, out, value if not temporary else TEMPORARY_OUTPUT, layer_outputs
            )
        planned.append(PlannedOutput(info.name, final, staged, layer_name, temporary))
    return planned, sorted(staging)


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
        if info.type != "distance" or not info.parent:
            continue
        parent = layers.get(info.parent)
        value = values.get(info.name, info.default)  # a default distance is in degrees too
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

    if is_model(alg):
        model_unit_warnings(alg, values, layers, result)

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
            self.mcp_for_qgis_lines: deque[str] = deque(maxlen=500)
            self.mcp_for_qgis_errors: list[str] = []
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
            self.mcp_for_qgis_lines.append(info)
            super().pushInfo(info)

        def pushWarning(self, warning: str) -> None:  # noqa: N802
            self.mcp_for_qgis_lines.append(f"WARNING: {warning}")
            super().pushWarning(warning)

        def pushConsoleInfo(self, info: str) -> None:  # noqa: N802
            self.mcp_for_qgis_lines.append(info)
            super().pushConsoleInfo(info)

        def reportError(self, error: str, fatalError: bool = False) -> None:  # noqa: N802, N803
            self.mcp_for_qgis_errors.append(error)
            self.mcp_for_qgis_lines.append(f"ERROR: {error}")
            super().reportError(error, fatalError)

    return Feedback()


def _first_error(feedback: Any) -> str:
    errors = getattr(feedback, "mcp_for_qgis_errors", [])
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
    if is_model(alg) and out.description():
        return str(out.description())  # a model's results carry the names its author chose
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


def _compact(param: Any) -> dict[str, Any]:
    """A parameter without its empty, false and null fields (describe output stays short)."""
    out: dict[str, Any] = {}
    for f in dataclasses.fields(param):
        value = getattr(param, f.name)
        if f.name in ("name", "type", "description", "optional") or value not in (
            None,
            [],
            False,
            "",
        ):
            out[f.name] = [dataclasses.asdict(o) for o in value] if f.name == "options" else value
    return out


_PROGRESS = re.compile(r"^[\d\s.%,:-]*(done\.?)?[\d\s.%-]*$", re.IGNORECASE)


def clean_log(lines: Any, width: int = 300) -> list[str]:
    """Log lines without progress counters ("0..3..6..100", "0.. 1.. 2..") and cut to width."""
    out = []
    for line in lines:
        text = str(line).strip()
        if not text or _PROGRESS.match(text):
            continue
        out.append(text if len(text) <= width else text[:width] + " ...")
    return out
