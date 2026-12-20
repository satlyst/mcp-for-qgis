# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""The tool registry: holds toolsets, resolves names, validates arguments and dispatches calls.

The registry knows nothing about MCP or about any transport. Hosts wrap it in the MCP for QGIS Host
Protocol; tests call it directly.
"""

from __future__ import annotations

import difflib
import functools
import logging
import re
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from mcp_for_qgis_protocol.errors import ToolError
from mcp_for_qgis_protocol.schema import ref_kinds
from mcp_for_qgis_protocol.tooling import (
    BoundTool,
    CallContext,
    ToolResult,
    Toolset,
    ToolSpec,
    to_jsonable,
)
from mcp_for_qgis_protocol.validation import validate

log = logging.getLogger(__name__)

#: Longest traceback excerpt returned to the agent for unexpected errors.
MAX_TRACE_LINES = 6


@dataclass(frozen=True)
class NameFilter:
    """Block/allow patterns for toolsets and tools.

    A pattern is a substring, or a regular expression written as ``/regex/``. A name is enabled
    if it matches some ``allow`` pattern (or ``allow`` is empty) and no ``block`` pattern.
    Patterns are matched against qualified names (``layers.remove``).
    """

    allow: tuple[str, ...] = ()
    block: tuple[str, ...] = ()

    def enabled(self, name: str) -> bool:
        """Return whether ``name`` passes the filter."""
        if self.allow and not any(_match(p, name) for p in self.allow):
            return False
        return not any(_match(p, name) for p in self.block)


def _match(pattern: str, name: str) -> bool:
    if len(pattern) >= 2 and pattern.startswith("/") and pattern.endswith("/"):
        return re.search(pattern[1:-1], name) is not None
    return pattern in name


@dataclass(frozen=True)
class ToolsetInfo:
    """A toolset's metadata and enabled tools."""

    name: str
    version: str
    description: str
    tools: tuple[ToolSpec, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the wire form."""
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "tools": [t.to_dict() for t in self.tools],
        }


#: ``(spec, arguments, call_next) -> wire result``; see :meth:`ToolRegistry.add_middleware`.
Middleware = Callable[[ToolSpec, dict[str, Any], Callable[[], dict[str, Any]]], dict[str, Any]]
#: Checks one reference argument: ``(kind, value)``; raises ToolError for a bad one.
RefChecker = Callable[[str, Any], None]


class ToolRegistry:
    """Holds toolsets and dispatches tool calls."""

    def __init__(self, name_filter: NameFilter | None = None) -> None:
        self._toolsets: dict[str, Toolset] = {}
        self._tools: dict[str, BoundTool] = {}
        self._filter = name_filter or NameFilter()
        self._listeners: list[Callable[[], None]] = []
        self._middleware: list[Middleware] = []
        self._ref_checker: RefChecker | None = None
        self._refs: dict[str, dict[str, str]] = {}

    def set_ref_checker(self, checker: RefChecker | None) -> None:
        """Check reference arguments before any tool runs.

        ``checker(kind, value)`` is called for every argument whose parameter is typed as a
        reference (:class:`~mcp_for_qgis_protocol.schema.Ref`), once per item of a list, and raises
        :class:`ToolError` for one it cannot find. A bad layer or CRS then gets the same
        answer from every tool, whatever else the tool would have checked first.
        """
        self._ref_checker = checker

    def _check_refs(self, bt: BoundTool, args: dict[str, Any]) -> None:
        name = bt.spec.qualified_name
        kinds = self._refs.get(name)
        if kinds is None:
            kinds = self._refs[name] = ref_kinds(bt.func)
        assert self._ref_checker is not None
        for param, kind in kinds.items():
            value = args.get(param)
            for item in value if isinstance(value, list) else [value]:
                if item is not None:
                    self._ref_checker(kind, item)

    # ------------------------------------------------------------------ registration

    def register(self, toolset: Toolset) -> None:
        """Add a toolset (replacing one with the same name).

        Raises:
            SchemaError: If any of its tools cannot be described.
        """
        bound = toolset.bound_tools()  # validate everything before mutating state
        self._remove_tools(toolset.name)
        self._toolsets[toolset.name] = toolset
        for bt in bound:
            self._tools[bt.spec.qualified_name] = bt
        self._changed()

    def unregister(self, name: str) -> None:
        """Remove a toolset by name (no error if absent)."""
        if self._toolsets.pop(name, None) is not None:
            self._remove_tools(name)
            self._changed()

    def _remove_tools(self, toolset: str) -> None:
        for qn in [qn for qn, bt in self._tools.items() if bt.spec.toolset == toolset]:
            del self._tools[qn]
            self._refs.pop(qn, None)

    def on_change(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` whenever toolsets are added or removed."""
        self._listeners.append(listener)

    def _changed(self) -> None:
        for listener in self._listeners:
            try:
                listener()
            except Exception:
                log.exception("registry change listener failed")

    def add_middleware(self, middleware: Middleware) -> None:
        """Wrap every validated tool call: ``middleware(spec, arguments, call_next) -> result``.

        ``call_next()`` runs the tool (or the next middleware) and returns the wire result; a
        middleware may inspect or replace it. The first added is the outermost. Calls that fail
        validation never reach middleware.
        """
        self._middleware.append(middleware)

    # ------------------------------------------------------------------ lookup

    def toolsets(self) -> list[ToolsetInfo]:
        """All toolsets with their enabled tools, sorted by name."""
        out = []
        for name in sorted(self._toolsets):
            ts = self._toolsets[name]
            specs = tuple(
                bt.spec
                for qn, bt in sorted(self._tools.items())
                if bt.spec.toolset == name and self._filter.enabled(qn)
            )
            if specs:
                out.append(ToolsetInfo(name, ts.version, ts.description, specs))
        return out

    def specs(self) -> list[ToolSpec]:
        """All enabled tool specs."""
        return [t for ts in self.toolsets() for t in ts.tools]

    def resolve(self, name: str) -> BoundTool:
        """Find a tool by qualified name (``layers.info``) or unambiguous short name (``info``).

        Raises:
            ToolError: ``unknown_tool`` (with close matches) or ``ambiguous_tool``.
        """
        enabled = {qn: bt for qn, bt in self._tools.items() if self._filter.enabled(qn)}
        if name in enabled:
            return enabled[name]
        short = [bt for qn, bt in enabled.items() if qn.split(".", 1)[1] == name]
        if len(short) == 1:
            return short[0]
        if len(short) > 1:
            choices = sorted(bt.spec.qualified_name for bt in short)
            raise ToolError(
                f"Tool name '{name}' is ambiguous.",
                code="ambiguous_tool",
                hint=f"Use a qualified name: {', '.join(choices)}",
                details={"choices": choices},
            )
        close = difflib.get_close_matches(name, list(enabled), n=5, cutoff=0.5)
        hint = (
            f"Did you mean: {', '.join(close)}?"
            if close
            else "Call tools.list (or search_tools) to see the available tools."
        )
        raise ToolError(
            f"Unknown tool '{name}'.", code="unknown_tool", hint=hint, details={"close": close}
        )

    # ------------------------------------------------------------------ dispatch

    def call(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        ctx: CallContext | None = None,
    ) -> dict[str, Any]:
        """Validate and run a tool; always return a wire-form result, never raise for tool errors.

        The result has ``is_error``; on success also ``data``, ``text``, ``warnings``,
        ``complete``; on failure an ``error`` object.
        """
        try:
            bt = self.resolve(name)
        except ToolError as exc:
            return _error_result(exc)

        args: Any = {} if arguments is None else arguments  # untrusted wire input
        if not isinstance(args, dict):
            return _error_result(
                ToolError("'arguments' must be an object.", code="invalid_arguments")
            )
        problems = validate(args, bt.spec.input_schema)
        if problems:
            return _error_result(
                ToolError(
                    f"Invalid arguments for {bt.spec.qualified_name}: {len(problems)} problem(s).",
                    code="invalid_arguments",
                    hint="Fix every listed problem and call again. "
                    "Use describe_tools to see the schema.",
                    details={"problems": problems},
                )
            )

        if self._ref_checker is not None:
            try:
                self._check_refs(bt, args)
            except ToolError as exc:
                return _error_result(exc)

        kwargs = dict(args)
        if bt.context_param is not None:
            kwargs[bt.context_param] = ctx or CallContext()

        def invoke() -> dict[str, Any]:
            try:
                value = bt.func(**kwargs)
            except ToolError as exc:
                return _error_result(exc)
            except Exception as exc:
                log.exception("tool %s raised", bt.spec.qualified_name)
                return _error_result(
                    ToolError(
                        f"{bt.spec.qualified_name} failed unexpectedly: "
                        f"{type(exc).__name__}: {exc}",
                        code="internal_error",
                        hint="This is probably a bug in the tool. The project may be unchanged; "
                        "check before retrying.",
                        details={"trace": _trim_trace(exc)},
                    )
                )
            return success_result(value)

        handler: Callable[[], dict[str, Any]] = invoke
        for middleware in reversed(self._middleware):
            handler = functools.partial(middleware, bt.spec, dict(args), handler)
        try:
            return handler()
        except Exception as exc:  # a middleware bug must not take the host down
            log.exception("middleware failed around %s", bt.spec.qualified_name)
            return _error_result(
                ToolError(
                    f"MCP for QGIS failed around {bt.spec.qualified_name}: "
                    f"{type(exc).__name__}: {exc}",
                    code="internal_error",
                    hint="This is a bug in MCP for QGIS. Check the project state before retrying.",
                    details={"trace": _trim_trace(exc)},
                )
            )

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._tools

    def __len__(self) -> int:
        return len(self.specs())


def success_result(value: Any) -> dict[str, Any]:
    """Wrap a tool's return value into the wire-form success result."""
    result = value if isinstance(value, ToolResult) else ToolResult(data=value)
    data = to_jsonable(result.data)
    wire: dict[str, Any] = {
        "is_error": False,
        "data": data,
        "text": result.text,
        "warnings": [w.to_dict() for w in result.warnings],
        "complete": result.complete,
    }
    if result.images:
        wire["images"] = [image.to_dict() for image in result.images]
    return wire


def _error_result(exc: ToolError) -> dict[str, Any]:
    return {"is_error": True, "error": exc.to_dict(), "warnings": []}


def _trim_trace(exc: BaseException) -> list[str]:
    frames = traceback.format_exception(type(exc), exc, exc.__traceback__)
    lines = [ln.rstrip() for chunk in frames for ln in chunk.splitlines() if ln.strip()]
    return lines[-MAX_TRACE_LINES:]


def register_all(registry: ToolRegistry, toolsets: Iterable[Toolset]) -> None:
    """Register several toolsets."""
    for ts in toolsets:
        registry.register(ts)
