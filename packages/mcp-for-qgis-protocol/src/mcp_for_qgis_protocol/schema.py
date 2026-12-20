# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""JSON Schema generation from Python type hints and Google-style docstrings.

The schema a tool publishes is generated from the same signature that the runtime calls, so the
two cannot drift apart (a weakness observed in other MCP servers, where optional parameters in
the schema were required at runtime).

Supported annotations: ``str``, ``int``, ``float``, ``bool``, ``None``, ``Any``, ``X | None`` /
``Optional[X]``, unions, ``list[X]`` / ``Sequence[X]``, ``tuple[X, ...]``, ``dict[str, X]``,
``Literal[...]``, :class:`enum.Enum` subclasses, dataclasses, ``TypedDict`` and
``Annotated[X, Param(...)]`` for descriptions and constraints.
"""

from __future__ import annotations

import collections.abc
import dataclasses
import enum
import inspect
import re
import types
import typing
from dataclasses import dataclass, field
from typing import Any, Literal, Union, get_args, get_origin

JsonSchema = dict[str, Any]

_NoneType = type(None)


@dataclass(frozen=True)
class Param:
    """Extra schema information for a parameter or field, used inside ``Annotated``.

    Example:
        ``buffer_m: Annotated[float, Param("Buffer distance in metres", ge=0)] = 100.0``
    """

    description: str | None = None
    ge: float | None = None
    le: float | None = None
    gt: float | None = None
    lt: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    examples: tuple[Any, ...] = field(default_factory=tuple)

    def apply(self, schema: JsonSchema) -> JsonSchema:
        """Merge these constraints into ``schema`` (returns a new dict)."""
        out = dict(schema)
        if self.description:
            out["description"] = self.description
        for attr, key in (
            ("ge", "minimum"),
            ("le", "maximum"),
            ("gt", "exclusiveMinimum"),
            ("lt", "exclusiveMaximum"),
        ):
            value = getattr(self, attr)
            if value is not None:
                out[key] = value
        if self.min_length is not None:
            out["minItems" if out.get("type") == "array" else "minLength"] = self.min_length
        if self.max_length is not None:
            out["maxItems" if out.get("type") == "array" else "maxLength"] = self.max_length
        if self.pattern is not None:
            out["pattern"] = self.pattern
        if self.examples:
            out["examples"] = list(self.examples)
        return out


#: What a reference parameter can name.
REF_KINDS = ("layer", "crs", "field", "file_in", "file_out")


@dataclass(frozen=True)
class Ref:
    """Marks a parameter as a reference to something, used inside ``Annotated``.

    A reference is text that names a thing the host must find: a project layer, a CRS, a
    field, a file to read, a file to write. The marker does not change the JSON Schema (clients
    see a string); it lets the host check that every tool reads the same kind of reference the
    same way (see :func:`ref_kinds`).

    Example:
        ``LayerRef = Annotated[str, Ref("layer")]``
    """

    kind: str

    def __post_init__(self) -> None:
        if self.kind not in REF_KINDS:
            raise ValueError(f"unknown reference kind '{self.kind}'; use one of {REF_KINDS}")


def ref_kinds(func: Any, *, skip_first: bool = False) -> dict[str, str]:
    """The reference parameters of ``func``: ``{parameter name: kind}``.

    Looks through ``X | None`` and ``list[X]``, so ``layers: list[LayerRef] | None`` counts.
    """
    hints = typing.get_type_hints(func, include_extras=True)
    names = list(inspect.signature(func).parameters)
    out: dict[str, str] = {}
    for name in names[1:] if skip_first else names:
        kind = _ref_kind(hints.get(name))
        if kind is not None:
            out[name] = kind
    return out


def _ref_kind(tp: Any) -> str | None:
    origin = get_origin(tp)
    if origin is typing.Annotated:
        base, *extras = get_args(tp)
        for extra in extras:
            if isinstance(extra, Ref):
                return extra.kind
        return _ref_kind(base)
    if origin in (Union, types.UnionType, list, tuple):
        for member in get_args(tp):
            kind = _ref_kind(member)
            if kind is not None:
                return kind
    return None


class SchemaError(TypeError):
    """An annotation cannot be expressed as JSON Schema."""


# --------------------------------------------------------------------------- docstrings

_SECTION_RE = re.compile(
    r"^(Args|Arguments|Parameters|Returns|Return|Yields|Raises|Example|Examples|Note|Notes"
    r"|Attributes|Warning|Warnings|See Also):\s*$"
)
_ARG_RE = re.compile(r"^(\*{0,2}\w+)\s*(?:\(([^)]*)\))?\s*:\s*(.*)$")


@dataclass(frozen=True)
class Docstring:
    """The parts of a Google-style docstring that schemas use."""

    summary: str
    description: str
    args: dict[str, str]
    returns: str


def parse_docstring(doc: str | None) -> Docstring:
    """Parse a Google-style docstring.

    ``summary`` is the first paragraph; ``description`` is everything before the first section
    header; ``args`` maps parameter names to their (unwrapped) descriptions.
    """
    if not doc:
        return Docstring("", "", {}, "")
    lines = inspect.cleandoc(doc).splitlines()
    body: list[str] = []
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in lines:
        match = _SECTION_RE.match(line.strip()) if not line.startswith(" ") else None
        if match:
            current = sections.setdefault(match.group(1), [])
            continue
        if current is None:
            body.append(line)
        else:
            current.append(line)

    description = "\n".join(body).strip()
    summary = description.split("\n\n", 1)[0].replace("\n", " ").strip()

    args: dict[str, str] = {}
    arg_lines = sections.get("Args") or sections.get("Arguments") or sections.get("Parameters")
    if arg_lines:
        indent = _first_indent(arg_lines)
        name: str | None = None
        for raw in arg_lines:
            if not raw.strip():
                continue
            this_indent = len(raw) - len(raw.lstrip())
            match = _ARG_RE.match(raw.strip())
            if this_indent <= indent and match:
                name = match.group(1).lstrip("*")
                args[name] = match.group(3).strip()
            elif name is not None:
                args[name] = f"{args[name]} {raw.strip()}".strip()

    returns_lines = sections.get("Returns") or sections.get("Return") or []
    returns = " ".join(x.strip() for x in returns_lines if x.strip())
    return Docstring(summary, description, args, returns)


def _first_indent(lines: list[str]) -> int:
    for line in lines:
        if line.strip():
            return len(line) - len(line.lstrip())
    return 0


# --------------------------------------------------------------------------- type → schema


def type_to_schema(tp: Any, *, defs_stack: tuple[type, ...] = ()) -> JsonSchema:  # noqa: PLR0912
    """Convert a Python annotation to a JSON Schema fragment.

    Raises:
        SchemaError: For annotations with no JSON equivalent (callables, arbitrary classes).
    """
    origin = get_origin(tp)
    schema: JsonSchema

    if origin is typing.Annotated:
        base, *extras = get_args(tp)
        schema = type_to_schema(base, defs_stack=defs_stack)
        for extra in extras:
            if isinstance(extra, Param):
                schema = extra.apply(schema)
            elif isinstance(extra, str):
                schema = {**schema, "description": extra}
        return schema

    if tp is Any or tp is object:
        return {}
    if tp is _NoneType or tp is None:
        return {"type": "null"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is str:
        return {"type": "string"}

    if origin is Literal:
        values = list(get_args(tp))
        kinds = {_json_type_of(v) for v in values}
        schema = {"enum": values}
        if len(kinds) == 1:
            schema = {"type": kinds.pop(), "enum": values}
        return schema

    if origin is Union or (hasattr(types, "UnionType") and isinstance(tp, types.UnionType)):
        return _union_schema(get_args(tp), defs_stack)

    if origin in (list, collections.abc.Sequence, collections.abc.Iterable, set, frozenset):
        (item,) = get_args(tp) or (Any,)
        schema = {"type": "array", "items": type_to_schema(item, defs_stack=defs_stack)}
        if origin in (set, frozenset):
            schema["uniqueItems"] = True
        return schema
    if tp in (list, set, frozenset) or tp is collections.abc.Sequence:
        return {"type": "array"}

    if origin is tuple:
        args = get_args(tp)
        if len(args) == 2 and args[1] is Ellipsis:
            return {"type": "array", "items": type_to_schema(args[0], defs_stack=defs_stack)}
        return {
            "type": "array",
            "prefixItems": [type_to_schema(a, defs_stack=defs_stack) for a in args],
            "minItems": len(args),
            "maxItems": len(args),
        }

    if origin in (dict, collections.abc.Mapping):
        key, value = get_args(tp) or (str, Any)
        if key is not str:
            raise SchemaError(f"dict keys must be str for JSON, got {key!r}")
        value_schema = type_to_schema(value, defs_stack=defs_stack)
        schema = {"type": "object"}
        if value_schema:
            schema["additionalProperties"] = value_schema
        return schema
    if tp is dict:
        return {"type": "object"}

    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        values = [m.value for m in tp]
        kinds = {_json_type_of(v) for v in values}
        schema = {"enum": values}
        if len(kinds) == 1:
            schema = {"type": kinds.pop(), "enum": values}
        doc = parse_docstring(tp.__doc__).summary
        if doc and tp.__doc__ != enum.Enum.__doc__:
            schema["description"] = doc
        return schema

    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        return _object_schema(tp, defs_stack)
    if _is_typeddict(tp):
        return _object_schema(tp, defs_stack)

    raise SchemaError(f"cannot express {tp!r} as JSON Schema")


def _union_schema(members: tuple[Any, ...], defs_stack: tuple[type, ...]) -> JsonSchema:
    non_null = [m for m in members if m is not _NoneType]
    nullable = len(non_null) != len(members)
    schemas = [type_to_schema(m, defs_stack=defs_stack) for m in non_null]
    # Flatten simple primitive unions to a "type" list, which models read most reliably.
    simple = all(set(s) == {"type"} and isinstance(s["type"], str) for s in schemas)
    if simple:
        kinds = [s["type"] for s in schemas] + (["null"] if nullable else [])
        return {"type": kinds[0] if len(kinds) == 1 else kinds}
    if nullable:
        schemas.append({"type": "null"})
    if len(schemas) == 1:
        return schemas[0]
    return {"anyOf": schemas}


def _object_schema(tp: type, defs_stack: tuple[type, ...]) -> JsonSchema:
    if tp in defs_stack:
        raise SchemaError(f"recursive type {tp.__name__} is not supported")
    stack = (*defs_stack, tp)
    hints = typing.get_type_hints(tp, include_extras=True)
    doc = parse_docstring(tp.__doc__)
    props: dict[str, JsonSchema] = {}
    required: list[str] = []
    if dataclasses.is_dataclass(tp):
        for f in dataclasses.fields(tp):
            schema = type_to_schema(hints[f.name], defs_stack=stack)
            if f.name in doc.args and "description" not in schema:
                schema = {**schema, "description": doc.args[f.name]}
            has_default = (
                f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING
            )
            if f.default is not dataclasses.MISSING and _is_json_value(f.default):
                schema = {**schema, "default": _jsonable(f.default)}
            if not has_default:
                required.append(f.name)
            props[f.name] = schema
    else:
        required_keys = getattr(tp, "__required_keys__", frozenset(hints))
        for name, hint in hints.items():
            schema = type_to_schema(hint, defs_stack=stack)
            if name in doc.args and "description" not in schema:
                schema = {**schema, "description": doc.args[name]}
            props[name] = schema
            if name in required_keys:
                required.append(name)
    out: JsonSchema = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    if doc.summary and not _is_default_doc(tp):
        out["description"] = doc.summary
    out["additionalProperties"] = False
    return out


def _is_default_doc(tp: type) -> bool:
    # dataclasses synthesise "Name(field: type, ...)" docstrings; skip those.
    return bool(tp.__doc__ and tp.__doc__.startswith(f"{tp.__name__}("))


def _is_typeddict(tp: Any) -> bool:
    return isinstance(tp, type) and issubclass(tp, dict) and hasattr(tp, "__total__")


def _json_type_of(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    raise SchemaError(f"literal value {value!r} is not a JSON scalar")


def _is_json_value(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, enum.Enum):
        return _is_json_value(value.value)
    if isinstance(value, (list, tuple)):
        return all(_is_json_value(v) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_json_value(v) for k, v in value.items())
    return False


def _jsonable(value: Any) -> Any:
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    return value


# --------------------------------------------------------------------------- functions


@dataclass(frozen=True)
class FunctionSchema:
    """Schemas and docs generated for one callable."""

    description: str
    input_schema: JsonSchema
    output_schema: JsonSchema | None
    context_param: str | None
    """Name of the parameter receiving the :class:`~mcp_for_qgis_protocol.tooling.CallContext`."""


def function_schema(
    func: Any,
    *,
    skip_types: tuple[type, ...] = (),
    skip_first: bool = False,
    result_wrappers: tuple[type, ...] = (),
) -> FunctionSchema:
    """Build the input/output schema for ``func`` from its signature and docstring.

    Args:
        func: The function (or unbound method) to describe.
        skip_types: Parameter types that are injected by the runtime and not part of the schema
            (e.g. the call context). The first such parameter's name is returned.
        skip_first: Skip the first parameter (``self``).
        result_wrappers: Generic result containers to look through when building the output
            schema (``ToolResult[LayerInfo]`` publishes ``LayerInfo``).

    Raises:
        SchemaError: If a parameter has no annotation or an unsupported one, or uses ``*args``.
    """
    sig = inspect.signature(func)
    hints = typing.get_type_hints(func, include_extras=True)
    doc = parse_docstring(func.__doc__)
    props: dict[str, JsonSchema] = {}
    required: list[str] = []
    context_param: str | None = None
    params = list(sig.parameters.values())
    if skip_first and params:
        params = params[1:]
    for p in params:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise SchemaError(f"{func.__qualname__}: *args/**kwargs are not allowed in tools")
        if p.name not in hints:
            raise SchemaError(f"{func.__qualname__}: parameter '{p.name}' has no type annotation")
        hint = hints[p.name]
        if isinstance(hint, type) and skip_types and issubclass(hint, skip_types):
            context_param = context_param or p.name
            continue
        schema = type_to_schema(hint)
        if p.name in doc.args and "description" not in schema:
            schema = {**schema, "description": doc.args[p.name]}
        if p.default is inspect.Parameter.empty:
            required.append(p.name)
        elif _is_json_value(p.default):
            schema = {**schema, "default": _jsonable(p.default)}
        props[p.name] = schema

    input_schema: JsonSchema = {"type": "object", "properties": props}
    if required:
        input_schema["required"] = required
    input_schema["additionalProperties"] = False

    output_schema: JsonSchema | None = None
    ret = hints.get("return", inspect.Signature.empty)
    if result_wrappers and get_origin(ret) in result_wrappers and get_args(ret):
        ret = get_args(ret)[0]
    if ret is not inspect.Signature.empty and ret is not _NoneType:
        try:
            candidate = type_to_schema(ret)
        except SchemaError:
            candidate = {}
        if candidate.get("type") == "object" and "properties" in candidate:
            output_schema = candidate

    description = doc.description
    return FunctionSchema(description, input_schema, output_schema, context_param)
