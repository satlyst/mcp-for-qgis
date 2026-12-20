# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Output schemas, skills, resources, prompts, completions and list-changed notifications."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import mcp_types as types
import pytest
from mcp import Client
from mcp.shared.exceptions import MCPError

from mcp_for_qgis import skills as skill_files
from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.mcp_server import build_server

from .conftest import fake_host

pytestmark = pytest.mark.anyio


def text_of(result: Any) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def write_skill(
    folder: Path, name: str, description: str = "Does a thing.", body: str = ""
) -> Path:
    path = folder / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\ntoolsets: [layers, map]\nversion: 2\n"
        f"---\n# {name}\n{body or 'Step one.'}\n",
        encoding="utf-8",
    )
    return path


# --------------------------------------------------------------------------- output schemas


async def test_output_schema_is_the_envelope_and_is_honoured(app: McpForQgisApp) -> None:
    async with Client(build_server(app, mode="eager", skills={})) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        schema = tools["demo_point"].output_schema
        assert schema is not None
        assert schema["required"] == ["data", "warnings", "complete"]
        assert schema["properties"]["data"]["required"] == ["x", "y"]
        assert tools["demo_info"].output_schema is None  # a plain dict has no schema

        # The SDK client validates structuredContent against the schema: this must pass.
        good = await client.call_tool("demo_point", {})
        assert good.is_error is False
        assert good.structured_content["data"] == {"x": 1.0, "y": 2.0}

        # A result that breaks its schema would make clients throw; it becomes a readable error.
        bad = await client.call_tool("demo_point", {"lie": True})
        assert bad.is_error is True
        text = text_of(bad)
        assert text.startswith("ERROR [output_schema_mismatch]")
        assert '"z": 3.0' in text  # the data is still shown

        # Through call_tool (no schema of its own) the result passes unchanged.
        via_meta = await client.call_tool("call_tool", {"name": "demo.point", "arguments": {}})
        assert via_meta.is_error is False


async def test_job_engine_drops_processing_run_schema() -> None:
    application = McpForQgisApp(fake_host(), workers=1)
    await application.start()
    try:
        spec = application.catalog.get("processing.run")
        assert spec is not None and spec.output_schema is None
    finally:
        await application.close()


# --------------------------------------------------------------------------- skills


def test_skill_files_parse_and_override(tmp_path: Path) -> None:
    bundled = skill_files.load([skill_files.BUNDLED])
    assert {"prepare-data", "watershed-delineation", "map-layout"} <= set(bundled)
    for skill in bundled.values():  # every bundled skill names real tools in MCP form
        assert skill.description and skill.body.startswith("# ")

    user = tmp_path / "mine"
    write_skill(user, "map-layout", "My own map method.")
    write_skill(user, "Bad_Name")
    (user / "broken").mkdir()
    (user / "broken" / "SKILL.md").write_text("no front matter\n", encoding="utf-8")
    loaded = skill_files.load([skill_files.BUNDLED, user])
    assert loaded["map-layout"].description == "My own map method."
    assert loaded["map-layout"].toolsets == ("layers", "map")
    assert loaded["map-layout"].version == "2"
    assert "Bad_Name" not in loaded and "broken" not in loaded

    with pytest.raises(skill_files.SkillError, match="not closed"):
        skill_files.parse("---\nname: x\n", tmp_path / "SKILL.md")
    with pytest.raises(skill_files.SkillError, match="description"):
        skill_files.parse("---\nname: x\n---\nbody\n", tmp_path / "SKILL.md")
    with pytest.raises(skill_files.SkillError, match="key: value"):
        skill_files.parse("---\nname: x\njust words\n---\n", tmp_path / "SKILL.md")


def test_skills_path_from_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_skill(tmp_path / "a", "from-env")
    monkeypatch.setenv(skill_files.ENV_PATH, str(tmp_path / "a"))
    path = skill_files.search_path([tmp_path / "b"])
    assert path == [skill_files.BUNDLED, tmp_path / "a", tmp_path / "b"]
    assert "from-env" in skill_files.load(path)


async def test_skill_tools(app: McpForQgisApp, tmp_path: Path) -> None:
    write_skill(tmp_path, "flood-map", "Map a flood.", "Use HAND.")
    guides = skill_files.load([tmp_path])
    async with Client(build_server(app, skills=guides)) as client:
        listed = await client.call_tool("list_skills", {})
        assert listed.structured_content["data"]["skills"][0]["name"] == "flood-map"
        assert "get_skill" in text_of(listed)
        got = await client.call_tool("get_skill", {"name": "flood-map"})
        assert "Use HAND." in text_of(got)
        assert got.structured_content["data"]["uri"] == "skill://flood-map"
        missing = await client.call_tool("get_skill", {"name": "nope"})
        assert missing.is_error and "flood-map" in text_of(missing)
    async with Client(build_server(app, skills={})) as client:  # no skills: no skill tools
        names = [t.name for t in (await client.list_tools()).tools]
        assert "list_skills" not in names


