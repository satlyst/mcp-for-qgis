# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""Tool definitions: the ``@tool`` decorator, :class:`Toolset`, results and warnings.

A tool is an ordinary typed method on a :class:`Toolset` subclass::

    class LayersToolset(Toolset):
        name = "layers"
        description = "Inspect and manage the layers of the current project."

        @tool(read_only=True)
        def info(self, layer: str, include_stats: bool = False) -> LayerInfo:
            \"\"\"Describe a layer.

Args:
                layer: Layer id or name.
                include_stats: Also compute per-field statistics (slower).
            \"\"\"

Its JSON Schema, description and MCP annotations are generated from that definition.
"""

from __future__ import annotations

import base64
import dataclasses
import enum
import math
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar, Generic, TypeVar, overload

from mcp_for_qgis_protocol.schema import JsonSchema, SchemaError, function_schema

F = TypeVar("F", bound=Callable[..., Any])
T = TypeVar("T")

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class Severity(str, enum.Enum):
    """How much a warning matters."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"
    """The result is probably wrong (e.g. slope computed on degrees). Agents must not ignore it."""


@dataclass(frozen=True)
class Warning:
    """A problem found while producing a result that did not stop the tool.

    Args:
        code: Stable machine-readable code (``geographic_crs``, ``scaled_raster``, ...).
        message: Plain-language explanation and what to do about it.
        severity: How much it matters.
        details: Extra structured data.
    """

    code: str
    message: str
    severity: Severity = Severity.WARNING
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return the wire form."""
        out: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "severity": self.severity.value,
        }
        if self.details:
            out["details"] = self.details
        return out


@dataclass(frozen=True)
class Image:
    """An image for the agent to look at, such as a rendered map.

    Sent to MCP clients as a real image block, never as text.

    Args:
        data: Encoded image bytes.
        mime_type: ``image/png`` or ``image/jpeg``.
    """

    data: bytes
    mime_type: str = "image/png"

    def to_dict(self) -> dict[str, Any]:
        """Return the wire form (base64 data)."""
        return {"mime_type": self.mime_type, "data": base64.b64encode(self.data).decode("ascii")}


@dataclass
class ToolResult(Generic[T]):
    """What a tool returns when it needs more than plain data.

    Tools may also return a dataclass, dict, list or scalar; the registry wraps it. Annotate a
    tool as ``-> ToolResult[LayerInfo]`` to publish ``LayerInfo`` as its output schema.

    Args:
        data: JSON-serialisable structured result.
        text: Short human-readable summary. Defaults to the JSON of ``data``.
        warnings: Problems found that did not stop the tool.
        complete: ``False`` when the result is partial (truncated, sampled, paged).
        images: Images for the agent to look at (rendered maps).
    """

    data: T | None = None
    text: str | None = None
    warnings: list[Warning] = field(default_factory=list)
    complete: bool = True
    images: list[Image] = field(default_factory=list)

    def warn(
        self,
        code: str,
        message: str,
        severity: Severity = Severity.WARNING,
        **details: Any,
    ) -> ToolResult[T]:
        """Append a warning and return ``self`` (for chaining)."""
        self.warnings.append(Warning(code, message, severity, details))
        return self


class CallContext:
    """Runtime services for one tool call.

    Injected into tools that declare a parameter of this type.

    It is not part of the tool's schema.
    """

    def __init__(
        self,
        call_id: str | None = None,
        progress: Callable[[float, float | None, str | None], None] | None = None,
    ) -> None:
        self.call_id = call_id
        self._progress = progress
        self._cancel = threading.Event()

    def report_progress(
        self, progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        """Report progress (e.g. ``(40, 100, "Filling sinks")``). Ignored if nobody listens."""
        if self._progress is not None:
            self._progress(progress, total, message)

    def cancel(self) -> None:
        """Request cancellation."""
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        """True once cancellation has been requested. Long tools should poll this."""
        return self._cancel.is_set()


@dataclass(frozen=True)
class ToolOptions:
    """Flags given to ``@tool``."""

    name: str | None = None
    title: str | None = None
    read_only: bool = False
    destructive: bool = True
    idempotent: bool = False
    open_world: bool = False


@dataclass(frozen=True)
class ToolSpec:
    """Everything a client needs to know about a tool, without the code."""

    toolset: str
    name: str
    description: str
    input_schema: JsonSchema
    output_schema: JsonSchema | None = None
    title: str | None = None
    read_only: bool = False
    destructive: bool = True
    idempotent: bool = False
    open_world: bool = False

    @property
    def qualified_name(self) -> str:
        """``<toolset>.<tool>``: the name used everywhere on the wire."""
        return f"{self.toolset}.{self.name}"

    @property
    def summary(self) -> str:
        """First paragraph of the description, on one line."""
        return self.description.split("\n\n", 1)[0].replace("\n", " ").strip()

    def to_dict(self) -> dict[str, Any]:
        """Return the wire form."""
        out: dict[str, Any] = {
            "name": self.qualified_name,
            "description": self.description,
            "input_schema": self.input_schema,
            "annotations": {
                "read_only": self.read_only,
                "destructive": self.destructive and not self.read_only,
                "idempotent": self.idempotent,
                "open_world": self.open_world,
            },
        }
        if self.title:
            out["title"] = self.title
        if self.output_schema is not None:
            out["output_schema"] = self.output_schema
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolSpec:
        """Rebuild a spec from its wire form."""
        toolset, _, name = str(data["name"]).partition(".")
        ann = data.get("annotations", {})
        return cls(
            toolset=toolset,
            name=name,
            description=data.get("description", ""),
            input_schema=data.get("input_schema", {"type": "object"}),
            output_schema=data.get("output_schema"),
            title=data.get("title"),
            read_only=bool(ann.get("read_only", False)),
            destructive=bool(ann.get("destructive", True)),
            idempotent=bool(ann.get("idempotent", False)),
            open_world=bool(ann.get("open_world", False)),
        )


@overload
def tool(func: F, /) -> F: ...


@overload
def tool(
    *,
    name: str | None = None,
    title: str | None = None,
    read_only: bool = False,
    destructive: bool = True,
    idempotent: bool = False,
    open_world: bool = False,
) -> Callable[[F], F]: ...


def tool(
    func: F | None = None,
    /,
    *,
    name: str | None = None,
    title: str | None = None,
    read_only: bool = False,
    destructive: bool = True,
    idempotent: bool = False,
    open_world: bool = False,
) -> F | Callable[[F], F]:
    """Mark a :class:`Toolset` method as a tool.

    Args:
        func: The method (when used as a bare ``@tool``).
        name: Tool name; defaults to the method name.
        title: Human-friendly display title.
        read_only: The tool does not change the project, layers or files.
        destructive: The tool may delete or overwrite data (ignored when ``read_only``).
        idempotent: Calling it twice with the same arguments has no extra effect.
        open_world: The tool reaches outside the machine (web services, downloads).
    """
    options = ToolOptions(
        name=name,
        title=title,
        read_only=read_only,
        destructive=destructive and not read_only,
        idempotent=idempotent,
        open_world=open_world,
    )

    def mark(f: F) -> F:
        f._mcp_for_qgis_tool = options  # type: ignore[attr-defined]
        return f

    return mark(func) if func is not None else mark


@dataclass(frozen=True)
class BoundTool:
    """A tool spec plus the callable that implements it."""

    spec: ToolSpec
    func: Callable[..., Any]
    context_param: str | None = None


class Toolset:
    """Base class for a named group of tools.

    Subclasses set :attr:`name`, :attr:`description` and optionally :attr:`version`, and
    decorate methods with :func:`tool`.
    """

    name: ClassVar[str]
    description: ClassVar[str] = ""
    version: ClassVar[str] = "0.1.0"

    def bound_tools(self) -> list[BoundTool]:
        """Generate the specs for every ``@tool`` method on this instance.

        Raises:
            SchemaError: If a tool's signature cannot be expressed as JSON Schema, or a name is
                invalid.
        """
        toolset_name = getattr(type(self), "name", None)
        if not isinstance(toolset_name, str) or not NAME_RE.match(toolset_name):
            raise SchemaError(f"{type(self).__name__}.name must match {NAME_RE.pattern}")
        out: list[BoundTool] = []
        for attr in sorted(dir(type(self))):
            raw = getattr(type(self), attr, None)
            options: ToolOptions | None = getattr(raw, "_mcp_for_qgis_tool", None)
            if options is None or not callable(raw):
                continue
            tool_name = options.name or attr
            if not NAME_RE.match(tool_name):
                raise SchemaError(f"tool name {tool_name!r} must match {NAME_RE.pattern}")
            fs = function_schema(
                raw, skip_types=(CallContext,), skip_first=True, result_wrappers=(ToolResult,)
            )
            if not fs.description:
                raise SchemaError(f"{toolset_name}.{tool_name} needs a docstring")
            spec = ToolSpec(
                toolset=toolset_name,
                name=tool_name,
                description=fs.description,
                input_schema=fs.input_schema,
                output_schema=fs.output_schema,
                title=options.title,
                read_only=options.read_only,
                destructive=options.destructive,
                idempotent=options.idempotent,
                open_world=options.open_world,
            )
            out.append(BoundTool(spec, getattr(self, attr), fs.context_param))
        return out


def to_jsonable(value: Any) -> Any:
    """Convert a tool's return value (dataclasses, enums, tuples) to plain JSON types."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_jsonable(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, enum.Enum):
        return to_jsonable(value.value)
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None  # NaN/inf are not valid JSON; callers flag them with a warning if it matters
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    kind = type(value)
    if kind.__module__.split(".")[0] == "numpy":
        # numpy scalars and arrays keep their type: np.int64(5) is 5, not "5" (this package
        # may not import numpy, so they are recognised by where they come from)
        plain = getattr(value, "tolist", None)
        if callable(plain):
            return to_jsonable(plain())
    if kind.__name__ == "QVariant" and callable(getattr(value, "isNull", None)):
        # a NULL attribute is null, not the text "NULL"
        return None if value.isNull() else to_jsonable(value.value())
    return str(value)
