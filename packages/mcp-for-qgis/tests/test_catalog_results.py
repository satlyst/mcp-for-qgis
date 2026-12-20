# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
from __future__ import annotations

from typing import Any

import pytest

from mcp_for_qgis.catalog import Catalog, mcp_name
from mcp_for_qgis.results import MAX_TEXT_CHARS, error_result, render_text, to_call_result


def _tool(name: str, desc: str, props: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "input_schema": {"type": "object", "properties": props or {}},
        "annotations": {"read_only": True},
    }


TOOLSETS = [
    {
        "name": "layers",
        "version": "0.1.0",
        "description": "Layers.",
        "tools": [
            _tool("layers.add", "Add a layer from a file.", {"source": {}}),
            _tool("layers.info", "Describe a layer: CRS, extent, bands."),
            _tool("layers.list", "List the layers."),
        ],
    },
    {
        "name": "project",
        "description": "Project.",
        "tools": [
            _tool("project.info", "Describe the project and its CRS."),
            _tool("project.set_crs", "Set the project CRS."),
        ],
    },
]


def test_lookup_forms() -> None:
    cat = Catalog(TOOLSETS)
    assert len(cat) == 5
    assert cat.get("layers.add").name == "add"  # type: ignore[union-attr]
    assert cat.get("layers_add").name == "add"  # type: ignore[union-attr]
    assert cat.get("set_crs").qualified_name == "project.set_crs"  # type: ignore[union-attr]
    assert cat.get("info") is None  # ambiguous short name
    assert cat.get("nope") is None
    assert "layers.add" in cat.suggest("layers.ad")
    assert [t.name for t in cat.toolsets()] == ["layers", "project"]
    assert cat.toolset("project") is not None
    assert mcp_name("a.b") == "a_b"


def test_search_ranks_and_synonyms() -> None:
    cat = Catalog(TOOLSETS)
    assert cat.search("add layer")[0].qualified_name == "layers.add"
    assert cat.search("load file")[0].qualified_name == "layers.add"  # synonym load→add
    assert cat.search("projection")[0].qualified_name in ("project.set_crs", "project.info")
    assert cat.search("zzz") == []
    assert len(cat.search("", limit=2)) == 2


def test_render_warnings_first_and_sorted() -> None:
    text = render_text(
        {
            "is_error": False,
            "data": {"x": 1},
            "text": "summary line",
            "warnings": [
                {"code": "a", "message": "info thing", "severity": "info"},
                {"code": "b", "message": "bad thing", "severity": "critical"},
            ],
            "complete": False,
        }
    )
    lines = text.splitlines()
    assert lines[0].startswith("WARNINGS")
    assert lines[1] == "- [critical] b: bad thing"
    assert lines[2] == "- [info] a: info thing"
    assert "PARTIAL" in text
    assert "summary line" in text
    assert '"x": 1' in text


def test_render_error_and_truncation() -> None:
    text = render_text(error_result("not_found", "No layer.", "Load it.", layers=["a"]))
    assert text.startswith("ERROR [not_found]: No layer.")
    assert "Hint: Load it." in text
    assert '"layers"' in text
    big = render_text({"is_error": False, "data": "x" * (MAX_TEXT_CHARS * 2), "warnings": []})
    assert "CUT after" in big and "ask for less data" in big
    assert render_text({"is_error": False, "data": None, "warnings": []}) == "null"


def test_to_call_result() -> None:
    ok = to_call_result({"is_error": False, "data": [1], "warnings": [], "complete": True})
    assert ok.is_error is False
    assert ok.structured_content == {"data": [1], "warnings": [], "complete": True}
    err = to_call_result(error_result("x", "y"))
    assert err.is_error is True and err.structured_content is None


def test_images_become_mcp_image_blocks() -> None:
    from mcp_for_qgis.results import to_call_result

    result = {
        "is_error": False,
        "data": {"width": 2},
        "warnings": [],
        "complete": True,
        "images": [{"mime_type": "image/png", "data": "iVBORw0KGgo="}],
    }
    call = to_call_result(result)
    kinds = [c.type for c in call.content]
    assert kinds == ["text", "image"]
    assert call.content[1].mime_type == "image/png"
    assert "iVBORw0KGgo" not in call.content[0].text  # never as text
    assert call.structured_content is not None and "images" not in call.structured_content


def test_cut_data_is_announced_before_it() -> None:
    """Audit 2026-12-12: the only sign of truncation came after 24,000 characters."""
    from mcp_for_qgis.results import MAX_TEXT_CHARS, render_text

    text = render_text({"is_error": False, "data": {"rows": ["x" * 50] * 1000}, "warnings": []})
    note = text.index("NOTE: the data below is CUT")
    assert note < text.index('{"rows"') and len(text) < MAX_TEXT_CHARS + 600
    small = render_text({"is_error": False, "data": {"a": [1, 2]}, "warnings": []})
    assert small == '{"a": [1, 2]}'  # compact: no indentation


def test_numpy_and_null_values_keep_their_type() -> None:
    np = pytest.importorskip("numpy")
    from mcp_for_qgis_protocol.tooling import to_jsonable

    got = to_jsonable({"i": np.int64(5), "f": np.float32(1.5), "b": np.bool_(True),
                       "a": np.array([[1, 2], [3, 4]]), "n": np.float64("nan")})  # fmt: skip
    assert got == {"i": 5, "f": 1.5, "b": True, "a": [[1, 2], [3, 4]], "n": None}
    assert type(got["i"]) is int and type(got["b"]) is bool
