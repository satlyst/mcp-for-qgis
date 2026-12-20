# SPDX-License-Identifier: LicenseRef-Satlyst-Proprietary
# Copyright (c) 2026 Satlyst. All rights reserved.
"""Live mode from the server side: MCP for QGIS attached to a QGIS Desktop running the plugin.

The QGIS side is the GPL test harness (``packages/mcp-for-qgis-host/tests/desktop_harness.py``), run
as a separate process with a real GUI QGIS, exactly as QGIS Desktop would be. This package never
imports QGIS; it talks to the harness over the socket the plugin serves.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import mcp_types as types
import pytest
from mcp import Client

from mcp_for_qgis.app import McpForQgisApp
from mcp_for_qgis.cli import main
from mcp_for_qgis.desktop import DesktopHostClient
from mcp_for_qgis.mcp_server import build_server
from mcp_for_qgis.policy import Policy

HARNESS = Path(__file__).resolve().parents[2] / "mcp-for-qgis-host" / "tests" / "desktop_harness.py"


def _has_qgis_gui() -> bool:
    probe = subprocess.run(
        [sys.executable, "-c", "import qgis.gui, qgis.PyQt.QtTest"],
        capture_output=True, env={**os.environ, "PYTHONNOUSERSITE": "1"}, check=False,
    )  # fmt: skip
    return probe.returncode == 0


pytestmark = [
    pytest.mark.anyio,
    pytest.mark.qgis,
    pytest.mark.skipif(not _has_qgis_gui(), reason="needs QGIS"),
]


class QgisDesktop:
    """The harness process: QGIS with the MCP for QGIS plugin serving."""

    def __init__(self, root: Path, desk: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.control_path = root / "control.json"
        self.control_path.write_text("{}")
        env = {**os.environ, "MCP_FOR_QGIS_DESKTOP_DIR": str(desk),
               "HARNESS_PROFILE": str(root / "p"),
               "HARNESS_CONTROL": str(self.control_path), "PYTHONNOUSERSITE": "1",
               "QT_QPA_PLATFORM": "offscreen"}  # fmt: skip
        self.err = open(root / "stderr.txt", "w")  # noqa: SIM115 - closed in stop()
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(HARNESS)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.err,
            env=env,
            text=True,
        )
        deadline = time.monotonic() + 90
        line = ""
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()  # type: ignore[union-attr]
            if not line or line.startswith("READY"):
                break
        if not line.startswith("READY"):
            self.stop()
            raise RuntimeError("harness did not start: " + (root / "stderr.txt").read_text())
        self.name = line.split()[2]

    def control(self, **values: Any) -> None:
        self.control_path.write_text(json.dumps(values))

    def act(self, *actions: str) -> None:
        stamp = time.monotonic_ns()
        self.control(actions=[{"id": f"{stamp}-{i}", "do": a} for i, a in enumerate(actions)])
        time.sleep(0.6)

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self) -> None:
        if self.alive:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write("quit\n")
                self.proc.stdin.flush()
                self.proc.wait(20)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.kill()
                self.proc.wait(10)
        self.err.close()


@pytest.fixture
def desk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "desk"
    monkeypatch.setenv("MCP_FOR_QGIS_DESKTOP_DIR", str(folder))
    return folder


@pytest.fixture
def qgis(tmp_path: Path, desk: Path) -> Iterator[QgisDesktop]:
    q = QgisDesktop(tmp_path / "q1", desk)
    yield q
    q.stop()


@pytest.fixture
async def apps() -> AsyncIterator[list[McpForQgisApp]]:
    made: list[McpForQgisApp] = []
    yield made
    for application in made:
        await application.close()


async def attach(apps: list[McpForQgisApp], policy: Policy | None = None) -> McpForQgisApp:
    app = McpForQgisApp(DesktopHostClient(start_timeout=20, call_timeout=60), policy=policy)
    await app.start()
    apps.append(app)
    return app


def code_of(result: Any) -> str | None:
    match = re.search(r"ERROR \[(\w+)\]", result.content[0].text) if result.is_error else None
    return match.group(1) if match else None


async def test_agent_works_in_the_users_qgis(qgis: QgisDesktop, apps: list[McpForQgisApp]) -> None:
    app = await attach(apps)
    assert app.startup_error is None and app.host.host_info["mode"] == "desktop"
    async with Client(build_server(app)) as client:
        assert "workspace_context" in (client.instructions or "")
        listed = {t.name for t in (await client.list_tools()).tools}
        assert {"workspace_context", "canvas_view", "selection_get", "ask_on_map"} <= listed
        context = await client.call_tool("workspace_context", {})
        assert not context.is_error
        layers = [lyr["name"] for lyr in context.structured_content["data"]["layers"]]
        assert layers[:2] == ["parcels", "wells"]
        view = await client.call_tool("canvas_view", {"width": 512})
        images = [c for c in view.content if isinstance(c, types.ImageContent)]
        assert len(images) == 1 and images[0].mime_type == "image/png"
        point = await client.call_tool("ask_on_map", {"kind": "point", "message": "Click it"})
        assert point.structured_content["data"]["geometry"].startswith("Point")
    await app.close()
    assert qgis.alive  # the server never closes the user's QGIS


async def test_ask_mode_approves_in_qgis(qgis: QgisDesktop, apps: list[McpForQgisApp]) -> None:
    """In ask mode the approval appears in QGIS, so clients without elicitation work too."""
    app = await attach(apps, Policy(mode="ask"))
    async with Client(build_server(app, mode="eager")) as client:  # no elicitation callback
        qgis.control(approve="deny")
        refused = await client.call_tool("layers_remove", {"layer": "wells"})
        assert code_of(refused) == "not_approved" and "in QGIS" in refused.content[0].text
        qgis.control(approve="allow")
        removed = await client.call_tool("layers_remove", {"layer": "wells"})
        assert not removed.is_error and removed.structured_content["change"]["id"]


async def test_user_activity_is_shown_first(qgis: QgisDesktop, apps: list[McpForQgisApp]) -> None:
    app = await attach(apps)
    async with Client(build_server(app)) as client:
        await client.call_tool("workspace_context", {})
        qgis.act("select", "add_layer")
        result = await client.call_tool("workspace_context", {})
        assert not result.is_error, result.content[0].text
        text = result.content[0].text
        assert text.startswith("USER ACTIVITY since your last call")
        assert "- the user added 'user pts'" in text
        assert any("selected 1 feature" in n for n in result.structured_content["user_activity"])
        quiet = await client.call_tool("workspace_context", {})
        assert "USER ACTIVITY" not in quiet.content[0].text


async def test_reconnects_and_flags_a_new_qgis_session(
    tmp_path: Path, desk: Path, apps: list[McpForQgisApp]
) -> None:
    first = QgisDesktop(tmp_path / "a", desk)
    app = await attach(apps)
    try:
        assert not (await app.call("workspace.context", {}))["is_error"]
    finally:
        first.stop()
    gone = await app.call("workspace.context", {})
    assert gone["is_error"] and "QGIS" in gone["error"]["message"]
    assert "MCP for QGIS" in gone["error"]["hint"] or "reconnects" in gone["error"]["hint"]
    second = QgisDesktop(tmp_path / "b", desk)
    try:
        back = await app.call("workspace.context", {})
        assert not back["is_error"], back
        warning = back["warnings"][0]
        assert warning["code"] == "desktop_reconnected" and warning["severity"] == "critical"
    finally:
        second.stop()


async def test_no_qgis_running_says_what_to_do(desk: Path, apps: list[McpForQgisApp]) -> None:
    app = await attach(apps)
    assert app.startup_error and "No QGIS Desktop" in app.startup_error
    result = await app.call("workspace.context", {})
    assert result["is_error"] and result["error"]["code"] == "host_unavailable"
    assert "MCP for QGIS panel" in result["error"]["hint"]


def test_desktop_list_and_install(
    qgis: QgisDesktop, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["desktop", "list"]) == 0
    assert qgis.name in capsys.readouterr().out
    code = main(["install", "--client", "cursor", "--desktop", "--print",
                 "--project-dir", str(tmp_path)])  # fmt: skip
    out = capsys.readouterr().out
    assert code == 0 and '"--desktop"' in out and '"mcp-for-qgis-desktop"' in out
    assert not (tmp_path / ".cursor").exists()


def test_desktop_list_when_none(desk: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["desktop", "list"]) == 1
    assert "No QGIS Desktop" in capsys.readouterr().out
