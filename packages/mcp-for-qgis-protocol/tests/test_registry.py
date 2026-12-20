# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Satlyst
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

import pytest

from mcp_for_qgis_protocol import (
    CallContext,
    Severity,
    ToolError,
    ToolRegistry,
    ToolResult,
    Toolset,
    ToolSpec,
    tool,
)
from mcp_for_qgis_protocol.registry import NameFilter
from mcp_for_qgis_protocol.schema import SchemaError


@dataclass
class Area:
    """An area measurement."""

    value: float
    unit: str


class Geometry(Toolset):
    name = "geometry"
    description = "Geometry helpers."
    version = "1.2.0"

    @tool(read_only=True, idempotent=True)
    def area(self, width: float, height: float, unit: Literal["m2", "km2"] = "m2") -> Area:
        """Area of a rectangle.

        Args:
            width: Width in metres.
            height: Height in metres.
            unit: Output unit.
        """
        value = width * height
        return Area(value / 1e6 if unit == "km2" else value, unit)

    @tool(read_only=True)
    def info(self) -> dict[str, str]:
        """Toolset info."""
        return {"name": "geometry"}

    @tool(destructive=True)
    def fail(self, kind: Literal["tool", "bug"]) -> None:
        """Fail on purpose."""
        if kind == "tool":
            raise ToolError("Nope.", code="not_found", hint="Try again", details={"x": 1})
        raise ZeroDivisionError("division by zero")

    @tool(read_only=True)
    def warned(self, ctx: CallContext) -> ToolResult:
        """Return a warning and report progress."""
        ctx.report_progress(1, 2, "half")
        return ToolResult(data={"nan": math.nan}, text="done", complete=False).warn(
            "geographic_crs", "Degrees, not metres.", Severity.CRITICAL, crs="EPSG:4326"
        )

    def not_a_tool(self) -> None:
        """Plain method."""


class Layers(Toolset):
    name = "layers"
    description = "Layers."

    @tool(read_only=True)
    def info(self, layer: str) -> dict[str, str]:
        """Layer info.

        Args:
            layer: Layer id or name.
        """
        return {"layer": layer}


@pytest.fixture
def registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(Geometry())
    reg.register(Layers())
    return reg


def test_specs_generated(registry: ToolRegistry) -> None:
    names = [s.qualified_name for s in registry.specs()]
    assert names == [
        "geometry.area",
        "geometry.fail",
        "geometry.info",
        "geometry.warned",
        "layers.info",
    ]
    area = next(s for s in registry.specs() if s.name == "area")
    assert area.read_only and not area.destructive and area.idempotent
    assert area.input_schema["required"] == ["width", "height"]
    assert area.output_schema is not None
    assert area.output_schema["properties"]["unit"] == {"type": "string"}
    assert area.summary == "Area of a rectangle."
    warned = next(s for s in registry.specs() if s.name == "warned")
    assert "ctx" not in warned.input_schema["properties"]
    assert len(registry) == 5
    assert "geometry.area" in registry


def test_spec_roundtrip(registry: ToolRegistry) -> None:
    for spec in registry.specs():
        assert ToolSpec.from_dict(spec.to_dict()) == spec


def test_toolset_info(registry: ToolRegistry) -> None:
    info = registry.toolsets()[0].to_dict()
    assert info["name"] == "geometry"
    assert info["version"] == "1.2.0"
    assert len(info["tools"]) == 4


def test_call_success(registry: ToolRegistry) -> None:
    result = registry.call("geometry.area", {"width": 2000, "height": 500, "unit": "km2"})
    assert result == {
        "is_error": False,
        "data": {"value": 1.0, "unit": "km2"},
        "text": None,
        "warnings": [],
        "complete": True,
    }


def test_short_name_and_ambiguity(registry: ToolRegistry) -> None:
    assert registry.call("area", {"width": 1, "height": 1})["is_error"] is False
    result = registry.call("info", {})
    assert result["is_error"] is True
    assert result["error"]["code"] == "ambiguous_tool"
    assert result["error"]["details"]["choices"] == ["geometry.info", "layers.info"]


def test_unknown_tool_suggests(registry: ToolRegistry) -> None:
    result = registry.call("geometry.aera", {})
    assert result["error"]["code"] == "unknown_tool"
    assert "geometry.area" in result["error"]["hint"]
    result = registry.call("zzz", {})
    assert "search_tools" in result["error"]["hint"]


def test_invalid_arguments_listed(registry: ToolRegistry) -> None:
    result = registry.call("geometry.area", {"widht": 1, "unit": "ha"})
    assert result["is_error"] is True
    assert result["error"]["code"] == "invalid_arguments"
    problems = result["error"]["details"]["problems"]
    assert any("'width'" in p for p in problems)
    assert any("'height'" in p for p in problems)
    assert any("Did you mean 'width'" in p for p in problems)
    assert any("'ha' is not one of" in p for p in problems)
    bad = registry.call("geometry.area", [1, 2])  # type: ignore[arg-type]
    assert bad["error"]["code"] == "invalid_arguments"


def test_tool_error_and_bug(registry: ToolRegistry) -> None:
    result = registry.call("geometry.fail", {"kind": "tool"})
    assert result["error"] == {
        "code": "not_found",
        "message": "Nope.",
        "hint": "Try again",
        "details": {"x": 1},
    }
    result = registry.call("geometry.fail", {"kind": "bug"})
    assert result["error"]["code"] == "internal_error"
    assert "ZeroDivisionError" in result["error"]["message"]
    assert result["error"]["details"]["trace"]


