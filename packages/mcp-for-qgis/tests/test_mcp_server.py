# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The MCP surface, driven by a real MCP client over the SDK's in-process transport."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from mcp import Client

from mcp_for_qgis import hosts
from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.mcp_server import build_server

from .conftest import fake_host

pytestmark = pytest.mark.anyio


def text_of(result: Any) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


async def test_progressive_listing(app: McpForQgisApp) -> None:
    server = build_server(app, direct=("demo.info",))
    async with Client(server) as client:
        assert client.server_info is not None
        assert client.server_info.name == "mcp-for-qgis"
        assert "search_tools" in (client.instructions or "")
        tools = (await client.list_tools()).tools
        names = [t.name for t in tools]
        assert names == [
            "list_toolsets",
            "search_tools",
            "describe_tools",
            "read_tool",
            "call_tool",
            "list_skills",
            "get_skill",
            "demo_info",
        ]
        info = tools[-1]
        assert info.annotations is not None and info.annotations.read_only_hint is True


async def test_eager_listing(app: McpForQgisApp) -> None:
    async with Client(build_server(app, mode="eager")) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert {"demo_slope", "demo_crash", "layers_add", "layers_list", "call_tool"} <= names
        crash = next(t for t in (await client.list_tools()).tools if t.name == "demo_crash")
        assert crash.annotations is not None and crash.annotations.destructive_hint is True


async def test_meta_tools(app: McpForQgisApp) -> None:
    async with Client(build_server(app)) as client:
        listed = await client.call_tool("list_toolsets", {})
        assert "- demo (" in text_of(listed)
        names = [t["name"] for t in listed.structured_content["data"]["toolsets"]]
        assert "demo" in names and "batch" in names

        found = await client.call_tool("search_tools", {"query": "add layer file"})
        assert found.structured_content["data"]["tools"][0]["name"] == "layers.add"
        none = await client.call_tool("search_tools", {"query": "qqqq"})
        assert "No tools match" in text_of(none)

        described = await client.call_tool(
            "describe_tools", {"names": ["layers_add", "nope"], "toolset": "demo"}
        )
        payload = described.structured_content["data"]
        names = [t["name"] for t in payload["tools"]]
        assert "layers.add" in names and "demo.slope" in names
        add = next(t for t in payload["tools"] if t["name"] == "layers.add")
        assert add["input_schema"]["required"] == ["source"]
        assert "output_schema" not in add  # long; only on request (benchmark 01 rerun)
        assert payload["unknown"][0]["name"] == "nope"
        full = await client.call_tool(
            "describe_tools", {"names": ["layers_add"], "output_schema": True}
        )
        assert not full.is_error  # the demo tools have no output schema to show

        bad_ts = await client.call_tool("describe_tools", {"toolset": "nope"})
        assert bad_ts.is_error and "Toolsets: batch, demo, layers" in text_of(bad_ts)
        empty = await client.call_tool("describe_tools", {})
        assert empty.is_error


