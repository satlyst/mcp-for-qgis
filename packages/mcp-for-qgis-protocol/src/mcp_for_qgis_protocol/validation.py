# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
"""A small, strict JSON Schema validator for tool arguments (stdlib only).

It covers the subset that :mod:`mcp_for_qgis_protocol.schema` generates: ``type`` (single or list),
``enum``, ``const``, ``properties``, ``required``, ``additionalProperties``, ``items``,
``prefixItems``, ``anyOf``, ``oneOf``, numeric bounds, string length and pattern, array length
and ``uniqueItems``. Every problem is reported (not just the first), with a JSON-pointer-like
path, so the agent can fix all of them in one retry.
"""

from __future__ import annotations

import difflib
import re
from typing import Any

JsonSchema = dict[str, Any]

_TYPE_CHECKS = {
    "null": lambda v: v is None,
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "string": lambda v: isinstance(v, str),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def validate(instance: Any, schema: JsonSchema, path: str = "") -> list[str]:
    """Validate ``instance`` against ``schema``; return a list of problems (empty = valid)."""
    errors: list[str] = []
    _validate(instance, schema, path or "arguments", errors)
    return errors


def _describe(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _type_name(value: Any) -> str:
    for name in ("null", "boolean", "integer", "number", "string", "array", "object"):
        if _TYPE_CHECKS[name](value):
            return name
    return type(value).__name__


def _validate(value: Any, schema: JsonSchema, path: str, errors: list[str]) -> None:
    if not schema:
        return

    if "anyOf" in schema or "oneOf" in schema:
        options = schema.get("anyOf") or schema.get("oneOf") or []
        branch_errors = []
        for option in options:
            sub: list[str] = []
            _validate(value, option, path, sub)
            if not sub:
                break
            branch_errors.append(sub)
        else:
            if branch_errors:
                best = min(branch_errors, key=len)
                errors.append(
                    f"{path}: {_describe(value)} matches none of the allowed forms"
                    f" (closest problem: {best[0].split(': ', 1)[-1]})"
                )
            return

    expected = schema.get("type")
    if expected is not None:
        kinds = expected if isinstance(expected, list) else [expected]
        if not any(_TYPE_CHECKS.get(k, lambda _v: True)(value) for k in kinds):
            errors.append(
                f"{path}: expected {' or '.join(kinds)}, got {_type_name(value)} {_describe(value)}"
            )
            return

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        allowed = ", ".join(repr(v) for v in schema["enum"])
        hint = ""
        if isinstance(value, str):
            options = [str(v) for v in schema["enum"]]
            # "Min" -> Minimum/Minority (abbreviations), before spelling-alike guesses (Median)
            close = [o for o in options if value and o.lower().startswith(value.lower())]
            close = close or difflib.get_close_matches(value, options, n=1)
            if close:
                hint = f" Did you mean {' or '.join(repr(c) for c in close[:3])}?"
        errors.append(f"{path}: {_describe(value)} is not one of: {allowed}.{hint}")
        return

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        _check_number(value, schema, path, errors)
    elif isinstance(value, str):
        _check_string(value, schema, path, errors)
    elif isinstance(value, list):
        _check_array(value, schema, path, errors)
    elif isinstance(value, dict):
        _check_object(value, schema, path, errors)


def _check_number(value: float, schema: JsonSchema, path: str, errors: list[str]) -> None:
    if "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path}: {value} is less than the minimum {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        errors.append(f"{path}: {value} is greater than the maximum {schema['maximum']}")
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        errors.append(f"{path}: {value} must be greater than {schema['exclusiveMinimum']}")
    if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
        errors.append(f"{path}: {value} must be less than {schema['exclusiveMaximum']}")


def _check_string(value: str, schema: JsonSchema, path: str, errors: list[str]) -> None:
    if "minLength" in schema and len(value) < schema["minLength"]:
        errors.append(f"{path}: shorter than {schema['minLength']} characters")
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        errors.append(f"{path}: longer than {schema['maxLength']} characters")
    if "pattern" in schema and not re.search(schema["pattern"], value):
        errors.append(f"{path}: {_describe(value)} does not match pattern {schema['pattern']!r}")


def _check_array(value: list[Any], schema: JsonSchema, path: str, errors: list[str]) -> None:
    if "minItems" in schema and len(value) < schema["minItems"]:
        errors.append(f"{path}: needs at least {schema['minItems']} items, got {len(value)}")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        errors.append(f"{path}: allows at most {schema['maxItems']} items, got {len(value)}")
    if schema.get("uniqueItems"):
        seen: list[Any] = []
        for item in value:
            if item in seen:
                errors.append(f"{path}: items must be unique ({_describe(item)} repeats)")
                break
            seen.append(item)
    prefix = schema.get("prefixItems", [])
    for i, item in enumerate(value):
        item_schema = prefix[i] if i < len(prefix) else schema.get("items")
        if isinstance(item_schema, dict):
            _validate(item, item_schema, f"{path}[{i}]", errors)


def _check_object(value: dict[str, Any], schema: JsonSchema, path: str, errors: list[str]) -> None:
    props: dict[str, JsonSchema] = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in value:
            desc = props.get(name, {}).get("description")
            suffix = f" ({desc})" if desc else ""
            errors.append(f"{path}: missing required property '{name}'{suffix}")
    additional = schema.get("additionalProperties", True)
    for key, item in value.items():
        if key in props:
            _validate(item, props[key], f"{path}.{key}", errors)
        elif additional is False:
            close = difflib.get_close_matches(key, list(props), n=1)
            hint = f" Did you mean '{close[0]}'?" if close else ""
            known = ", ".join(props) or "none"
            errors.append(f"{path}: unknown property '{key}'.{hint} Known properties: {known}")
        elif isinstance(additional, dict):
            _validate(item, additional, f"{path}.{key}", errors)
