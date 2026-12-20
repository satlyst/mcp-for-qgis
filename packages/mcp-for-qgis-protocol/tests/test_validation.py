# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
from __future__ import annotations

from mcp_for_qgis_protocol.validation import validate

SCHEMA = {
    "type": "object",
    "properties": {
        "layer": {"type": "string", "minLength": 1, "description": "Layer id or name"},
        "distance": {"type": "number", "minimum": 0, "exclusiveMaximum": 100},
        "mode": {"type": "string", "enum": ["fast", "exact"]},
        "bands": {"type": ["array", "null"], "items": {"type": "integer"}, "maxItems": 3},
        "tags": {"type": "array", "uniqueItems": True, "minItems": 1},
        "pair": {"type": "array", "prefixItems": [{"type": "number"}, {"type": "string"}]},
        "opt": {"anyOf": [{"type": "integer", "minimum": 5}, {"type": "null"}]},
        "code": {"type": "string", "pattern": "^EPSG:\\d+$", "maxLength": 12},
        "meta": {"type": "object", "additionalProperties": {"type": "integer"}},
        "fixed": {"const": 3},
        "count": {"type": "integer", "maximum": 10, "exclusiveMinimum": 0},
    },
    "required": ["layer"],
    "additionalProperties": False,
}


def test_valid() -> None:
    args = {
        "layer": "dem",
        "distance": 5,
        "mode": "fast",
        "bands": None,
        "tags": ["a"],
        "pair": [1.5, "x"],
        "opt": 7,
        "code": "EPSG:4326",
        "meta": {"a": 1},
        "fixed": 3,
        "count": 2,
    }
    assert validate(args, SCHEMA) == []


def test_reports_every_problem() -> None:
    problems = validate(
        {
            "distanse": 1,
            "distance": -1,
            "mode": "fsat",
            "bands": [1, "x", 3, 4],
            "tags": ["a", "a"],
            "pair": ["no", 1],
            "opt": 2,
            "code": "4326",
            "meta": {"a": "b"},
            "fixed": 4,
            "count": 0,
        },
        SCHEMA,
    )
    text = "\n".join(problems)
    assert "missing required property 'layer' (Layer id or name)" in text
    assert "unknown property 'distanse'. Did you mean 'distance'?" in text
    assert "less than the minimum 0" in text
    assert "Did you mean 'fast'?" in text
    assert "arguments.bands[1]: expected integer" in text
    assert "at most 3 items" in text
    assert "must be unique" in text
    assert "arguments.pair[0]: expected number" in text
    assert "matches none of the allowed forms" in text
    assert "does not match pattern" in text
    assert "arguments.meta.a: expected integer" in text
    assert "must be 3" in text
    assert "must be greater than 0" in text


def test_type_errors() -> None:
    assert validate(True, {"type": "integer"}) == ["arguments: expected integer, got boolean True"]
    assert validate(1.5, {"type": "integer"})
    assert validate(1, {"type": "number"}) == []
    assert validate("x" * 20, {"type": "string", "maxLength": 3})
    assert validate("", {"type": "string", "minLength": 1})
    assert validate(500, {"type": "number", "maximum": 100})
    assert validate(100, {"type": "number", "exclusiveMaximum": 100})
    assert validate([], {"type": "array", "minItems": 1})
    assert validate({"x": 1}, {}) == []


def test_enum_hint_prefers_abbreviations() -> None:
    """Benchmark 01 rerun: 'Min' was answered with 'Did you mean Median?'."""
    schema = {"type": "string", "enum": ["Count", "Median", "Minimum", "Maximum", "Minority"]}
    (problem,) = validate("Min", schema)
    assert "Did you mean 'Minimum' or 'Minority'?" in problem
    (problem,) = validate("Meen", schema)
    assert "Did you mean 'Median'?" in problem
