# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (c) 2026 Satlyst
"""Contract: every tool answers a call that gives only its required arguments.

An agent's first call to a tool is often the bare minimum. Whatever the tool thinks of the
values, the answer must be a result or an error the agent can act on (a code and a message),
never an internal error: that is a bug in the tool, not in the call.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

#: Values for required arguments, by name; anything else is made from the schema type.
BY_NAME: dict[str, Any] = {
    "layer": "pts", "target": "pts", "input": "pts", "table": "pts", "join_layer": "pts",
    "raster": "dem", "dem": "dem", "crs": "EPSG:4326", "expression": "1 + 1", "filter": "1 = 1",
    "sql": "SELECT 1", "algorithm": "native:buffer", "field": "k", "name": "contract",
    "query": "buffer", "geometry": "point", "kind": "point", "mode": "single",
    "url": "https://example.invalid/wms", "points": [[78.5, 30.5]], "point": [78.5, 30.5],
    "extent": "pts", "change_id": "c0", "job_id": "j0", "code": "1 + 1", "message": "hello",
}  # fmt: skip
#: Tools that need a live service or a window; their own tests cover them.
SKIPPED = {"python.execute"}


def _value(name: str, schema: dict[str, Any], tmp: Path) -> Any:
    if "enum" in schema:
        return schema["enum"][0]
    if name in ("path", "folder", "output", "source"):
        return str(tmp / f"{name}.gpkg")
    if name in BY_NAME:
        return BY_NAME[name]
    kinds = schema.get("type")
    if not kinds and "anyOf" in schema:
        return _value(name, schema["anyOf"][0], tmp)
    kind = kinds[0] if isinstance(kinds, list) else kinds
    return {"string": "x", "integer": 1, "number": 1.0, "boolean": False, "array": [],
            "object": {}}.get(kind)  # fmt: skip


@pytest.fixture
def populated(registry: Any, project: Any, data_dir: Path) -> Any:
    made = registry.call("layers.create", {
        "name": "pts", "geometry": "point", "crs": "EPSG:4326",
        "fields": [{"name": "k", "type": "integer"}],
    })  # fmt: skip
    assert not made["is_error"], made
    added = registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"})
    assert not added["is_error"], added
    return registry


def test_every_tool_answers_a_minimal_call(populated: Any, tmp_path: Path) -> None:
    failures = []
    specs = sorted(populated.specs(), key=lambda s: s.qualified_name)
    assert len(specs) > 60
    for spec in specs:
        if spec.qualified_name in SKIPPED:
            continue
        schema = spec.input_schema or {}
        props = schema.get("properties", {})
        args = {n: _value(n, props.get(n, {}), tmp_path) for n in schema.get("required", [])}
        try:
            result = populated.call(spec.qualified_name, args)
        except Exception as exc:  # the registry turns tool errors into results
            failures.append(f"{spec.qualified_name}{args}: raised {exc!r}")
            continue
        if not result["is_error"]:
            continue
        error = result["error"]
        if error.get("code") in ("internal_error", "error", None) or not error.get("message"):
            failures.append(f"{spec.qualified_name}{args}: {error}")
    assert not failures, "\n".join(failures)