async def test_read_tool_runs_only_calls_that_read(app: McpForQgisApp) -> None:
    """Audit D6: a client's "always allow" on call_tool covered every tool."""
    async with Client(build_server(app)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["read_tool"].annotations.read_only_hint is True
        assert tools["call_tool"].annotations.destructive_hint is True
        read = await client.call_tool("read_tool", {"name": "demo.info"})
        assert read.structured_content["data"] == {"layer_count": 0}
        for name, arguments in (
            ("layers.add", {"source": "/a"}),  # changes the project
            ("demo.erase", {"name": "x"}),  # destructive
            ("demo.picture", {"path": "/tmp/p.png"}),  # a read-only tool told to write a file
            ("processing.plan", {"algorithm": "native:buffer"}),  # stands for a run
        ):
            refused = await client.call_tool("read_tool", {"name": name, "arguments": arguments})
            assert refused.is_error and "not_read_only" in text_of(refused), name
            assert "call_tool" in text_of(refused)
        listed = await client.call_tool("read_tool", {"name": "layers.list"})
        assert listed.structured_content["data"] == ["dem"]  # nothing was added above
        unknown = await client.call_tool("read_tool", {"name": "layers.ad"})
        assert unknown.is_error and "Did you mean" in text_of(unknown)
        described = await client.call_tool("describe_tools", {"names": ["demo.info", "layers.add"]})
        how = {t["name"]: t["run_with"] for t in described.structured_content["data"]["tools"]}
        assert how == {"demo.info": "read_tool", "layers.add": "call_tool"}


async def test_call_tool_paths(app: McpForQgisApp) -> None:
    async with Client(build_server(app)) as client:
        ok = await client.call_tool(
            "call_tool", {"name": "layers.add", "arguments": {"source": "/a"}}
        )
        assert ok.is_error is False
        assert ok.structured_content["data"] == {"added": "/a"}

        direct = await client.call_tool("demo_info", {})
        assert direct.structured_content["data"] == {"layer_count": 0}

        warned = await client.call_tool(
            "call_tool", {"name": "demo.slope", "arguments": {"units": "degrees"}}
        )
        assert text_of(warned).startswith("WARNINGS")
        assert "[critical] geographic_crs" in text_of(warned)

        invalid = await client.call_tool(
            "call_tool", {"name": "demo.slope", "arguments": {"units": "feet"}}
        )
        assert invalid.is_error and "invalid_arguments" in text_of(invalid)

        unknown = await client.call_tool("call_tool", {"name": "layers.ad", "arguments": {}})
        assert unknown.is_error and "Did you mean: layers.add" in text_of(unknown)

        failing = await client.call_tool("call_tool", {"name": "demo.fail"})
        assert failing.is_error and "Hint: Load it first." in text_of(failing)


async def test_host_crash_is_reported_then_recovered(app: McpForQgisApp) -> None:
    async with Client(build_server(app)) as client:
        crashed = await client.call_tool("call_tool", {"name": "demo.crash"})
        assert crashed.is_error and "exited" in text_of(crashed)
        await asyncio.sleep(0.05)
        again = await client.call_tool("call_tool", {"name": "demo.info"})
        assert again.is_error is False
        assert "host_restarted" in text_of(again)
        assert again.structured_content["warnings"][0]["severity"] == "critical"


async def test_read_only_call_survives_a_host_that_just_died(app: McpForQgisApp) -> None:
    """Killed between calls: a read-only call is retried on a fresh host, not lost."""
    async with Client(build_server(app)) as client:
        await client.call_tool("call_tool", {"name": "demo.info"})
        assert app.host._proc is not None
        hosts._kill_tree(app.host._proc)  # on Windows python.exe may be a venv launcher
        again = await client.call_tool("call_tool", {"name": "demo.info"})
        assert again.is_error is False
        assert again.structured_content["warnings"][0]["code"] == "host_restarted"


async def test_host_unavailable_is_explained() -> None:
    broken = McpForQgisApp(fake_host(FAKE_HOST_FAIL_START="1"))
    await broken.start()
    assert broken.startup_error and "cannot import qgis.core" in broken.startup_error
    try:
        async with Client(build_server(broken)) as client:
            tools = (await client.list_tools()).tools
            assert [t.name for t in tools][:5] == [
                "list_toolsets", "search_tools", "describe_tools", "read_tool", "call_tool",
            ]  # fmt: skip
            listed = await client.call_tool("list_toolsets", {})
            assert listed.is_error and "mcp-for-qgis doctor" in text_of(listed)
            for runner in ("call_tool", "read_tool"):
                called = await client.call_tool(runner, {"name": "demo.info"})
                assert called.is_error and "host_unavailable" in text_of(called)
    finally:
        await broken.close()


def test_instructions_fit_what_clients_show() -> None:
    """Audit 2026-12-12: 7,445 characters were sent; clients show about the first 2,000."""
    from mcp_for_qgis.mcp_server import INSTRUCTIONS_LIMIT, instructions
    from mcp_for_qgis.skills import load, search_path

    for desktop in (False, True):
        assert len(instructions(desktop)) <= INSTRUCTIONS_LIMIT, len(instructions(desktop))
    assert instructions(True).startswith("LIVE:")  # live mode first, where it is read
    assert "tool-guide" in load(search_path())
