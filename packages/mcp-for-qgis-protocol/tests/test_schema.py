# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Optional, TypedDict

import pytest

from mcp_for_qgis_protocol import Ref as _Ref
from mcp_for_qgis_protocol.schema import (
    Param,
    SchemaError,
    function_schema,
    parse_docstring,
    type_to_schema,
)


class Color(enum.Enum):
    """Fill colour."""

    RED = "red"
    BLUE = "blue"


@dataclass
class Extent:
    """A bounding box.

    Args:
        xmin: West edge.
        ymax: North edge.
    """

    xmin: float
    ymin: float
    xmax: float
    ymax: float
    crs: str = "EPSG:4326"
    tags: list[str] = field(default_factory=list)


class Stats(TypedDict, total=False):
    mean: float
    count: int


@pytest.mark.parametrize(
    ("tp", "expected"),
    [
        (str, {"type": "string"}),
        (int, {"type": "integer"}),
        (float, {"type": "number"}),
        (bool, {"type": "boolean"}),
        (type(None), {"type": "null"}),
        (Any, {}),
        (Optional[int], {"type": ["integer", "null"]}),  # noqa: UP045
        (int | None, {"type": ["integer", "null"]}),
        (int | str, {"type": ["integer", "string"]}),
        (list[str], {"type": "array", "items": {"type": "string"}}),
        (Sequence[int], {"type": "array", "items": {"type": "integer"}}),
        (set[str], {"type": "array", "items": {"type": "string"}, "uniqueItems": True}),
        (tuple[float, ...], {"type": "array", "items": {"type": "number"}}),
        (dict[str, int], {"type": "object", "additionalProperties": {"type": "integer"}}),
        (dict[str, Any], {"type": "object"}),
        (dict, {"type": "object"}),
        (Literal["a", "b"], {"type": "string", "enum": ["a", "b"]}),
        (Literal[1, "x"], {"enum": [1, "x"]}),
    ],
)
def test_simple_types(tp: Any, expected: dict[str, Any]) -> None:
    assert type_to_schema(tp) == expected


def test_fixed_tuple() -> None:
    assert type_to_schema(tuple[float, float]) == {
        "type": "array",
        "prefixItems": [{"type": "number"}, {"type": "number"}],
        "minItems": 2,
        "maxItems": 2,
    }


def test_enum_has_values_and_doc() -> None:
    assert type_to_schema(Color) == {
        "type": "string",
        "enum": ["red", "blue"],
        "description": "Fill colour.",
    }


def test_dataclass_schema() -> None:
    schema = type_to_schema(Extent)
    assert schema["type"] == "object"
    assert schema["required"] == ["xmin", "ymin", "xmax", "ymax"]
    assert schema["properties"]["crs"] == {"type": "string", "default": "EPSG:4326"}
    assert schema["properties"]["xmin"]["description"] == "West edge."
    assert schema["description"] == "A bounding box."
    assert schema["additionalProperties"] is False


def test_typeddict_total_false_has_no_required() -> None:
    schema = type_to_schema(Stats)
    assert "required" not in schema
    assert set(schema["properties"]) == {"mean", "count"}


def test_annotated_param_constraints() -> None:
    tp = Annotated[float, Param("Distance in metres", ge=0, le=1000, examples=(10,))]
    assert type_to_schema(tp) == {
        "type": "number",
        "description": "Distance in metres",
        "minimum": 0,
        "maximum": 1000,
        "examples": [10],
    }
    arr = Annotated[list[str], Param(min_length=1, max_length=3)]
    assert type_to_schema(arr)["minItems"] == 1
    s = Annotated[str, Param(min_length=2, pattern="^EPSG:")]
    assert type_to_schema(s) == {"type": "string", "minLength": 2, "pattern": "^EPSG:"}
    assert type_to_schema(Annotated[int, "plain text description"])["description"] == (
        "plain text description"
    )


def test_unsupported_types_raise() -> None:
    with pytest.raises(SchemaError):
        type_to_schema(object.__class__)
    with pytest.raises(SchemaError):
        type_to_schema(dict[int, str])


@dataclass
class Node:
    child: Node | None = None


class Ctx:
    pass


def test_recursive_dataclass_rejected() -> None:
    with pytest.raises(SchemaError, match="recursive"):
        type_to_schema(Node)


def test_parse_docstring_google_style() -> None:
    doc = parse_docstring(
        """Clip a raster.

        Longer explanation
        over two lines.

        Args:
            layer: The raster to clip.
            extent (Extent): Area to keep,
                in the layer CRS.
            *args: ignored.

        Returns:
            The clipped layer.
        """
    )
    assert doc.summary == "Clip a raster."
    assert doc.description.startswith("Clip a raster.\n\nLonger explanation")
    assert doc.args == {
        "layer": "The raster to clip.",
        "extent": "Area to keep, in the layer CRS.",
        "args": "ignored.",
    }
    assert doc.returns == "The clipped layer."
    assert parse_docstring(None).summary == ""


def test_function_schema() -> None:
    def clip(
        layer: str,
        ctx: Ctx,
        buffer_m: Annotated[float, Param(ge=0)] = 0.0,
        color: Color = Color.RED,
        bands: list[int] | None = None,
    ) -> Extent:
        """Clip things.

        Args:
            layer: Layer to clip.
            buffer_m: Buffer.
        """
        raise NotImplementedError

    fs = function_schema(clip, skip_types=(Ctx,))
    assert fs.context_param == "ctx"
    assert fs.input_schema["required"] == ["layer"]
    props = fs.input_schema["properties"]
    assert list(props) == ["layer", "buffer_m", "color", "bands"]
    assert props["buffer_m"] == {
        "type": "number",
        "minimum": 0,
        "description": "Buffer.",
        "default": 0.0,
    }
    assert props["color"]["default"] == "red"
    assert props["bands"]["default"] is None
    assert fs.output_schema is not None
    assert fs.description.startswith("Clip things.")


def test_function_schema_errors() -> None:
    def no_hint(x):  # type: ignore[no-untyped-def]
        """Doc."""

    def star(*xs: int) -> None:
        """Doc."""

    with pytest.raises(SchemaError, match="no type annotation"):
        function_schema(no_hint)
    with pytest.raises(SchemaError, match=r"\*args"):
        function_schema(star)


def test_non_object_return_has_no_output_schema() -> None:
    def f() -> list[int]:
        """Doc."""
        return []

    assert function_schema(f).output_schema is None


_LayerRef = Annotated[str, _Ref("layer")]
_CrsRef = Annotated[str, _Ref("crs")]


class _RefTools:
    def clip(
        self,
        layer: _LayerRef,
        masks: list[_LayerRef] | None = None,
        crs: _CrsRef | None = None,
        name: str = "x",
    ) -> None:
        """Clip.

        Args:
            layer: The layer.
            masks: Mask layers.
            crs: Target CRS.
            name: A name.
        """


def test_ref_marks_a_parameter_without_changing_its_schema() -> None:
    from mcp_for_qgis_protocol import ref_kinds
    from mcp_for_qgis_protocol.schema import function_schema

    assert ref_kinds(_RefTools.clip, skip_first=True) == {"layer": "layer", "masks": "layer",
                                                      "crs": "crs"}  # fmt: skip
    props = function_schema(_RefTools.clip, skip_first=True).input_schema["properties"]
    assert props["layer"] == {"type": "string", "description": "The layer."}
    assert "x-mcp-for-qgis-ref" not in str(props)
    with pytest.raises(ValueError, match="unknown reference kind"):
        _Ref("thing")
