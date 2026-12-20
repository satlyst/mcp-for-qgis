# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""``models`` toolset: Processing models for the QGIS Model Designer.

A model is a saved chain of Processing algorithms. An agent turns a workflow that worked into
a model the user can open, change and rerun in QGIS; existing models are listed, described and
run with ``processing.run`` like any other algorithm.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from mcp_for_qgis_host.model_build import build_model
from mcp_for_qgis_host.models import (
    MODEL_SUFFIX,
    ModelInfo,
    ModelInput,
    ModelStep,
    ModelSummary,
    describe_model,
    fresh,
    load_model,
    load_model_file,
    models_folder,
    refresh_models,
    registered_models,
    summarise_model,
)
from mcp_for_qgis_host.paths import guard_write, writable_target
from mcp_for_qgis_host.refs import FileOut
from mcp_for_qgis_protocol import Severity, ToolError, ToolResult, Toolset, tool


class ModelsToolset(Toolset):
    """List, describe and create Processing models."""

    name = "models"
    description = "Processing models (.model3) for the QGIS Model Designer: list and describe \
the models QGIS knows, and save a chain of Processing steps as a checked, reusable model. Run a \
model with processing.run (algorithm = its id or its .model3 path)."
    version = "0.1.0"

    @tool(name="list", read_only=True, idempotent=True)
    def list_models(self) -> ToolResult[list[ModelSummary]]:
        """List the Processing models QGIS knows, with their inputs and outputs.

        Covers the models of the Processing toolbox (files in the profile's models folder, id
        ``model:<name>``) and models stored in the open project (``project:<name>``). A loose
        ``.model3`` file is not listed: give its path to ``models.describe`` or
        ``processing.run``.
        """
        refresh_models()
        result: ToolResult[list[ModelSummary]] = ToolResult(data=[])
        summaries = []
        for model in registered_models():
            try:
                summaries.append(summarise_model(fresh(model)))
            except ToolError as exc:
                result.warn("model_unreadable", exc.message, Severity.WARNING, model=model.id())
        result.data = summaries
        broken = [s.id for s in summaries if not s.valid]
        if broken:
            result.warn(
                "invalid_models",
                f"{len(broken)} model(s) cannot run as they are: {', '.join(broken)}. "
                "models.describe says why.",
                Severity.INFO,
                models=broken,
            )
        return result

    @tool(read_only=True, idempotent=True)
    def describe(self, model: str) -> ToolResult[ModelInfo]:
        """Describe one model: inputs, steps with the source of every parameter, outputs.

        ``inputs`` and ``steps`` come back in the shape ``models.create`` takes, so a model can
        be read, changed and saved again. ``outputs`` lists the parameter to pass to
        ``processing.run`` for each result. ``valid`` and ``problems`` say whether QGIS can run
        the model (a missing algorithm, a required parameter without a value).

        Args:
            model: Model id (``model:<name>``, ``project:<name>``), a model name if unique, or
                the absolute path of a ``.model3`` file.
        """
        info = describe_model(load_model(model))
        result: ToolResult[ModelInfo] = ToolResult(data=info)
        if not info.valid:
            result.warn(
                "model_invalid",
                f"QGIS cannot run '{info.name}': " + "; ".join(info.problems),
                Severity.CRITICAL,
                problems=info.problems,
            )
        return result

    @tool(destructive=False)
    def create(
        self,
        name: str,
        path: FileOut,
        steps: list[ModelStep],
        *,
        inputs: list[ModelInput] | None = None,
        group: str = "",
        description: str = "",
        register: bool = False,
        overwrite: bool = False,
    ) -> ToolResult[ModelInfo]:
        """Save a chain of Processing steps as a model (.model3) for the QGIS Model Designer.

        Use it after the steps worked one by one with ``processing.run``: give the same
        algorithms and values, with model inputs in place of the layers and numbers that
        should change between runs. The whole spec is checked before anything is written
        (unknown algorithms, parameters and outputs, sources of the wrong type, a step using a
        later step, missing required parameters, enum labels); every problem is reported at
        once. Fixed values are read as ``processing.run`` reads them, so the model computes
        what the single steps computed. Boxes are laid out top to bottom for the Model
        Designer. Run the result with ``processing.run(algorithm=<run_with>)``.

        Args:
            name: Name of the model, as shown in QGIS.
            path: Absolute path of the ``.model3`` file to write.
            steps: The steps, in running order: each may use model inputs and outputs of
                earlier steps only.
            inputs: What the person running the model fills in (layers, numbers, ...).
            group: Group of the model in the Processing toolbox.
            description: What the model does (shown as its help).
            register: Also copy the model into the QGIS profile's models folder, so it
                appears in the Processing toolbox as ``model:<name>``.
            overwrite: Allow replacing an existing file (and an existing toolbox model of the
                same name when ``register`` is true).
        """
        result: ToolResult[ModelInfo] = ToolResult()
        model = build_model(
            name,
            group=group,
            description=description,
            inputs=inputs or [],
            steps=steps,
            result=result,
        )
        target = writable_target(
            path, suffixes=(MODEL_SUFFIX,), overwrite=overwrite, what="model file"
        )
        registered = _registration_target(model.name(), target, overwrite) if register else None
        if registered is not None and registered != target:
            guard_write(registered)
        _write(model, target)
        written = target
        if registered is not None:
            if registered != target:
                _write(model, registered)
            written = registered
            refresh_models()
        saved = load_model_file(str(written))
        info = describe_model(saved)
        if registered is not None and registered != target:
            result.warn(
                "model_registered",
                f"The model is in the Processing toolbox as '{info.id}' (file '{registered}'); "
                f"'{target}' is a separate copy.",
                Severity.INFO,
                path=str(registered),
            )
        result.data = info
        return result


def _safe_file_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_.") or "model"


def _registration_target(name: str, target: Path, overwrite: bool) -> Path:
    """Where the toolbox copy goes; refuses to shadow or replace a model unless allowed."""
    folder = models_folder()
    if folder.resolve() in target.resolve().parents:
        registered = target  # already written inside the models folder
    else:
        registered = folder / f"{_safe_file_name(name)}{MODEL_SUFFIX}"
    refresh_models()
    for known in registered_models():
        if known.name() != name or known.provider() is None or known.provider().id() != "model":
            continue
        current = known.sourceFilePath()
        same_file = bool(current) and Path(current).resolve() == registered.resolve()
        if not overwrite or not same_file:
            raise ToolError(
                f"The Processing toolbox already has a model named '{name}' ('{current}').",
                code="already_exists",
                hint="Choose another name"
                + (", or pass overwrite=true to replace it." if same_file else "."),
            )
    if registered != target and registered.exists() and not overwrite:
        raise ToolError(
            f"'{registered}' already exists in the models folder.",
            code="already_exists",
            hint="Choose another model name, or pass overwrite=true to replace it.",
        )
    return registered


def _write(model: Any, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if not model.toFile(str(target)):
        raise ToolError(
            f"QGIS could not write the model to '{target}'.",
            code="write_failed",
            hint="Check that the folder is writable.",
        )