def test_warnings_progress_and_nan(registry: ToolRegistry) -> None:
    seen: list[tuple[float, float | None, str | None]] = []
    ctx = CallContext("c1", progress=lambda p, t, m: seen.append((p, t, m)))
    result = registry.call("geometry.warned", None, ctx)
    assert seen == [(1, 2, "half")]
    assert result["data"] == {"nan": None}
    assert result["complete"] is False
    assert result["text"] == "done"
    assert result["warnings"] == [
        {
            "code": "geographic_crs",
            "message": "Degrees, not metres.",
            "severity": "critical",
            "details": {"crs": "EPSG:4326"},
        }
    ]
    # default context when none is given
    assert registry.call("geometry.warned")["is_error"] is False


def test_filters() -> None:
    reg = ToolRegistry(NameFilter(block=("fail", "/^layers\\./")))
    reg.register(Geometry())
    reg.register(Layers())
    names = [s.qualified_name for s in reg.specs()]
    assert "geometry.fail" not in names
    assert not any(n.startswith("layers.") for n in names)
    assert reg.call("geometry.fail", {"kind": "tool"})["error"]["code"] == "unknown_tool"
    assert [t.name for t in reg.toolsets()] == ["geometry"]
    allow = NameFilter(allow=("area",))
    assert allow.enabled("geometry.area")
    assert not allow.enabled("geometry.info")


def test_register_unregister_and_listeners() -> None:
    reg = ToolRegistry()
    events: list[str] = []
    reg.on_change(lambda: events.append("x"))

    def broken() -> None:
        raise RuntimeError("listener bug")

    reg.on_change(broken)
    reg.register(Layers())
    reg.register(Layers())  # replace
    reg.unregister("layers")
    reg.unregister("layers")  # no-op
    assert events == ["x", "x", "x"]
    assert len(reg) == 0


def test_bad_toolset_definitions() -> None:
    class NoName(Toolset):
        pass

    class BadToolName(Toolset):
        name = "ok"

        @tool(name="Bad-Name")
        def f(self) -> None:
            """Doc."""

    class NoDoc(Toolset):
        name = "nodoc"

        @tool
        def f(self) -> None:
            pass

    reg = ToolRegistry()
    for ts in (NoName(), BadToolName(), NoDoc()):
        with pytest.raises(SchemaError):
            reg.register(ts)
    assert len(reg) == 0


def test_images_travel_as_base64() -> None:
    import base64

    from mcp_for_qgis_protocol import Image, ToolRegistry, ToolResult, Toolset, tool

    class Pics(Toolset):
        name = "pics"
        description = "Pictures."

        @tool(read_only=True)
        def one(self) -> ToolResult[dict[str, int]]:
            """Return an image."""
            return ToolResult(data={"w": 1}, images=[Image(b"\x89PNG", "image/png")])

        @tool(read_only=True)
        def none(self) -> dict[str, int]:
            """No image."""
            return {"w": 0}

    reg = ToolRegistry()
    reg.register(Pics())
    res = reg.call("pics.one", {})
    assert base64.b64decode(res["images"][0]["data"]) == b"\x89PNG"
    assert "images" not in reg.call("pics.none", {})


# --------------------------------------------------------------------------- middleware


class Counter(Toolset):
    name = "counter"
    description = "A counter."

    def __init__(self) -> None:
        self.value = 0

    @tool(destructive=False)
    def bump(self, by: int = 1) -> int:
        """Add to the counter.

        Args:
            by: Amount.
        """
        if by < 0:
            raise ToolError("negative", code="invalid_arguments")
        self.value += by
        return self.value


def test_middleware_order_and_result_replacement() -> None:
    reg = ToolRegistry()
    reg.register(Counter())
    seen: list[str] = []

    def outer(spec: ToolSpec, args: dict, call_next: object) -> dict:
        seen.append(f"outer:{spec.qualified_name}:{args}")
        result = call_next()  # type: ignore[operator]
        result["outer"] = True
        return result

    def inner(spec: ToolSpec, args: dict, call_next: object) -> dict:
        seen.append("inner")
        return call_next()  # type: ignore[operator]

    reg.add_middleware(outer)
    reg.add_middleware(inner)
    result = reg.call("counter.bump", {"by": 2})
    assert result["data"] == 2 and result["outer"] is True
    assert seen == ["outer:counter.bump:{'by': 2}", "inner"]
    failed = reg.call("counter.bump", {"by": -1})  # a ToolError still passes through middleware
    assert failed["is_error"] and failed["outer"] is True


def test_invalid_arguments_skip_middleware() -> None:
    reg = ToolRegistry()
    reg.register(Counter())
    calls: list[str] = []
    reg.add_middleware(lambda spec, args, call_next: calls.append("x") or call_next())
    result = reg.call("counter.bump", {"by": "two"})
    assert result["is_error"] and result["error"]["code"] == "invalid_arguments"
    assert calls == []


def test_middleware_failure_is_an_error_result() -> None:
    reg = ToolRegistry()
    counter = Counter()
    reg.register(counter)

    def broken(spec: ToolSpec, args: dict, call_next: object) -> dict:
        raise RuntimeError("bug")

    reg.add_middleware(broken)
    result = reg.call("counter.bump", {})
    assert result["is_error"] and result["error"]["code"] == "internal_error"
    assert "bug" in result["error"]["message"] and counter.value == 0