# --------------------------------------------------------------------------- resources, prompts


async def test_resources(app: McpForQgisApp, tmp_path: Path) -> None:
    write_skill(tmp_path, "flood-map", "Map a flood.", "Use HAND.")
    guides = skill_files.load([tmp_path])
    async with Client(build_server(app, skills=guides)) as client:
        await client.call_tool("layers_add", {"source": "/data/rivers.shp"})
        uris = [r.uri for r in (await client.list_resources()).resources]
        assert uris[:3] == ["mcp-for-qgis://project", "mcp-for-qgis://layers", "skill://flood-map"]
        assert "mcp-for-qgis://layers/rivers" in uris

        templates = (await client.list_resource_templates()).resource_templates
        assert [t.uri_template for t in templates] == [
            "mcp-for-qgis://layers/{layer}",
            "mcp-for-qgis://algorithms/{algorithm}",
        ]

        skill = (await client.read_resource("skill://flood-map")).contents[0]
        assert skill.mime_type == "text/markdown" and "Use HAND." in skill.text

        layers = (await client.read_resource("mcp-for-qgis://layers")).contents[0]
        assert layers.mime_type == "application/json" and '"rivers"' in layers.text

        for bad in ("mcp-for-qgis://nothing", "skill://missing", "https://example.com/x"):
            with pytest.raises(MCPError) as caught:
                await client.read_resource(bad)
            assert caught.value.error.code == types.INVALID_PARAMS


async def test_prompts_carry_skill_project_and_task(app: McpForQgisApp, tmp_path: Path) -> None:
    write_skill(tmp_path, "flood-map", "Map a flood.", "Use HAND.")
    async with Client(build_server(app, skills=skill_files.load([tmp_path]))) as client:
        await client.call_tool("layers_add", {"source": "/data/dem.tif"})
        prompts = (await client.list_prompts()).prompts
        assert [p.name for p in prompts] == ["flood-map"]
        assert prompts[0].arguments is not None and prompts[0].arguments[0].name == "task"

        got = await client.get_prompt("flood-map", {"task": "Flood extent at 5 m stage"})
        text = got.messages[0].content.text
        assert got.messages[0].role == "user"
        assert "Use HAND." in text
        assert "- dem" in text  # the live project state
        assert text.rstrip().endswith("Flood extent at 5 m stage")

        with pytest.raises(MCPError) as caught:
            await client.get_prompt("nope", {})
        assert caught.value.error.code == types.INVALID_PARAMS


async def test_layer_name_completion(app: McpForQgisApp) -> None:
    async with Client(build_server(app, skills={})) as client:
        for source in ("/d/rivers.shp", "/d/roads.shp", "/d/dem.tif"):
            await client.call_tool("layers_add", {"source": source})
        done = await client.complete(
            types.ResourceTemplateReference(uri="mcp-for-qgis://layers/{layer}"),
            {"name": "layer", "value": "r"},
        )
        assert sorted(done.completion.values) == ["rivers", "roads"]


# --------------------------------------------------------------------------- list_changed


async def failing_app() -> McpForQgisApp:
    application = McpForQgisApp(fake_host(FAKE_HOST_FAIL_START="1"))
    await application.start()
    assert application.startup_error and not len(application.catalog)
    return application


async def test_tools_list_changed_on_handshake_connections() -> None:
    application = await failing_app()
    seen: list[str] = []

    async def on_message(message: Any) -> None:
        method = getattr(getattr(message, "root", message), "method", None)
        if method:
            seen.append(method)

    try:
        server = build_server(application, mode="eager", skills={})
        async with Client(server, mode="legacy", message_handler=on_message) as client:
            before = [t.name for t in (await client.list_tools()).tools]
            assert "demo_info" not in before

            application.host.env.pop("FAKE_HOST_FAIL_START")  # QGIS is fixed
            fixed = await client.call_tool("list_toolsets", {})
            assert fixed.is_error is False
            with anyio.fail_after(5):
                while "notifications/tools/list_changed" not in seen:
                    await anyio.sleep(0.05)
            after = [t.name for t in (await client.list_tools()).tools]
            assert "demo_info" in after

            seen.clear()  # an unchanged catalogue (e.g. a host restart) sends nothing
            await client.call_tool("demo_crash", {})
            await client.call_tool("demo_info", {})
            await anyio.sleep(0.3)
            assert "notifications/tools/list_changed" not in seen
    finally:
        await application.close()


async def test_tools_list_changed_on_listen_streams() -> None:
    application = await failing_app()
    try:
        server = build_server(application, mode="eager", skills={})
        async with (
            Client(server) as client,
            client.listen(tools_list_changed=True) as subscription,
        ):
            application.host.env.pop("FAKE_HOST_FAIL_START")
            await client.call_tool("list_toolsets", {})
            with anyio.fail_after(5):
                event = await subscription.__anext__()
            assert type(event).__name__ == "ToolsListChanged"
    finally:
        await application.close()
