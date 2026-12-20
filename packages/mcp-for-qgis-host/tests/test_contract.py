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
    "layer": "pts", "target": "pts", "input": "pts", "table": "pts", "join_layer": "other",
    "layout": "sheet",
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
    other = registry.call("layers.create", {
        "name": "other", "geometry": "point", "crs": "EPSG:4326",
        "fields": [{"name": "k", "type": "integer"}, {"name": "label", "type": "string"}],
    })  # fmt: skip
    assert not other["is_error"], other
    added = registry.call("layers.add", {"source": str(data_dir / "dem_utm.tif"), "name": "dem"})
    assert not added["is_error"], added
    sheet = registry.call("layout.create_map", {"name": "sheet", "extent": "dem",
                                                "crs": "EPSG:32644"})  # fmt: skip
    assert not sheet["is_error"], sheet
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


#: A value no project has, for each kind of reference.
BAD_REFS: dict[str, Any] = {
    "layer": "no_such_layer_zz",
    "crs": "EPSG:999999999",
    "field": "no_such_field_zz",
    "file_in": "relative/in.qml",
    "file_out": "relative/out.gpkg",
}


def test_every_tool_reads_a_reference_the_same_way(populated: Any, tmp_path: Path) -> None:
    """A bad layer, CRS, field or file reference gets the same error code from every tool."""
    from mcp_for_qgis_host.refs import REF_ERRORS
    from mcp_for_qgis_protocol import ref_kinds

    failures = []
    checked = 0
    for name, bound in sorted(populated._tools.items()):
        if name in SKIPPED:
            continue
        spec = bound.spec
        schema = spec.input_schema or {}
        props = schema.get("properties", {})
        for param, kind in ref_kinds(bound.func).items():
            if param not in props:
                continue
            args = {n: _value(n, props.get(n, {}), tmp_path) for n in schema.get("required", [])}
            bad = BAD_REFS[kind]
            is_list = "array" in str(props[param].get("type", "")) or any(
                "array" in str(alt.get("type", "")) for alt in props[param].get("anyOf", [])
            )
            args[param] = [bad] if is_list else bad
            checked += 1
            result = populated.call(name, args)
            if not result["is_error"]:
                failures.append(f"{name}({param}={bad!r}): accepted, no error")
            elif result["error"].get("code") not in REF_ERRORS[kind]:
                error = result["error"]
                failures.append(f"{name}({param}={bad!r}): {error.get('code')}: "
                                f"{str(error.get('message'))[:110]}")  # fmt: skip
    assert checked > 60, checked
    assert not failures, f"{len(failures)} of {checked}:\n" + "\n".join(failures)


def test_what_the_reference_contract_found(populated: Any, tmp_path: Path) -> None:
    """Bugs the reference contract surfaced (2026-12-12), each checked on its own."""
    call = populated.call
    # an empty layer in another CRS made map.render fail inside QGIS (a NaN box transformed)
    ok = call("project.set_crs", {"crs": "EPSG:32644"})
    assert not ok["is_error"], ok
    shown = call("map.render", {"layers": ["dem", "pts"]})
    assert not shown["is_error"], shown.get("error")
    whole = call("map.render", {})
    assert not whole["is_error"], whole.get("error")
    # a box outside the area a CRS covers is the caller's to fix, not an internal error
    nowhere = {"xmin": 1e12, "ymin": 1e12, "xmax": 2e12, "ymax": 2e12, "crs": "EPSG:32644"}
    far = call("map.render", {"extent": nowhere, "crs": "EPSG:4326"})
    assert far["is_error"] and far["error"]["code"] == "transform_failed", far
    # a field given to a style that ignores it is a wrong map
    unused = call("style.vector", {"layer": "other", "field": "k"})
    assert unused["is_error"] and "mode 'single'" in unused["error"]["message"]
    graduated = call("style.vector", {"layer": "other", "mode": "graduated", "field": "kk"})
    assert graduated["error"]["code"] == "not_found" and "k" in graduated["error"]["hint"]
    expression = call("style.vector", {"layer": "other", "mode": "graduated",
                                       "field": '"k" * 2 + "nope"'})  # fmt: skip
    assert expression["error"]["code"] == "not_found"
    # a misspelt layer gets the closest names first, the same from every tool
    for tool, args in (("layers.info", {"layer": "othr"}),
                       ("map.render", {"layers": ["othr"]}),
                       ("fields.join", {"layer": "pts", "join_layer": "othr", "field": "k",
                                        "join_field": "k"})):  # fmt: skip
        missing = call(tool, args)
        assert missing["error"]["code"] == "not_found", (tool, missing)
        assert missing["error"]["hint"].startswith("Did you mean 'other'?"), (tool, missing)
    # a relative path is refused before anything is drawn or written
    relative = call("map.render", {"path": "out.png"})
    assert relative["error"]["code"] == "invalid_arguments"
    assert "absolute" in relative["error"]["message"]
