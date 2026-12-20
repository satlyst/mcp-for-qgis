# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""The permission gate, driven by a real MCP client (with and without elicitation)."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from typing import Any

import mcp_types as types
import pytest
from mcp import Client

from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.mcp_server import build_server
from mcp_for_qgis.policy import Policy

from .conftest import fake_host

pytestmark = pytest.mark.anyio


async def make_app(policy: Policy) -> McpForQgisApp:
    application = McpForQgisApp(fake_host(), policy=policy)
    await application.start()
    return application


@pytest.fixture
async def apps() -> AsyncIterator[list[McpForQgisApp]]:
    made: list[McpForQgisApp] = []
    yield made
    for application in made:
        await application.close()


def code_of(result: Any) -> str | None:
    """The error code from the result text ("ERROR [code]: ...")."""
    match = re.search(r"ERROR \[(\w+)\]", result.content[0].text) if result.is_error else None
    return match.group(1) if match else None


async def test_allow_mode_runs_everything(apps: list[McpForQgisApp]) -> None:
    apps.append(app := await make_app(Policy()))
    async with Client(build_server(app)) as client:
        result = await client.call_tool(
            "call_tool", {"name": "demo_erase", "arguments": {"name": "x"}}
        )
        assert not result.is_error and result.structured_content["data"] == {"erased": "x"}


async def test_read_only_mode(apps: list[McpForQgisApp]) -> None:
    apps.append(app := await make_app(Policy(mode="read-only")))
    async with Client(build_server(app, mode="eager")) as client:
        refused = await client.call_tool("demo_erase", {"name": "x"})
        assert refused.is_error and code_of(refused) == "read_only_mode"
        via_meta = await client.call_tool(
            "call_tool", {"name": "demo.erase", "arguments": {"name": "x"}}
        )
        assert code_of(via_meta) == "read_only_mode"
        assert not (await client.call_tool("demo_info", {})).is_error  # read-only tools run
        status = await client.call_tool("call_tool", {"name": "safety_status", "arguments": {}})
        assert status.structured_content["data"]["mode"] == "read-only"


async def test_blocked_and_network(apps: list[McpForQgisApp]) -> None:
    apps.append(app := await make_app(Policy(blocked_tools=("demo.er*",), network=False)))
    async with Client(build_server(app, mode="eager")) as client:
        blocked = await client.call_tool("demo_erase", {"name": "x"})
        assert code_of(blocked) == "tool_blocked" and "demo.er*" in blocked.content[0].text
        offline = await client.call_tool("demo_fetch", {"url": "https://example.org"})
        assert code_of(offline) == "network_disabled"


async def test_ask_mode_without_elicitation_refuses(apps: list[McpForQgisApp]) -> None:
    apps.append(app := await make_app(Policy(mode="ask")))
    async with Client(build_server(app, mode="eager")) as client:
        refused = await client.call_tool("demo_erase", {"name": "x"})
        assert code_of(refused) == "approval_required"
        assert "do not proceed on a chat reply" in refused.content[0].text
        assert not (await client.call_tool("layers_add", {"source": "/tmp/x.tif"})).is_error


@pytest.mark.parametrize("protocol", ["legacy", "2026-07-28"])
async def test_ask_mode_with_elicitation(apps: list[McpForQgisApp], protocol: str) -> None:
    apps.append(app := await make_app(Policy(mode="ask")))
    asked: list[str] = []
    answers = iter([
        types.ElicitResult(action="accept", content={"approve": True}),
        types.ElicitResult(action="decline"),
        types.ElicitResult(action="accept", content={"approve": False}),
        types.ElicitResult(action="accept", content={"approve": True, "remember": True}),
    ])  # fmt: skip

    async def elicit(_context: Any, params: Any) -> types.ElicitResult:
        asked.append(params.message)
        return next(answers)

    async with Client(
        build_server(app, mode="eager"), mode=protocol, elicitation_callback=elicit
    ) as client:
        ok = await client.call_tool("demo_erase", {"name": "first"})
        assert not ok.is_error and ok.structured_content["data"] == {"erased": "first"}
        assert "demo_erase" in asked[0] and '"first"' in asked[0]
        declined = await client.call_tool("demo_erase", {"name": "second"})
        assert code_of(declined) == "not_approved" and "declined" in declined.content[0].text
        unticked = await client.call_tool(
            "call_tool", {"name": "demo_erase", "arguments": {"name": "3"}}
        )
        assert code_of(unticked) == "not_approved"
        remembered = await client.call_tool("demo_erase", {"name": "fourth"})
        assert not remembered.is_error
        again = await client.call_tool("demo_erase", {"name": "fourth"})  # not asked again
        assert not again.is_error
        assert len(asked) == 4


async def test_arguments_decide_what_a_call_can_do(apps: list[McpForQgisApp]) -> None:
    """Audit 2026-12-12: only the tool's fixed labels were checked."""
    apps.append(readonly := await make_app(Policy(mode="read-only")))
    async with Client(build_server(readonly, mode="eager")) as client:
        assert not (await client.call_tool("demo_picture", {})).is_error
        writes = await client.call_tool("demo_picture", {"path": "/tmp/p.png"})
        assert code_of(writes) == "read_only_mode" and "writes a file" in writes.content[0].text
    apps.append(asking := await make_app(Policy(mode="ask")))
    async with Client(build_server(asking, mode="eager")) as client:
        assert not (await client.call_tool("demo_picture", {"path": "/tmp/p.png"})).is_error
        replace = await client.call_tool("demo_picture", {"path": "/tmp/p.png", "overwrite": True})
        assert code_of(replace) == "approval_required"
        assert "overwrite=true" in replace.content[0].text


async def test_dont_ask_again_covers_one_target(apps: list[McpForQgisApp]) -> None:
    """One tick used to approve every later call of the tool, whatever it worked on."""
    apps.append(app := await make_app(Policy(mode="ask")))
    asked: list[str] = []

    async def elicit(_context: Any, params: Any) -> types.ElicitResult:
        asked.append(params.message)
        return types.ElicitResult(action="accept", content={"approve": True, "remember": True})

    async with Client(build_server(app, mode="eager"), elicitation_callback=elicit) as client:
        for name in ("roads", "roads", "rivers", "roads"):
            assert not (await client.call_tool("demo_erase", {"name": name})).is_error
        assert len(asked) == 2  # once for roads, once for rivers
        for args in ({"path": "/tmp/a.png", "overwrite": True},
                     {"path": "/tmp/a.png", "overwrite": True},
                     {"path": "/tmp/b.png", "overwrite": True}):  # fmt: skip
            assert not (await client.call_tool("demo_picture", args)).is_error
        assert len(asked) == 4
